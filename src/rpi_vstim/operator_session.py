"""Run a session for a supervisor such as rpi_rig_monitor instead of for a terminal.

Every command that supports this takes the same options. The control socket opens before the
session is prepared, so the supervisor can show progress and cancel; the session itself starts
only on its START command.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .control import (
    ExperimentControl,
    ExperimentState,
    UnixControlServer,
    default_control_socket_path,
)
from .core.config import ConfigError
from .core.interrupts import session_signals
from .core.natural_image_demo import write_operator_control_metadata
from .telemetry.payloads import TelemetryMessage
from .telemetry.publisher import SharedTelemetry, TelemetryPublisher, UdpTelemetryPublisher

_STATUS_INTERVAL_S = 0.5
_TERMINAL = {ExperimentState.COMPLETE, ExperimentState.ERROR, ExperimentState.ABORTED}


def add_operator_options(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--operator-control", action="store_true",
        help="wait in READY for local supervisor commands",
    )
    command.add_argument(
        "--control-socket", type=Path, help="owner-only Unix control socket path"
    )
    command.add_argument(
        "--control-state-file", type=Path,
        help="unique path for durable owner-only operator lifecycle JSON",
    )
    command.add_argument(
        "--operator-session-metadata", type=Path,
        help="supervisor-created parameter/profile provenance JSON",
    )
    command.add_argument(
        "--telemetry-port", type=int, help="optional local UDP status destination port"
    )


def refuse_operator_options(args: argparse.Namespace) -> None:
    """The other operator options mean nothing without --operator-control."""
    if (
        args.control_socket is not None
        or args.control_state_file is not None
        or args.operator_session_metadata is not None
        or args.telemetry_port is not None
    ):
        raise ConfigError(
            "--control-socket, --control-state-file, --operator-session-metadata, and "
            "--telemetry-port require --operator-control"
        )


def load_operator_session_metadata(
    path: Path | None,
    *,
    session_id: str,
    mouse_id: str,
    protocol: str,
    parameters_match: Callable[[dict[str, Any], dict[str, Any]], bool],
) -> dict[str, Any] | None:
    """Read and validate the supervisor's immutable launch provenance sidecar.

    `parameters_match` gets the parameters and the overrides among them, and says whether
    they describe the session that is about to run.
    """
    if path is None:
        return None
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or path.is_symlink()
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size > 65536):
            raise ConfigError("operator session metadata permissions or size are invalid")
        value = json.loads(path.read_text(encoding="utf-8"))
    except ConfigError:
        raise
    except (OSError, ValueError) as exc:
        raise ConfigError("operator session metadata is unreadable or malformed") from exc
    expected = {"schema_version", "session_id", "protocol_id", "engine_protocol_id",
                "preset_id", "subject_id", "profile", "parameters", "parameter_overrides"}
    if not isinstance(value, dict) or set(value) != expected:
        raise ConfigError("operator session metadata has an invalid schema")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ConfigError("operator session metadata has an unsupported schema version")
    if (value["session_id"] != session_id
            or value["protocol_id"] != protocol.replace("-", "_")
            or value["engine_protocol_id"] != protocol
            or not isinstance(value["preset_id"], str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value["preset_id"])
            or value["subject_id"] != mouse_id):
        raise ConfigError(f"operator session metadata does not match this {protocol} launch")
    parameters, overrides = value["parameters"], value["parameter_overrides"]
    if (not isinstance(parameters, dict) or not isinstance(overrides, dict)
            or set(overrides) - set(parameters)
            or not parameters_match(parameters, overrides)):
        raise ConfigError("operator session metadata parameters do not match the resolved plan")
    profile = value["profile"]
    if profile is not None:
        if (not isinstance(profile, dict) or set(profile) != {"profile_id", "name", "version"}
                or not isinstance(profile["profile_id"], str)
                or not re.fullmatch(r"profile-[0-9a-f]{32}", profile["profile_id"])
                or not isinstance(profile["name"], str) or not profile["name"]
                or len(profile["name"]) > 64 or type(profile["version"]) is not int
                or profile["version"] < 1):
            raise ConfigError("operator session metadata profile identity is invalid")
    return value


def natural_image_status(status: dict[str, Any]) -> TelemetryMessage | None:
    """The packet that reports a natural-image session's state."""
    if status["state"] == "PREPARING":
        return None
    protocol_state = status["protocol_state"]
    stimulus_state = protocol_state.get("stimulus_state")
    if status["state"] in {"COMPLETE", "ERROR", "ABORTED"}:
        stimulus_state = {
            "phase": status["state"], "stimulus_kind": "gray", "image_id": None,
            "image_index": None, "image_filename": None, "sequence_index": None,
        }
    return TelemetryMessage(
        "lifecycle", status["session_id"], status["protocol"], status["state"],
        session=status["session"],
        hardware=status["hardware"],
        integrity=status["integrity"],
        protocol_state=protocol_state,
        stimulus_state=stimulus_state,
        lick_state=protocol_state.get("lick_state"),
        capabilities=status["capabilities"],
        elapsed_s=status["elapsed_s"],
        eta_s=status["eta_s"],
        control_schema_version=status["control_schema_version"],
    )


# The session runs on a worker thread, which cannot receive signals itself.
@session_signals()
def run_operator_session(
    *,
    session_id: str,
    protocol: str,
    prepare: Callable[[ExperimentControl, TelemetryPublisher | None], dict[str, Any]],
    run: Callable[[ExperimentControl], Any],
    socket_path: Path | None,
    state_file_path: Path | None,
    telemetry_port: int | None,
    status_message: Callable[[dict[str, Any]], TelemetryMessage | None] = natural_image_status,
) -> int:
    control: ExperimentControl | None = None
    endpoint: UnixControlServer | None = None
    publisher: UdpTelemetryPublisher | None = None
    telemetry: SharedTelemetry | None = None
    reporter: threading.Thread | None = None
    ending = threading.Event()

    def publish_status() -> None:
        if telemetry is not None and (message := status_message(control.status())) is not None:
            telemetry.publish(message)

    def report_regularly() -> None:
        # Its own thread, because preparing and saving keep the others busy.
        while not ending.wait(_STATUS_INTERVAL_S):
            publish_status()

    try:
        control = ExperimentControl(
            session_id=session_id,
            protocol=protocol,
            run=run,
            control_state_file=state_file_path,
        )
        endpoint = UnixControlServer(
            socket_path or default_control_socket_path(session_id), control.handle_request
        )
        if telemetry_port is not None:
            if not 1 <= telemetry_port <= 65_535:
                raise ValueError("telemetry port must be between 1 and 65535")
            try:
                publisher = UdpTelemetryPublisher("127.0.0.1", telemetry_port)
                telemetry = SharedTelemetry(publisher)
            except OSError as exc:
                print(f"warning: optional telemetry unavailable: {exc}", file=sys.stderr)
        endpoint.start()
        publish_status()
        reporter = threading.Thread(
            target=report_regularly, name="rpi-vstim-status", daemon=True
        )
        reporter.start()
        prepared = prepare(control, telemetry)
        control.planned_duration_s = prepared["duration_s"]
        if isinstance(prepared.get("protocol_state"), dict):
            control.update_snapshot(protocol_state=prepared["protocol_state"])
        if control.state == ExperimentState.PREPARING:
            control.mark_ready()
        print(json.dumps({
            "session_id": session_id,
            "protocol": protocol,
            "state": control.state.value,
            "control_socket": str(endpoint.path),
            "control_state_file": str(state_file_path) if state_file_path else None,
            "control_instance_id": control.control_instance_id,
            "capabilities": control.status()["capabilities"],
            "resolved_display": prepared.get("resolved_display"),
            "output_location": prepared.get("output_location"),
        }, sort_keys=True), flush=True)
        publish_status()
        control.wait()
        control.join()
        result = control.result
        session_root = None
        if result is not None:
            session_root = getattr(result, "session_root", None)
            if session_root is None:
                session = getattr(result, "session", None)
                session_root = getattr(getattr(session, "context", None), "session_root", None)
            if session_root is not None:
                write_operator_control_metadata(Path(session_root), control.provenance())
        status = control.status()
        print(json.dumps({
            "session_id": session_id,
            "protocol": protocol,
            "state": status["state"],
            "session_root": str(session_root) if session_root else None,
            "error": status["error"],
        }, sort_keys=True))
        if status["state"] == "COMPLETE":
            return 0
        return 130 if status["state"] == "ABORTED" else 1
    except KeyboardInterrupt:
        if control is not None:
            control.handle_request({
                "schema_version": 1,
                "request_id": f"local-ctrl-c-{time.monotonic_ns()}",
                "command": "abort",
            })
            control.wait()
            control.join()
        return 130
    except Exception as exc:  # noqa: BLE001 - preserve a durable ERROR for preparation failures.
        if control is not None:
            try:
                control.fail_preparation(str(exc))
            except Exception as state_error:  # noqa: BLE001 - keep the original failure primary.
                print(f"operator state persistence failed: {state_error}", file=sys.stderr)
        print(f"operator-controlled run failed: {exc}", file=sys.stderr)
        return 2
    finally:
        ending.set()
        if reporter is not None:
            reporter.join(timeout=2.0)
        if control is not None and control.state in _TERMINAL:
            publish_status()
        if endpoint is not None:
            endpoint.close()
        if publisher is not None:
            publisher.close()
