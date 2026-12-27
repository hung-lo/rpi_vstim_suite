from __future__ import annotations

import csv
import json
import os
import re
import tempfile
import threading
from dataclasses import asdict, dataclass, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any, TextIO

from .config import Config
from .event_log import EventLogger
from .provenance import collect_provenance, resolve_source_commit
from .schema import validate as validate_schema
from .schema import versioned
from .storage import StorageSnapshot, prepare_session_output_root, storage_snapshot
from .timestamps import monotonic_ns, utc_ns

_SESSION_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


def atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(_jsonable(value), handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class SessionContext:
    session_id: str
    protocol_name: str
    protocol_version: str
    session_root: Path
    created_utc_ns: int
    created_monotonic_ns: int
    resolved_config: dict[str, Any]
    random_seeds: dict[str, int]
    source_commit: str
    host_provenance: dict[str, Any]
    storage_start: StorageSnapshot


class SessionOutput:
    def __init__(
        self,
        context: SessionContext,
        reward_resolution: Any | None = None,
        operator_bait_provenance: dict[str, Any] | None = None,
        operator_session_metadata: dict[str, Any] | None = None,
    ) -> None:
        self.context = context
        self._reward_resolution = reward_resolution
        self._operator_bait_provenance = operator_bait_provenance or {}
        self._operator_session_metadata = operator_session_metadata
        self._reward_arbiter: Any | None = None
        self._manifest: dict[str, Any] = {}
        self._events: EventLogger | None = None
        self._event_lock = threading.Lock()
        self._display_stream: TextIO | None = None
        self._display_summary = {
            "schema_version": 1,
            "record_count": 0,
            "requested_frame_count": 0,
            "completed_frame_count": 0,
            "incomplete": True,
        }
        self._incomplete_marker: Path | None = None

    def write_initial_outputs(self) -> None:
        # A session ID is an immutable record identity, never an overwrite target.
        self.context.session_root.mkdir()
        self._incomplete_marker = self.context.session_root / ".session-incomplete"
        self._incomplete_marker.write_text("incomplete\n", encoding="utf-8")
        atomic_write_json(
            self.context.session_root / "resolved_config.json",
            versioned(self.context.resolved_config, "config"),
        )
        provenance = dict(self.context.host_provenance)
        provenance["storage_start"] = self.context.storage_start.as_dict()
        if self._reward_resolution is not None:
            provenance.update(self._reward_resolution.provenance_dict())
        provenance.update(self._operator_bait_provenance)
        if self._operator_session_metadata is not None:
            provenance["monitor_session_configuration"] = self._operator_session_metadata
        atomic_write_json(self.context.session_root / "provenance.json", provenance)
        self._manifest = {
            "schema_version": 2,
            "data_format_version": "phase4-v1",
            "session_id": self.context.session_id,
            "protocol": self.context.protocol_name,
            "protocol_version": self.context.protocol_version,
            "created_utc_ns": self.context.created_utc_ns,
            "random_seeds": self.context.random_seeds,
            "source_commit": self.context.source_commit,
            "status": "CREATED",
            "lifecycle": "CREATED",
            "phase": "00",
            "degraded": [],
            "incomplete": True,
            "storage_start": self.context.storage_start.as_dict(),
        }
        if self._operator_session_metadata is not None:
            self._manifest["monitor_session_configuration"] = self._operator_session_metadata
        self._write_manifest()
        self._events = EventLogger(self.context.session_root / "events.csv")
        self._events.open(["event", "lifecycle", "sequence_id", "timestamp_utc_ns", "detail"])
        self._display_stream = (self.context.session_root / "display_results.jsonl").open(
            "w", encoding="utf-8"
        )
        atomic_write_json(
            self.context.session_root / "display_results.json",
            self._display_summary,
        )
        self.record_event("SESSION_CREATED", lifecycle="CREATED")

    def attach_reward_arbiter(self, arbiter: Any) -> None:
        self._reward_arbiter = arbiter
        accounting = getattr(arbiter, "accounting", None)
        if accounting is not None:
            self._write_water_provenance(accounting)

    def _write_water_provenance(self, accounting: Any) -> None:
        path = self.context.session_root / "provenance.json"
        if not path.is_file():
            return
        provenance = json.loads(path.read_text(encoding="utf-8"))
        provenance["water_accounting"] = accounting.as_dict()
        atomic_write_json(path, provenance)

    def _write_reward_handoff_diagnostics(self) -> None:
        if self._reward_arbiter is None:
            return
        diagnostics = getattr(self._reward_arbiter, "event_handoff_diagnostics", dict)()
        if not diagnostics:
            return
        self._manifest["reward_event_handoff"] = diagnostics
        if self._manifest:
            self._write_manifest()
        path = self.context.session_root / "provenance.json"
        if path.is_file():
            provenance = json.loads(path.read_text(encoding="utf-8"))
            provenance["reward_event_handoff"] = diagnostics
            atomic_write_json(path, provenance)

    def _write_manifest(self) -> None:
        atomic_write_json(self.context.session_root / "session_manifest.json", self._manifest)

    def write_plan(self, plan: Any) -> None:
        value = plan.as_dict() if hasattr(plan, "as_dict") else plan
        atomic_write_json(self.context.session_root / "plan.json", versioned(value, "plan"))
        if isinstance(value, dict) and value.get("metadata", {}).get("selected_images"):
            atomic_write_json(
                self.context.session_root / "selected_image_table.json",
                {
                    "images": [
                        {"index": index, "image": image}
                        for index, image in enumerate(value["metadata"]["selected_images"], 1)
                    ]
                },
            )

    def write_preflight_report(self, report: Any) -> None:
        value = asdict(report) if is_dataclass(report) else report
        atomic_write_json(
            self.context.session_root / "preflight_report.json",
            versioned(value, "preflight"),
        )

    def write_cache_manifest(self, value: Any) -> None:
        value = asdict(value) if is_dataclass(value) else value
        atomic_write_json(
            self.context.session_root / "cache_manifest.json",
            versioned(value, "cache_manifest"),
        )

    def write_asset_manifest(self, value: Any) -> None:
        value = value.as_dict() if hasattr(value, "as_dict") else value
        atomic_write_json(
            self.context.session_root / "asset_manifest.json",
            versioned(value, "asset_manifest"),
        )
        entries = {
            item["relative_path"]: item
            for item in value.get("entries", [])
            if isinstance(item, dict) and "relative_path" in item
        }
        table_path = self.context.session_root / "selected_image_table.json"
        if table_path.is_file():
            table = json.loads(table_path.read_text(encoding="utf-8"))
            images = [
                row | {"sha256": entries[row["image"]]["sha256"]}
                for row in table.get("images", [])
                if row.get("image") in entries
            ]
            table["images"] = images
            atomic_write_json(table_path, table)
            provenance_path = self.context.session_root / "provenance.json"
            provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
            provenance.update(
                {
                    "asset_manifest_digest": value.get("source_manifest_sha256")
                    or value.get("manifest_hash"),
                    "selected_image_filenames": [row["image"] for row in images],
                    "selected_image_identities": [
                        {"filename": row["image"], "sha256": row["sha256"]}
                        for row in images
                    ],
                }
            )
            atomic_write_json(provenance_path, provenance)

    def write_display_result(self, result: Any) -> None:
        if self._display_stream is None:
            raise RuntimeError("session outputs are not initialized")
        value = asdict(result) if is_dataclass(result) else result
        value = versioned(value, "display_result")
        self._display_stream.write(json.dumps(_jsonable(value), sort_keys=True) + "\n")
        self._display_stream.flush()
        self._display_summary["record_count"] += 1
        if isinstance(value, dict):
            self._display_summary["requested_frame_count"] += int(
                value.get("requested_frame_count", 0)
            )
            self._display_summary["completed_frame_count"] += int(
                value.get("completed_frame_count", 0)
            )
        atomic_write_json(
            self.context.session_root / "display_results.json",
            self._display_summary,
        )

    def write_resource_summary(self, value: Any) -> None:
        value = asdict(value) if is_dataclass(value) else value
        atomic_write_json(
            self.context.session_root / "resource_summary.json",
            versioned(value, "resource_summary"),
        )

    def write_reward_provenance(self, resolution: Any) -> None:
        """Persist the frozen reward duration and calibration identity."""
        provenance_path = self.context.session_root / "provenance.json"
        provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
        values = (
            resolution.provenance_dict()
            if hasattr(resolution, "provenance_dict")
            else dict(resolution)
        )
        provenance.update(values)
        atomic_write_json(provenance_path, provenance)

    def record_event(
        self,
        event: str,
        *,
        lifecycle: str = "",
        sequence_id: str = "",
        detail: str = "",
    ) -> None:
        with self._event_lock:
            if self._events is None:
                raise RuntimeError("session outputs are not initialized")
            self._events.write(
                {
                    "event": event,
                    "lifecycle": lifecycle,
                    "sequence_id": sequence_id,
                    "timestamp_utc_ns": utc_ns(),
                    "detail": detail,
                }
            )

    def record_reward_event(self, event: Any) -> None:
        """Write a hardware reward event without changing the CSV schema."""
        value = event.as_dict() if hasattr(event, "as_dict") else dict(event)
        self.record_event(
            str(value["event"]),
            sequence_id=str(value.get("command_id", "")),
            detail=json.dumps(value, sort_keys=True, separators=(",", ":")),
        )

    def update_status(
        self,
        status: str,
        *,
        lifecycle: str | None = None,
        error: str | None = None,
        degraded: list[str] | None = None,
        cleanup_errors: list[str] | None = None,
    ) -> None:
        if not self._manifest:
            raise RuntimeError("session outputs are not initialized")
        if status == "COMPLETE" and self._manifest.get("cleanup_errors"):
            status = "CLEANUP_FAILED"
            error = error or "cleanup failed"
        self._manifest["status"] = status
        if lifecycle is not None:
            self._manifest["lifecycle"] = lifecycle
        if error is not None:
            self._manifest["error"] = error
        if degraded is not None:
            self._manifest["degraded"] = sorted(set(degraded))
        if cleanup_errors is not None:
            self._manifest["cleanup_errors"] = list(cleanup_errors)
        self._manifest["updated_utc_ns"] = utc_ns()
        self._write_manifest()
        atomic_write_json(self.context.session_root / "final_status.json", self._manifest)

    def close(self) -> None:
        if self._reward_arbiter is not None:
            accounting = getattr(self._reward_arbiter, "accounting", None)
            if accounting is not None:
                self._write_water_provenance(accounting)
            self._write_reward_handoff_diagnostics()
            try:
                self._reward_arbiter.close()
            except BaseException:
                self._write_reward_handoff_diagnostics()
                raise
            self._write_reward_handoff_diagnostics()
            self._reward_arbiter = None
        if self._display_stream is not None:
            self._display_stream.flush()
            os.fsync(self._display_stream.fileno())
            self._display_stream.close()
            self._display_stream = None
            self._display_summary["incomplete"] = False
            atomic_write_json(
                self.context.session_root / "display_results.json",
                self._display_summary,
            )
        if self._events is not None:
            with self._event_lock:
                self._events.close()
            self._events = None
        if self._manifest:
            try:
                storage_end = storage_snapshot(self.context.session_root).as_dict()
                self._manifest["storage_end"] = storage_end
                provenance_path = self.context.session_root / "provenance.json"
                provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
                provenance["storage_end"] = storage_end
                atomic_write_json(provenance_path, provenance)
            except OSError as exc:
                self._manifest["storage_end_error"] = str(exc)
            self._manifest["outputs_finalized"] = True
            self._manifest["incomplete"] = False
            self._write_manifest()
            atomic_write_json(self.context.session_root / "final_status.json", self._manifest)
            if self._incomplete_marker is not None:
                self._incomplete_marker.unlink(missing_ok=True)
                self._incomplete_marker = None


def new_session(
    config: Config,
    *,
    protocol_name: str | None = None,
    session_id: str = "phase00-simulation",
    seed: int = 0,
    operator_session_metadata: dict[str, Any] | None = None,
) -> SessionOutput:
    if not _SESSION_ID.fullmatch(session_id):
        raise ValueError("session_id contains unsupported characters")
    storage_start = prepare_session_output_root(config.paths.output_root)
    protocol = protocol_name or config.protocol.name
    source_commit = resolve_source_commit()
    context = SessionContext(
        session_id=session_id,
        protocol_name=protocol,
        protocol_version=config.protocol.version,
        session_root=config.paths.output_root / session_id,
        created_utc_ns=utc_ns(),
        created_monotonic_ns=monotonic_ns(),
        resolved_config=config.as_dict(),
        random_seeds={"protocol": seed},
        source_commit=source_commit,
        host_provenance=collect_provenance(source_commit=source_commit),
        storage_start=storage_start,
    )
    reward_resolution = None
    operator_bait_provenance: dict[str, Any] = {}
    if (
        config.hardware.reward_open_duration_ms is not None
        or config.hardware.reward_target_ul is not None
        or config.operator_controls.manual_bait_enabled
    ):
        from rpi_vstim.hardware.reward import resolve_reward_duration

    if (
        config.hardware.reward_open_duration_ms is not None
        or config.hardware.reward_target_ul is not None
    ):
        reward_resolution = resolve_reward_duration(config)
    operator_bait_provenance = {
        "operator_bait_enabled": config.operator_controls.manual_bait_enabled,
        "operator_bait_button_enabled": config.operator_controls.bait_button_enabled,
        "operator_bait_button_gpio": config.operator_controls.bait_button_gpio,
        "operator_bait_button_idle_level": config.operator_controls.bait_button_idle_level,
        "operator_bait_button_active_level": config.operator_controls.bait_button_active_level,
        "operator_bait_max_water_ul": config.operator_controls.max_manual_bait_water_ul,
        "operator_bait_auto_suction": config.operator_controls.bait_auto_suction,
    }
    if config.operator_controls.manual_bait_enabled:
        bait_resolution = resolve_reward_duration(
            config,
            target_volume_ul=config.operator_controls.bait_reward_ul,
        )
        operator_bait_provenance.update({
            "operator_bait_reward_target_ul": bait_resolution.target_volume_ul,
            "operator_bait_resolved_open_duration_ms": bait_resolution.open_duration_ms,
            "operator_bait_calibration_id": bait_resolution.calibration_id,
            "operator_bait_calibration_file_sha256": bait_resolution.calibration_sha256,
            "operator_bait_calibration_created_at": bait_resolution.calibration_created_at,
            "operator_bait_delivery_mode": bait_resolution.delivery_mode,
        })
    return SessionOutput(context, reward_resolution, operator_bait_provenance,
                         operator_session_metadata)


def _jsonable(value: Any) -> Any:
    if is_dataclass(value):
        return _jsonable(asdict(value))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def inspect_session(root: Path | str, *, deep_camera_qc: bool = False) -> dict[str, object]:
    """Inspect session state without changing any file."""
    session_root = Path(root).resolve()
    manifest_path = session_root / "session_manifest.json"
    final_path = session_root / "final_status.json"
    corrupt_artifacts: list[str] = []
    schema_errors: list[str] = []

    def read_json(path: Path, artifact: str) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            corrupt_artifacts.append(path.name)
            schema_errors.append(f"{path.name}: invalid JSON: {exc}")
            return {}
        error = validate_schema(value, artifact)
        if error is not None:
            corrupt_artifacts.append(path.name)
            schema_errors.append(f"{path.name}: {error}")
        return value if isinstance(value, dict) else {}

    manifest = read_json(manifest_path, "session_manifest")
    final_status = read_json(final_path, "session_manifest") if final_path.is_file() else manifest
    required = (
        "session_manifest.json",
        "resolved_config.json",
        "provenance.json",
        "plan.json",
        "events.csv",
        "final_status.json",
        "display_results.jsonl",
        "display_results.json",
    )
    missing = [name for name in required if not (session_root / name).is_file()]
    last_event = None
    events_path = session_root / "events.csv"
    if events_path.is_file():
        with events_path.open(encoding="utf-8", newline="") as handle:
            last_event = next(reversed(list(csv.DictReader(handle))), None)
    camera_manifest = session_root / "camera_manifest.json"
    cameras = read_json(camera_manifest, "camera_manifest").get("cameras", [])
    for name, artifact in (
        ("provenance.json", "provenance"),
        ("resolved_config.json", "config"),
        ("plan.json", "plan"),
        ("preflight_report.json", "preflight"),
        ("cache_manifest.json", "cache_manifest"),
        ("asset_manifest.json", "asset_manifest"),
        ("display_results.json", "display_summary"),
        ("resource_summary.json", "resource_summary"),
    ):
        if (session_root / name).is_file():
            read_json(session_root / name, artifact)
    clock_status = read_json(session_root / "clock_status.json", "clock_status")
    display_stream = session_root / "display_results.jsonl"
    stream_records = 0
    display_timing: dict[str, Any] | None = None
    if display_stream.is_file():
        with display_stream.open(encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except ValueError as exc:
                    corrupt_artifacts.append(display_stream.name)
                    schema_errors.append(f"{display_stream.name}:{line_number}: invalid JSON: {exc}")
                    continue
                error = validate_schema(value, "display_result")
                if error is not None:
                    corrupt_artifacts.append(display_stream.name)
                    schema_errors.append(f"{display_stream.name}:{line_number}: {error}")
                if isinstance(value, dict):
                    display_timing = {
                        name: value.get(name)
                        for name in (
                            "kernel_timestamp_clock",
                            "first_page_flip_kernel_event_ns",
                            "last_page_flip_kernel_event_ns",
                            "first_page_flip_callback_monotonic_ns",
                            "last_page_flip_callback_monotonic_ns",
                        )
                    }
                stream_records += 1
    summary_path = session_root / "display_results.json"
    if summary_path.is_file():
        summary = read_json(summary_path, "display_summary")
        if summary.get("record_count") != stream_records:
            corrupt_artifacts.append(summary_path.name)
            schema_errors.append(
                f"{summary_path.name}: record_count {summary.get('record_count')!r} "
                f"does not match JSONL records {stream_records}"
            )
    display_interval = None
    coverage_timing_source = None
    if display_timing:
        if display_timing.get("kernel_timestamp_clock") == "monotonic":
            start_ns = display_timing.get("first_page_flip_kernel_event_ns")
            end_ns = display_timing.get("last_page_flip_kernel_event_ns")
            if start_ns and end_ns:
                display_interval = (int(start_ns), int(end_ns))
                coverage_timing_source = "kernel_event_monotonic"
        if display_interval is None:
            start_ns = display_timing.get("first_page_flip_callback_monotonic_ns")
            end_ns = display_timing.get("last_page_flip_callback_monotonic_ns")
            if start_ns and end_ns:
                display_interval = (int(start_ns), int(end_ns))
                coverage_timing_source = "callback_monotonic"

    camera_ready_times: dict[str, int] = {}
    camera_events = session_root / "events.jsonl"
    if camera_events.is_file():
        with camera_events.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("event") == "CAMERA_READY":
                    camera_id = event.get("camera_id")
                    ready_ns = event.get("recording_ready_monotonic_ns") or event.get("monotonic_ns")
                    if camera_id is not None and ready_ns is not None:
                        camera_ready_times[str(camera_id)] = int(ready_ns)

    camera_fast_qc: list[dict[str, object]] = []
    camera_deep_qc: list[dict[str, object]] = []
    if any(
        isinstance(camera, dict)
        and (camera.get("backend") == "rpicam" or str(camera.get("output_path", "")).lower().endswith(".mp4"))
        for camera in cameras
    ):
        from rpi_vstim.camera.supervisor import probe_camera_output, verify_camera_output

        for camera in cameras:
            if not isinstance(camera, dict) or not (
                camera.get("backend") == "rpicam"
                or str(camera.get("output_path", "")).lower().endswith(".mp4")
            ):
                continue
            output = camera.get("output_path")
            relative_output = Path(output) if isinstance(output, str) else Path(".")
            output_path = (session_root / relative_output).resolve()
            if relative_output.is_absolute() or not output_path.is_relative_to(session_root):
                fast_qc: dict[str, Any] = {
                    "ok": False,
                    "verification_method": "ffprobe_stream_metadata",
                    "verification_error": "camera output path escapes session directory",
                    "scientific_interval_covered": None,
                }
            else:
                fast_qc = verify_camera_output(
                    output_path,
                    expected={
                        "codec": camera.get("pixel_format_or_codec"),
                        "width_px": camera.get("requested_width_px"),
                        "height_px": camera.get("requested_height_px"),
                        "fps": camera.get("requested_fps"),
                    },
                    camera_start_monotonic_ns=camera.get("start_monotonic_ns"),
                    camera_ready_monotonic_ns=(
                        camera.get("recording_ready_monotonic_ns")
                        or camera_ready_times.get(str(camera.get("camera_id", "")))
                    ),
                    camera_stop_monotonic_ns=camera.get("stop_monotonic_ns"),
                    scientific_interval_monotonic_ns=display_interval,
                    coverage_timing_source=coverage_timing_source,
                )
            camera_fast_qc.append({"camera_id": camera.get("camera_id"), **fast_qc})
            if not fast_qc["ok"]:
                corrupt_artifacts.append("camera_output")
                schema_errors.append(
                    f"camera {camera.get('camera_id', '<unknown>')}: "
                    f"{fast_qc.get('verification_error', 'fast MP4 verification failed')}"
                )
            if deep_camera_qc:
                deep: dict[str, Any] = {"camera_id": camera.get("camera_id"), "ok": False}
                if output_path.is_relative_to(session_root):
                    try:
                        payload = probe_camera_output(output_path, count_frames=True, timeout_s=3600)
                        streams = payload.get("streams")
                        stream = streams[0] if isinstance(streams, list) and streams else {}
                        count = int(stream.get("nb_read_frames", 0)) if isinstance(stream, dict) else 0
                        if count > 0:
                            deep.update(ok=True, decoded_frame_count=count)
                        else:
                            deep["error"] = "exhaustive probe found no decoded frames"
                    except Exception as exc:  # noqa: BLE001 — report offline QC failures
                        deep["error"] = str(exc)
                else:
                    deep["error"] = "camera output path escapes session directory"
                camera_deep_qc.append(deep)
                if not deep["ok"]:
                    corrupt_artifacts.append("camera_deep_qc")
                    schema_errors.append(
                        f"camera {camera.get('camera_id', '<unknown>')} deep QC: "
                        f"{deep.get('error', 'failed')}"
                    )
    missing_camera_outputs = []
    for camera in cameras:
        output = camera.get("output_path")
        if (
            camera.get("verification_state") == "recorded"
            and isinstance(output, str)
            and not (session_root / output).is_file()
        ):
            missing_camera_outputs.append(output)
            corrupt_artifacts.append("camera_output")
    orphan_artifacts = sorted(
        str(path.relative_to(session_root))
        for path in session_root.rglob("*")
        if path.is_file()
        and path.name.startswith(".")
        and path.name != ".session-incomplete"
    )
    if orphan_artifacts:
        corrupt_artifacts.append("orphan_temporary_files")
    if manifest and final_status and manifest.get("status") != final_status.get("status"):
        corrupt_artifacts.append("final_status.json")
        schema_errors.append("final_status.json: status disagrees with session_manifest.json")
    terminal = final_status.get("status") in {"COMPLETE", "FAILED", "INTERRUPTED", "CLEANUP_FAILED"}
    return {
        "session_root": str(session_root),
        "status": "CORRUPT" if corrupt_artifacts else final_status.get("status", "UNKNOWN"),
        "lifecycle": final_status.get("lifecycle", "UNKNOWN"),
        "last_event": last_event,
        "required_files_present": not missing,
        "missing_required_files": missing,
        "camera_outcomes": cameras,
        "camera_fast_qc": camera_fast_qc,
        "camera_deep_qc": camera_deep_qc if deep_camera_qc else None,
        "missing_camera_outputs": missing_camera_outputs,
        "orphan_artifacts": orphan_artifacts,
        "corrupt_artifacts": sorted(set(corrupt_artifacts)),
        "schema_errors": schema_errors,
        "clock_warnings": clock_status.get("warnings", []),
        "incomplete": bool(
            (session_root / ".session-incomplete").exists()
            or manifest.get("incomplete", True)
            or not terminal
        ),
    }
