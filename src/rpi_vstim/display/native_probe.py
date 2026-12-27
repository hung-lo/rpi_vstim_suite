"""Bounded wrapper for the standalone native DRM/KMS probe."""

from __future__ import annotations

import json
import os
import re
import signal
import struct
import subprocess
from collections.abc import Callable, Iterable
from contextlib import suppress
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
from typing import Any, BinaryIO

from rpi_vstim.core.config import DisplayConfig

from .models import DisplayResult
from .transport import DisplaySequenceFrame, LiveFlip

_STREAM_MAGIC = b"RPIKMS1\0"
_STREAM_VERSION = 1
_STREAM_HEADER = struct.Struct("<8sII")
_STREAM_FRAME_HEADER = struct.Struct("<QQBQ7x")
# 32 packed frames cover bounded image preparation latency at 60 Hz without
# retaining an unbounded experiment session in memory.
_STREAM_QUEUE_CAPACITY = 32
# Frame index, kernel flip time (0 if not CLOCK_MONOTONIC), callback CLOCK_MONOTONIC time.
_LIVE_FLIP = struct.Struct("=QQQ")
# After its input ends, the native process restores the display, prints its flip
# trace and releases the lease. Only a process that misses the deadline is signalled.
_STREAM_STOP_STEPS = ((None, 10.0), (signal.SIGINT, 5.0), (signal.SIGKILL, 2.0))


class NativeKmsError(RuntimeError):
    """Raised when the native probe cannot complete safely.

    `display_payload` holds the flip trace of the frames shown before the failure,
    when the native process could still report one.
    """

    def __init__(self, message: str, *, display_payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.display_payload = display_payload


class NativeKmsOwnershipError(NativeKmsError):
    """Raised when another compositor/session owns DRM modesetting authority."""


def validate_acquired_mode(payload: dict[str, Any], config: DisplayConfig) -> None:
    if not config.stimulus_connector:
        return
    if payload.get("connector") != config.stimulus_connector:
        raise NativeKmsError("native KMS acquired an unexpected connector")
    selected = payload.get("selected_mode")
    match = re.fullmatch(r"(\d+)x(\d+)@([0-9]+(?:\.[0-9]+)?)", str(selected or ""))
    if match is None:
        raise NativeKmsError("native KMS result did not report its acquired display mode")
    width, height, refresh = int(match.group(1)), int(match.group(2)), float(match.group(3))
    if (width, height) != (config.width_px, config.height_px):
        raise NativeKmsError(
            f"native KMS acquired {width}x{height}; expected "
            f"{config.width_px}x{config.height_px}"
        )
    if config.require_exact_refresh and abs(refresh - config.refresh_hz) > config.refresh_tolerance_hz:
        raise NativeKmsError(
            f"native KMS acquired {refresh:g}Hz; planned mode is "
            f"{config.refresh_hz:g}Hz (tolerance {config.refresh_tolerance_hz:g}Hz)"
        )


def _ownership_failure(
    message: str, *, lease: bool, display_payload: dict[str, Any] | None = None
) -> NativeKmsOwnershipError:
    if lease:
        detail = (
            " No direct-ownership fallback was attempted. Check that the compositor offers "
            "a DRM lease, or explicitly select direct ownership only when the desktop has "
            "already released the display."
        )
    else:
        detail = (
            " The display is busy. VStim will not stop the desktop; release DRM ownership "
            "manually or choose another display."
        )
    return NativeKmsOwnershipError(message + detail, display_payload=display_payload)


def _is_ownership_failure(detail: str, *, lease: bool) -> bool:
    lowered = detail.lower()
    return (
        "modesetting authority" in lowered
        or "drm master" in lowered
        or (lease and "lease" in lowered)
    )


def default_binary() -> Path:
    override = os.environ.get("RPI_VSTIM_KMS_PROBE")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / "native" / "kms_display" / "kms_probe"


def _lease_environment() -> dict[str, str]:
    """Supply the local Wayland runtime to a leased child launched over SSH."""
    environment = dict(os.environ)
    runtime_dir = Path(environment.get("XDG_RUNTIME_DIR", "/run/user"))
    wayland_display = environment.get("WAYLAND_DISPLAY", "wayland-0")
    if runtime_dir.is_dir() and (runtime_dir / wayland_display).is_socket():
        environment.setdefault("WAYLAND_DISPLAY", wayland_display)
        return environment
    runtime_dir = Path("/run/user") / str(os.getuid())
    if runtime_dir.is_dir() and (runtime_dir / "wayland-0").is_socket():
        environment["XDG_RUNTIME_DIR"] = str(runtime_dir)
        environment["WAYLAND_DISPLAY"] = "wayland-0"
    return environment


def run_native_probe(
    config: DisplayConfig,
    *,
    frames: int,
    binary: Path | str | None = None,
    device: str | None = None,
    color: tuple[int, int, int] | None = None,
    patch_size: int = 50,
    patch_corner: str = "bottom_right",
    patch_on: int = 255,
    patch_off: int = 0,
    probe_only: bool = False,
    lease: bool = False,
    frame_file: Path | str | None = None,
) -> dict[str, Any]:
    if frames <= 0:
        raise ValueError("frames must be positive")
    executable = Path(binary) if binary is not None else default_binary()
    command = [
        str(executable),
        "--connector",
        config.stimulus_connector,
        "--width",
        str(config.width_px),
        "--height",
        str(config.height_px),
        "--refresh",
        f"{config.refresh_hz:g}",
        "--tolerance",
        f"{config.refresh_tolerance_hz if config.require_exact_refresh else 1000000:g}",
        "--format",
        config.pixel_format,
        "--frames",
        str(frames),
        "--patch-size",
        str(patch_size),
        "--patch-corner",
        patch_corner,
        "--patch-on",
        str(patch_on),
        "--patch-off",
        str(patch_off),
        "--json",
    ]
    if probe_only:
        command.append("--probe-only")
    if lease:
        command.append("--lease")
    if device:
        command.extend(("--device", device))
    if color is not None:
        if len(color) != 3 or any(not 0 <= value <= 255 for value in color):
            raise ValueError("color must contain three values from 0 to 255")
        command.extend(("--color", ",".join(str(value) for value in color)))
    if frame_file is not None:
        command.extend(("--frame-file", str(frame_file)))
    timeout = max(10.0, frames / max(config.refresh_hz, 1.0) + 5.0)
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            **({"env": _lease_environment()} if lease else {}),
        )
    except FileNotFoundError as exc:
        raise NativeKmsError(f"native KMS probe is unavailable: {executable}") from exc
    except subprocess.TimeoutExpired as exc:
        raise NativeKmsError(f"native KMS probe timed out after {timeout:.1f}s") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        message = f"native KMS probe failed ({result.returncode}): {detail}"
        if _is_ownership_failure(detail, lease=lease):
            raise _ownership_failure(message, lease=lease)
        raise NativeKmsError(message)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise NativeKmsError("native KMS probe returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise NativeKmsError("native KMS probe returned a non-object result")
    validate_acquired_mode(payload, config)
    return payload


def _stop_native_stream(process: subprocess.Popen[bytes]) -> None:
    for signum, timeout_s in _STREAM_STOP_STEPS:
        if signum is not None:
            process.send_signal(signum)
        try:
            process.wait(timeout=timeout_s)
            return
        except subprocess.TimeoutExpired:
            continue


def _partial_payload(
    stdout: bytes, *, producer_frame_count: int, stopped_early: bool = False
) -> dict[str, Any] | None:
    """Return the trace a failed or stopped stream still reported, if any."""
    try:
        payload = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(payload, dict) or not payload.get("completed_frame_count"):
        return None
    # The native process sees an early end of input as a normal end.
    payload["aborted"] = stopped_early or bool(payload.get("aborted"))
    payload["producer_frame_count"] = producer_frame_count
    return payload


def run_native_sequence(
    config: DisplayConfig,
    frames: Iterable[DisplaySequenceFrame],
    *,
    binary: Path | str | None = None,
    patch_size: int = 50,
    patch_corner: str = "bottom_right",
    patch_on: int = 255,
    patch_off: int = 0,
    lease: bool = False,
    on_flip: Callable[[LiveFlip], None] | None = None,
) -> dict[str, Any]:
    """Run one continuous leased KMS session for a bounded frame stream.

    If the stream stops early, the raised exception carries the flip trace of the
    frames already shown as `display_payload`. This includes KeyboardInterrupt.

    `on_flip` is called from a background thread as each frame reaches the screen. It
    must return quickly; if it raises, the stream ends as failed. An older native build
    without live flip reporting refuses to start.
    """
    if patch_size <= 0 or not 0 <= patch_on <= 255 or not 0 <= patch_off <= 255:
        raise ValueError("invalid photodiode configuration")
    bytes_per_pixel = {"RGB565": 2, "XRGB8888": 4}.get(config.pixel_format)
    if bytes_per_pixel is None:
        raise ValueError(f"unsupported pixel format: {config.pixel_format}")
    frame_bytes = config.width_px * config.height_px * bytes_per_pixel
    executable = Path(binary) if binary is not None else default_binary()
    command = [
        str(executable),
        "--connector",
        config.stimulus_connector,
        "--width",
        str(config.width_px),
        "--height",
        str(config.height_px),
        "--refresh",
        f"{config.refresh_hz:g}",
        "--tolerance",
        f"{config.refresh_tolerance_hz if config.require_exact_refresh else 1000000:g}",
        "--format",
        config.pixel_format,
        "--patch-size",
        str(patch_size),
        "--patch-corner",
        patch_corner,
        "--patch-on",
        str(patch_on),
        "--patch-off",
        str(patch_off),
        "--stream",
        "--json",
    ]
    if lease:
        command.append("--lease")
    flip_source, flip_sink = os.pipe() if on_flip is not None else (-1, -1)
    if on_flip is not None:
        command.extend(("--flip-fd", str(flip_sink)))

    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            # Keep a terminal Ctrl-C away from the display process. This function ends
            # the stream on a frame boundary instead, which preserves the flip trace.
            process_group=0,
            pass_fds=(flip_sink,) if on_flip is not None else (),
            **({"env": _lease_environment()} if lease else {}),
        )
    except BaseException:
        if on_flip is not None:
            os.close(flip_source)
        raise
    finally:
        if on_flip is not None:
            # The native process has its own copy; reading ends when that one closes.
            os.close(flip_sink)
    frame_queue: Queue[DisplaySequenceFrame | None] = Queue(maxsize=_STREAM_QUEUE_CAPACITY)
    stop_producer = Event()
    producer_error: list[BaseException] = []
    writer_error: list[BaseException] = []
    output = {"stdout": b"", "stderr": b""}
    frame_count = 0
    producer_sequence = 0

    def produce_frames() -> None:
        try:
            for frame in frames:
                if producer_error:
                    return
                while not stop_producer.is_set():
                    try:
                        frame_queue.put(frame, timeout=0.1)
                        break
                    except Full:
                        continue
                if stop_producer.is_set():
                    return
        except BaseException as exc:  # noqa: BLE001 — propagate producer cancellation safely
            producer_error.append(exc)
        finally:
            while not stop_producer.is_set():
                try:
                    frame_queue.put(None, timeout=0.1)
                    return  # noqa: B012 — sentinel enqueue completed
                except Full:
                    continue

    def write_frames() -> None:
        nonlocal frame_count, producer_sequence
        assert process.stdin is not None
        try:
            process.stdin.write(_STREAM_HEADER.pack(_STREAM_MAGIC, _STREAM_VERSION, frame_bytes))
            while not stop_producer.is_set():
                frame = frame_queue.get()
                if frame is None:
                    if producer_error:
                        raise NativeKmsError(
                            f"display sequence producer failed: {producer_error[0]}"
                        )
                    break
                metadata = frame.metadata
                payload = bytes(frame.payload)
                if metadata.logical_frame_index != frame_count:
                    raise ValueError("display sequence frame indices are not contiguous")
                if metadata.producer_sequence != producer_sequence:
                    raise ValueError("display sequence producer sequence is not contiguous")
                if metadata.payload_size != len(payload) or len(payload) != frame_bytes:
                    raise ValueError("display sequence payload size does not match display")
                if metadata.photodiode_state not in {"on", "off"}:
                    raise ValueError("display sequence photodiode state is invalid")
                process.stdin.write(
                    _STREAM_FRAME_HEADER.pack(
                        metadata.logical_frame_index,
                        metadata.producer_sequence,
                        1 if metadata.photodiode_state == "on" else 0,
                        len(payload),
                    )
                )
                process.stdin.write(payload)
                frame_count += 1
                producer_sequence += 1
        except BaseException as exc:  # noqa: BLE001 — fail-safe native cleanup
            writer_error.append(exc)
            stop_producer.set()
        finally:
            # Every exit here is on a frame boundary, or the native process is gone.
            with suppress(OSError):
                process.stdin.close()

    def read_output(name: str, pipe: BinaryIO) -> None:
        output[name] = pipe.read()

    def read_flips() -> None:
        with open(flip_source, "rb", buffering=0) as source:
            pending = b""
            while chunk := source.read(_LIVE_FLIP.size * 64):
                pending += chunk
                usable = len(pending) - len(pending) % _LIVE_FLIP.size
                records, pending = pending[:usable], pending[usable:]
                for frame_index, kernel_ns, callback_ns in _LIVE_FLIP.iter_unpack(records):
                    if producer_error:
                        continue
                    try:
                        on_flip(LiveFlip(frame_index, kernel_ns or callback_ns, callback_ns))
                    except Exception as exc:  # noqa: BLE001 — ends the stream as failed
                        producer_error.append(exc)

    assert process.stdout is not None
    assert process.stderr is not None
    # A trace is larger than a pipe buffer, so something must always be reading it.
    readers = [
        Thread(target=read_output, args=("stdout", process.stdout), daemon=True),
        Thread(target=read_output, args=("stderr", process.stderr), daemon=True),
    ]
    if on_flip is not None:
        readers.append(Thread(target=read_flips, name="rpi-vstim-live-flips", daemon=True))
    producer = Thread(target=produce_frames, name="rpi-vstim-kms-stream-producer", daemon=True)
    writer = Thread(target=write_frames, name="rpi-vstim-kms-stream-writer", daemon=True)
    try:
        for thread in (*readers, producer, writer):
            thread.start()
        writer.join()
        stop_producer.set()
        producer.join()
        if writer_error:
            _stop_native_stream(process)
        for reader in readers:
            reader.join()
        process.wait()
    except BaseException as exc:
        stopped_early = writer.ident is None or writer.is_alive() or bool(writer_error)
        stop_producer.set()
        if writer.ident is None:
            process.stdin.close()
        # Discard queued frames and wake a writer that is waiting for the next one.
        with suppress(Empty):
            while True:
                frame_queue.get_nowait()
        with suppress(Full):
            frame_queue.put_nowait(None)
        _stop_native_stream(process)
        for thread in (*readers, producer, writer):
            if thread.ident is not None:
                thread.join(timeout=2.0)
        exc.display_payload = _partial_payload(  # type: ignore[attr-defined]
            output["stdout"], producer_frame_count=frame_count, stopped_early=stopped_early
        )
        raise
    stdout, stderr = output["stdout"], output["stderr"]
    if writer_error:
        detail = stderr.decode(errors="replace").strip()
        message = f"native KMS sequence input failed: {writer_error[0]}"
        partial = _partial_payload(stdout, producer_frame_count=frame_count, stopped_early=True)
        if _is_ownership_failure(detail, lease=lease):
            raise _ownership_failure(f"{message}: {detail}", lease=lease, display_payload=partial)
        raise NativeKmsError(f"{message}: {detail}" if detail else message, display_payload=partial)
    partial = _partial_payload(stdout, producer_frame_count=frame_count)
    if process.returncode != 0:
        detail = (stderr or stdout).decode(errors="replace").strip()
        message = f"native KMS sequence failed ({process.returncode}): {detail}"
        if _is_ownership_failure(detail, lease=lease):
            raise _ownership_failure(message, lease=lease, display_payload=partial)
        raise NativeKmsError(message, display_payload=partial)
    try:
        payload = json.loads(stdout.decode())
    except json.JSONDecodeError as exc:
        raise NativeKmsError("native KMS sequence returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise NativeKmsError("native KMS sequence returned a non-object result")
    if int(payload.get("completed_frame_count", -1)) != frame_count:
        raise NativeKmsError(
            "native KMS sequence completed a different frame count", display_payload=partial
        )
    try:
        validate_acquired_mode(payload, config)
    except NativeKmsError as exc:
        exc.display_payload = partial
        raise
    payload["producer_frame_count"] = frame_count
    return payload


def display_result_from_probe(
    payload: dict[str, Any],
    config: DisplayConfig,
    *,
    sequence_id: str,
) -> DisplayResult:
    required = (
        "connector",
        "selected_mode",
        "pixel_format",
        "requested_frame_count",
        "completed_frame_count",
    )
    missing = [name for name in required if name not in payload]
    if missing:
        raise NativeKmsError(f"native KMS result is missing fields: {', '.join(missing)}")
    if payload["connector"] != config.stimulus_connector:
        raise NativeKmsError("native KMS result selected an unexpected connector")
    if payload["pixel_format"] != config.pixel_format:
        raise NativeKmsError("native KMS result selected an unexpected pixel format")
    return DisplayResult(
        backend_name="kms",
        connector=str(payload["connector"]),
        mode=str(payload["selected_mode"]),
        pixel_format=str(payload["pixel_format"]),
        sequence_id=sequence_id,
        requested_frame_count=int(payload["requested_frame_count"]),
        completed_frame_count=int(payload["completed_frame_count"]),
        first_page_flip_kernel_event_ns=_optional_int(payload, "first_page_flip_kernel_event_ns"),
        last_page_flip_kernel_event_ns=_optional_int(payload, "last_page_flip_kernel_event_ns"),
        first_page_flip_callback_monotonic_ns=_timestamp(
            payload,
            "first_page_flip_callback_monotonic_ns",
            "first_page_flip_monotonic_ns",
        ),
        last_page_flip_callback_monotonic_ns=_timestamp(
            payload,
            "last_page_flip_callback_monotonic_ns",
            "last_page_flip_monotonic_ns",
        ),
        first_page_flip_callback_realtime_ns=_timestamp(
            payload,
            "first_page_flip_callback_realtime_ns",
            "first_page_flip_realtime_ns",
        ),
        last_page_flip_callback_realtime_ns=_optional_int(
            payload, "last_page_flip_callback_realtime_ns"
        ),
        timing_source=str(
            payload.get("timing_source", "legacy_callback_monotonic")
        ),
        kernel_timestamp_clock=str(payload.get("kernel_timestamp_clock", "unknown")),
        mean_vblank_interval_us=float(payload["mean_vblank_interval_us"]),
        std_vblank_interval_us=float(payload["std_vblank_interval_us"]),
        maximum_vblank_interval_us=float(payload["maximum_vblank_interval_us"]),
        missed_vblank_count=int(payload["missed_vblank_count"]),
        aborted=bool(payload["aborted"]),
        error=None,
        p95_vblank_interval_us=_optional_float(payload, "p95_vblank_interval_us"),
        p99_vblank_interval_us=_optional_float(payload, "p99_vblank_interval_us"),
        intervals_outside_tolerance=int(payload.get("intervals_outside_tolerance", 0)),
        estimated_dropped_frame_count=int(payload.get("estimated_dropped_frame_count", 0)),
        photodiode_state=_photodiode_state(payload),
    )


def _optional_float(payload: dict[str, Any], name: str) -> float | None:
    value = payload.get(name)
    return None if value is None else float(value)


def _optional_int(payload: dict[str, Any], name: str) -> int | None:
    value = payload.get(name)
    return None if value is None else int(value)


def _timestamp(payload: dict[str, Any], current: str, legacy: str) -> int | None:
    if current in payload:
        return _optional_int(payload, current)
    return _optional_int(payload, legacy)


def _photodiode_state(payload: dict[str, Any]) -> str | None:
    value = payload.get("photodiode")
    if not isinstance(value, dict):
        return None
    return str(value.get("frame_state")) if value.get("frame_state") is not None else None
