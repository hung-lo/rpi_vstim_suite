"""Record the rig's two local cameras for the length of one stimulus session."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from typing import Any

from rpi_vstim.core.camera import CameraState
from rpi_vstim.core.config import Config, ConfigError

from .identity import CameraIdentity, enumerate_rpicam_cameras, resolve_camera_identities
from .supervisor import CameraCaptureSpec, LocalCameraSupervisor, build_rpicam_command

CAMERA_WIDTH = 640
CAMERA_HEIGHT = 480
CAMERA_FPS = 30.0


class SessionCameraError(RuntimeError):
    """A required camera could not be used for this session."""


def resolve_session_cameras(config: Config, session_root: Path, enumerate_cameras: Callable):
    """Match both configured cameras to the connected ones and build their commands."""
    if len(config.cameras.devices) != 2:
        raise ConfigError("camera recording requires two configured local cameras")
    configured = tuple(
        CameraIdentity(item.id, item.stable_device_identifier, item.expected_family)
        for item in config.cameras.devices
    )
    report = resolve_camera_identities(configured, enumerate_cameras())
    if not report.passed:
        raise SessionCameraError(f"camera identity resolution failed: {report.as_dict()}")
    resolved = {camera.camera_id: camera for camera in report.resolved}
    specs: list[CameraCaptureSpec] = []
    commands: list[list[str]] = []
    for device in config.cameras.devices:
        camera = resolved[device.id]
        spec = CameraCaptureSpec(
            camera_id=device.id,
            role=device.role,
            stable_device_identifier=device.stable_device_identifier,
            required=True,
            backend=device.backend,
            command=(),
            output_extension="mp4",
            requested_width_px=CAMERA_WIDTH,
            requested_height_px=CAMERA_HEIGHT,
            requested_fps=CAMERA_FPS,
            pixel_format_or_codec="h264",
            startup_timeout_s=device.startup_timeout_s,
            stop_timeout_s=device.stop_timeout_s,
            stall_timeout_s=device.stall_timeout_s,
            resolved_camera=camera,
        )
        output = session_root / "camera" / device.id / "capture.mp4"
        command = build_rpicam_command(spec, output, resolved_camera=camera)
        specs.append(replace(spec, command=command))
        commands.append(list(command))
    return tuple(specs), commands


def display_interval(payload: dict[str, Any] | None):
    """First and last flip times of a display result, and which clock source they use."""
    if not payload:
        return None, None
    if payload.get("kernel_timestamp_clock") == "monotonic":
        start = payload.get("first_page_flip_kernel_event_ns")
        end = payload.get("last_page_flip_kernel_event_ns")
        if start and end:
            return (int(start), int(end)), "kernel_event_monotonic"
    start = payload.get("first_page_flip_callback_monotonic_ns")
    end = payload.get("last_page_flip_callback_monotonic_ns")
    if start and end:
        return (int(start), int(end)), "callback_monotonic"
    return None, None


class SessionCameras:
    """Start both cameras, watch them, and finalize their recordings."""

    def __init__(
        self,
        config: Config,
        session_root: Path,
        record: Callable[..., None],
        *,
        enumerate_cameras: Callable = enumerate_rpicam_cameras,
        supervisor_factory: Callable[..., Any] = LocalCameraSupervisor,
    ) -> None:
        self.failure: str | None = None
        self.manifest: list[dict[str, Any]] = []
        self._session_root = session_root
        self._record = record
        self._stop_watching = Event()
        specs, self.commands = resolve_session_cameras(config, session_root, enumerate_cameras)
        self._supervisor = supervisor_factory(
            specs,
            session_root=session_root,
            verify_output_growth=config.cameras.verify_output_growth,
        )
        self._watcher = Thread(target=self._watch, name="rpi-vstim-camera-watch", daemon=True)

    def start(self) -> None:
        self._supervisor.start(self._session_root)
        for camera in self._supervisor.manifest():
            self._record("CAMERA_READY", **camera)
        self._watcher.start()

    def _watch(self) -> None:
        while not self._stop_watching.wait(0.25):
            try:
                statuses = self._supervisor.poll()
            except Exception as exc:  # noqa: BLE001 — the session decides how to stop
                self.failure = f"camera watchdog: {exc}"
                self._record("CAMERA_WATCHDOG_FAILURE", error=str(exc))
                return
            for status in statuses:
                if status.required and status.state.value == "FAILED":
                    self.failure = f"{status.camera_id}: {status.error or 'camera failed'}"
                    self._record("CAMERA_FAILURE", camera_id=status.camera_id, error=status.error)
                    return

    def stop(self, display_payload: dict[str, Any] | None) -> None:
        """Finish both recordings; raises if one of them is unusable."""
        # The watchdog would report a camera that stops on request as a failure.
        self._stop_watching.set()
        if self._watcher.ident is not None:
            self._watcher.join(timeout=2.0)
        interval, source = display_interval(display_payload)
        statuses = self._supervisor.stop(
            scientific_interval_monotonic_ns=interval, coverage_timing_source=source
        )
        self.manifest = [item.as_dict() for item in statuses]
        if any(item.required and item.state != CameraState.COMPLETED for item in statuses):
            raise SessionCameraError("one or more required cameras failed finalization")
