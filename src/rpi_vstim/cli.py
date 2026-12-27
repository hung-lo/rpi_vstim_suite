"""Small, non-hardware Phase 00 command-line surface."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import stat
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from . import __version__
from .audio import AudioError, FakeAudio, SoundDeviceAudio
from .behavior_cli import COMMANDS as BEHAVIOR_COMMANDS
from .behavior_cli import add_behavior_parsers, behavior_command
from .control import (
    ExperimentControl,
    ExperimentState,
    UnixControlServer,
    default_control_socket_path,
)
from .core.config import CameraDeviceConfig, ConfigError, DisplayConfig, load_config
from .core.dry_run import build_dry_run_report
from .core.interrupts import session_signals
from .core.natural_image_demo import (
    AudioCoexistenceSettings,
    prepare_natural_image_demo,
    run_natural_image_demo,
    write_operator_control_metadata,
)
from .core.runtime import run_simulated_session
from .core.session import inspect_session
from .core.virtual_rig import run_virtual_session
from .display.diagnostics import (
    DisplayProbeError,
    display_inventory,
    display_probe,
    discover_modetest,
    format_display_inventory,
)
from .display.discovery import (
    DisplayInventory,
    DisplaySelectionError,
    connected_hdmi_connectors,
    select_display,
)
from .display.kms import KmsDisplayBackend
from .display.native_probe import NativeKmsError, run_native_probe
from .display.photodiode import PhotodiodePatch
from .doctor import inspect_machine
from .hardware.lgpio_backend import LgpioBackend
from .hardware.operator_bait import LgpioOperatorBaitMonitor
from .hardware.operator_control import (
    JsonlEventLog,
    OperatorControlError,
    OperatorControlService,
    send_manual_bait,
)
from .hardware.water_service import (
    WaterHoldStateMachine,
    WaterServiceController,
    validate_service_button_gpio,
    validate_service_seconds,
)
from .protocols import available_protocols, get_protocol
from .protocols.audio_pilot import AudioPilotSettings, run_audio_pilot
from .telemetry.benchmark import run_benchmark
from .telemetry.lick_state import LickTelemetryState
from .telemetry.payloads import TelemetryMessage
from .telemetry.publisher import UdpTelemetryPublisher


def _load_operator_session_metadata(
    path: Path | None,
    *,
    session_id: str,
    mouse_id: str,
    image_count: int | None,
) -> dict[str, object] | None:
    """Read and validate the supervisor's immutable launch provenance sidecar."""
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
            or value["protocol_id"] != "natural_images"
            or value["engine_protocol_id"] != "natural-images"
            or not isinstance(value["preset_id"], str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value["preset_id"])
            or value["subject_id"] != mouse_id):
        raise ConfigError("operator session metadata does not match this Natural Images launch")
    parameters = value["parameters"]
    overrides = value["parameter_overrides"]
    if (not isinstance(parameters, dict) or set(parameters) != {"image_count"}
            or type(parameters["image_count"]) is not int
            or parameters["image_count"] < 1 or parameters["image_count"] > 2800
            or parameters["image_count"] != image_count
            or not isinstance(overrides, dict) or set(overrides) - set(parameters)
            or any(type(item) is not int or item < 1 or item > 2800
                   for item in overrides.values())):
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


class InteractiveDisplaySelectionCancelled(Exception):
    """Raised when a user exits the optional display menu before session setup."""


def _interactive_display_enabled(args, config) -> bool:
    return bool(
        config.display.backend == "kms"
        and config.protocol.parameters.get("compatibility_profile") == "portable_display_only"
        and config.display.selection_policy == "auto_single"
        and not config.display.stimulus_connector
        and args.stimulus_connector is None
        and not args.as_json
        and not args.operator_control
        and args.operator_session_metadata is None
        and sys.stdin.isatty()
        and sys.stdout.isatty()
        and not (
            os.environ.get("CI")
            or os.environ.get("INVOCATION_ID")
            or os.environ.get("NOTIFY_SOCKET")
        )
    )


def _prompt_stimulus_connector(
    inventory: DisplayInventory,
    config: DisplayConfig,
    *,
    input_func=None,
) -> str:
    candidates = connected_hdmi_connectors(inventory)
    modes = {}
    print("Multiple HDMI displays detected:")
    for index, connector in enumerate(candidates, start=1):
        try:
            selection = select_display(
                inventory,
                replace(config, stimulus_connector=connector.name),
                role="stimulus",
            )
        except DisplaySelectionError:
            modes[index] = None
            print(f"  [{index}] {connector.name}  no usable supported mode")
        else:
            modes[index] = selection.mode
            preferred = " (preferred)" if selection.mode.preferred else ""
            print(
                f"  [{index}] {connector.name}  "
                f"{selection.mode.width_px}x{selection.mode.height_px} "
                f"@ {selection.mode.refresh_hz:.2f} Hz{preferred}"
            )
    read_input = input if input_func is None else input_func
    for attempt in range(3):
        try:
            choice = read_input(f"Select stimulus display [1-{len(candidates)}] (or q to cancel): ").strip()
        except (EOFError, KeyboardInterrupt) as exc:
            raise InteractiveDisplaySelectionCancelled from exc
        if not choice or choice.lower() in {"q", "quit", "cancel"}:
            raise InteractiveDisplaySelectionCancelled
        try:
            index = int(choice)
        except ValueError:
            index = 0
        if 1 <= index <= len(candidates):
            if modes[index] is None:
                raise DisplaySelectionError(
                    f"{candidates[index - 1].name} has no supported mode usable by this profile"
                )
            return candidates[index - 1].name
        if attempt < 2:
            print(f"Invalid selection. Enter a number from 1 to {len(candidates)}, or q to cancel.")
    names = ", ".join(connector.name for connector in candidates)
    raise DisplaySelectionError(
        f"No valid display selected after 3 attempts. Specify --stimulus-connector from: {names}."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rpi-vstim")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command")

    commands.add_parser("list-protocols", help="list available protocol implementations")
    preflight = commands.add_parser("preflight", help="report production contracts without hardware")
    preflight.add_argument("--config", type=Path)
    preflight.add_argument("--protocol", choices=[p.name for p in available_protocols()])
    preflight.add_argument("--seed", type=int, default=0)
    preflight.add_argument("--json", action="store_true", dest="as_json")
    inspect = commands.add_parser("inspect-session", help="inspect a session without mutating it")
    inspect.add_argument("path", type=Path)
    inspect.add_argument("--json", action="store_true", dest="as_json")
    inspect.add_argument(
        "--deep-camera-qc",
        action="store_true",
        help="optionally count every decodable camera frame; may take a long time",
    )
    session = commands.add_parser("session", help="session artifact operations")
    session_commands = session.add_subparsers(dest="session_command", required=True)
    validate_session = session_commands.add_parser(
        "validate", help="validate a session without mutating it"
    )
    validate_session.add_argument("path", type=Path)
    validate_session.add_argument("--json", action="store_true", dest="as_json")
    doctor = commands.add_parser("doctor", help="inspect machine capabilities without changing them")
    doctor.add_argument("--config", type=Path, help="TOML profile for the output root")
    doctor.add_argument("--json", action="store_true", dest="as_json")

    telemetry = commands.add_parser("telemetry", help="local telemetry transport checks")
    telemetry_commands = telemetry.add_subparsers(dest="telemetry_command", required=True)
    telemetry_demo = telemetry_commands.add_parser("demo", help="send schema messages to loopback")
    telemetry_demo.add_argument("--messages", type=int, default=4)
    telemetry_demo.add_argument("--json", action="store_true", dest="as_json")
    telemetry_benchmark = telemetry_commands.add_parser(
        "benchmark", help="measure local telemetry handoff latency"
    )
    telemetry_benchmark.add_argument("--messages", type=int, default=1000)

    hardware = commands.add_parser("hardware", help="hardware discovery and diagnostics")
    hardware_commands = hardware.add_subparsers(dest="hardware_command", required=True)
    display_probe_command = hardware_commands.add_parser(
        "display-probe", help="read DRM connectors and configured display modes"
    )
    display_probe_command.add_argument("--config", type=Path, help="TOML configuration file")
    display_probe_command.add_argument("--json", action="store_true", dest="as_json")
    display_list_command = hardware_commands.add_parser(
        "display-list", help="list DRM connectors and supported modes without modesetting"
    )
    display_list_command.add_argument("--config", type=Path, help="show the configured selection")
    display_list_command.add_argument("--json", action="store_true", dest="as_json")
    kms_probe_command = hardware_commands.add_parser(
        "kms-probe", help="native DRM resource probe without modesetting"
    )
    kms_probe_command.add_argument("--config", type=Path, help="TOML configuration file")
    kms_probe_command.add_argument("--binary", type=Path, help="native kms_probe executable")
    kms_probe_command.add_argument("--device", help="DRM card; omitted scans card*")
    kms_probe_command.add_argument("--lease", action="store_true")
    kms_probe_command.add_argument("--json", action="store_true", dest="as_json")
    kms_smoke_command = hardware_commands.add_parser(
        "kms-smoke", help="short native DRM page-flip smoke test with restoration"
    )
    kms_smoke_command.add_argument("--config", type=Path, help="TOML configuration file")
    kms_smoke_command.add_argument("--binary", type=Path, help="native kms_probe executable")
    kms_smoke_command.add_argument("--device", help="DRM card; omitted scans card*")
    kms_smoke_command.add_argument("--frames", type=int, default=60)
    kms_smoke_command.add_argument("--lease", action="store_true")
    kms_smoke_command.add_argument("--json", action="store_true", dest="as_json")
    render_smoke_command = hardware_commands.add_parser(
        "kms-render-smoke", help="display-only production-renderer smoke test"
    )
    render_smoke_command.add_argument("--config", type=Path, help="TOML configuration file")
    render_smoke_command.add_argument("--binary", type=Path, help="native kms_probe executable")
    render_smoke_command.add_argument("--frames", type=int, default=300)
    render_smoke_command.add_argument("--lease", action="store_true")
    render_smoke_command.add_argument("--json", action="store_true", dest="as_json")

    operator = commands.add_parser("operator", help="headless operator controls")
    operator_commands = operator.add_subparsers(dest="operator_command", required=True)
    operator_bait = operator_commands.add_parser("bait", help="request one calibrated manual bait")
    operator_bait.add_argument("--config", type=Path)
    operator_bait.add_argument("--json", action="store_true", dest="as_json")
    operator_service = operator_commands.add_parser(
        "service", help="run legacy GPIO23 or keyboard manual-bait controls"
    )
    operator_service.add_argument("--config", type=Path)
    operator_service.add_argument("--session-id", default="operator-control")
    operator_service.add_argument("--no-keyboard", action="store_true")

    water = commands.add_parser("water", help="operator-only plumbing controls")
    water_commands = water.add_subparsers(dest="water_command", required=True)
    water_prime = water_commands.add_parser("prime", help="open reward_left continuously for a duration")
    water_prime.add_argument("--seconds", type=float, required=True)
    water_prime.add_argument("--config", type=Path)
    water_prime.add_argument("--json", action="store_true", dest="as_json")
    water_service = water_commands.add_parser(
        "service", help="legacy GPIO23 button plumbing service (not current Pi 5 rig)"
    )
    water_service.add_argument("--config", type=Path)

    config = commands.add_parser("config", help="validate configuration")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    validate = config_commands.add_parser("validate")
    validate.add_argument("path", type=Path, nargs="?", help="TOML file")
    validate.add_argument("--experimental", action="store_true")
    legacy = config_commands.add_parser(
        "import-legacy", help="turn an older rig's JSON settings into a TOML file and a report"
    )
    legacy.add_argument("legacy_json", type=Path)
    legacy.add_argument("--output", type=Path, help="default: beside the JSON file")

    run = commands.add_parser("run", help="check or simulate a protocol's plan")
    run.add_argument("protocol", choices=[p.name for p in available_protocols()])
    run.add_argument("--camera", action="store_true", help="enable configured local cameras")
    run.add_argument("--cameras", help="comma-separated configured local camera IDs or 'all'")
    run.add_argument("--simulate", action="store_true", help="run the hardware-independent simulation")
    run.add_argument("--config", type=Path, help="TOML configuration file")
    run.add_argument("--output-root", type=Path, help="simulation session output directory")
    run.add_argument("--session-id", default="simulation")
    run.add_argument("--seed", type=int, default=0)
    run.add_argument("--dry-run", action="store_true", help="report production contracts without hardware")
    run.add_argument("--json", action="store_true", dest="as_json")

    natural_images = commands.add_parser("natural-images", help="real natural-image demonstrations")
    natural_image_commands = natural_images.add_subparsers(dest="natural_image_command", required=True)
    natural_image_run = natural_image_commands.add_parser(
        "run", help="run natural images with optional licks, cameras, and pilot audio"
    )
    natural_image_run.add_argument("--mouse-id", required=True)
    natural_image_run.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).resolve().parents[2]
        / "config"
        / "rigs"
        / "pi5_natural_image_demo.example.toml",
    )
    natural_image_run.add_argument("--output-root", type=Path)
    natural_image_run.add_argument("--session-id")
    natural_image_run.add_argument("--seed", type=int, default=0)
    natural_image_run.add_argument("--image-count", type=int)
    natural_image_run.add_argument(
        "--stimulus-connector",
        help="select a connected HDMI connector for this run, overriding the TOML value",
    )
    natural_image_run.add_argument(
        "--display-ownership",
        choices=("lease", "direct"),
        help="explicit KMS ownership mode; direct requires exclusive DRM access",
    )
    natural_image_run.add_argument("--licks", action="store_true")
    natural_image_run.add_argument("--cameras", action="store_true")
    natural_image_run.add_argument("--camera-preview", action="store_true")
    natural_image_run.add_argument(
        "--audio-coexistence", action="store_true",
        help="play the configured pilot audio schedule in the same session",
    )
    natural_image_run.add_argument(
        "--audio-config",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "config/rigs/pi5_audio_pilot.example.toml",
        help="audio pilot profile containing the unique USB device match and gains",
    )
    natural_image_run.add_argument("--native-binary", type=Path)
    natural_image_run.add_argument("--operator-control", action="store_true", help="wait in READY for local supervisor commands")
    natural_image_run.add_argument(
        "--simulate", action="store_true",
        help="use a fake display and simulated session; requires --output-root",
    )
    natural_image_run.add_argument("--control-socket", type=Path, help="owner-only Unix control socket path")
    natural_image_run.add_argument(
        "--control-state-file", type=Path,
        help="unique path for durable owner-only operator lifecycle JSON",
    )
    natural_image_run.add_argument(
        "--operator-session-metadata", type=Path,
        help="supervisor-created parameter/profile provenance JSON",
    )
    natural_image_run.add_argument("--telemetry-port", type=int, help="optional local UDP status destination port")
    natural_image_run.add_argument("--json", action="store_true", dest="as_json")

    audio_pilot = commands.add_parser("audio-pilot", help="run the engineering USB-audio pilot")
    audio_pilot.add_argument("--config", type=Path, default=Path(__file__).resolve().parents[2]
                             / "config/rigs/pi5_audio_pilot.example.toml")
    audio_pilot.add_argument("--output-root", type=Path)
    audio_pilot.add_argument("--session-id")
    audio_pilot.add_argument("--seed", type=int)
    audio_pilot.add_argument("--smoke", action="store_true", help="2 repeats per sound (6 trials)")
    audio_pilot.add_argument("--simulate", action="store_true", help="use fake audio without waiting")
    audio_pilot.add_argument("--json", action="store_true", dest="as_json")

    protocol_root = Path(__file__).resolve().parents[2] / "config" / "protocols"
    rig_default = Path(__file__).resolve().parents[2] / "config/rigs/pi5_natural_image_demo.example.toml"
    for protocol_name, protocol_filename, description in (
        ("drifting-gratings", "drifting_gratings.example.toml", "sinusoidal drifting gratings"),
        ("retinotopy", "retinotopy.example.toml", "moving adjacent-bar retinotopy"),
    ):
        mapping = commands.add_parser(protocol_name, help=f"{description} protocol")
        mapping_commands = mapping.add_subparsers(dest="visual_mapping_action", required=True)
        for action in ("preview", "build-cache", "run"):
            command = mapping_commands.add_parser(action)
            command.add_argument("--config", type=Path, default=rig_default, help="rig TOML profile")
            command.add_argument(
                "--protocol-config",
                type=Path,
                default=protocol_root / protocol_filename,
                help="protocol-specific TOML settings",
            )
            if action == "preview":
                command.add_argument("--output", type=Path)
            else:
                command.add_argument("--cache-root", type=Path)
            if action == "run":
                command.add_argument("--output-root", type=Path)
                command.add_argument("--session-id")
                command.add_argument("--seed", type=int)
                command.add_argument("--cameras", action="store_true", help="record both configured local cameras")
                command.add_argument("--simulate", action="store_true", help="use the fake display backend")
                command.add_argument("--native-binary", type=Path)
                command.add_argument("--json", action="store_true", dest="as_json")

    add_behavior_parsers(commands)

    virtual = commands.add_parser("virtual-run", help="run a production-shaped virtual rig")
    virtual.add_argument("protocol", choices=[p.name for p in available_protocols()])
    virtual.add_argument("--output-root", type=Path, required=True)
    virtual.add_argument("--session-id", default="virtual-session")
    virtual.add_argument("--seed", type=int, default=0)
    virtual.add_argument("--camera-mode", default="normal")
    virtual.add_argument("--fail-camera", default="")
    virtual.add_argument("--interrupt", action="store_true")
    virtual.add_argument("--fault", choices=(
        "session_metadata_write", "storage_low_space", "asset_manifest_creation",
        "producer_start", "producer_mid", "display_consumer_start", "display_consumer_mid",
        "finalization", "cleanup",
    ))
    virtual.add_argument("--json", action="store_true", dest="as_json")

    return parser


def _doctor(config_path: Path | None, as_json: bool) -> int:
    try:
        result = inspect_machine(load_config(config_path))
    except (ConfigError, OSError, ValueError) as exc:
        print(f"doctor invalid: {exc}", file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        for key, value in result.items():
            print(f"{key}: {json.dumps(value, sort_keys=True)}")
    return 0


# The session runs on a worker thread, which cannot receive signals itself.
@session_signals()
def _run_operator_session(
    *,
    session_id: str,
    protocol: str,
    prepare,
    run,
    socket_path: Path | None,
    state_file_path: Path | None,
    telemetry_port: int | None,
) -> int:
    control: ExperimentControl | None = None
    endpoint: UnixControlServer | None = None
    telemetry = None
    sequence = 0

    def publish_status() -> None:
        nonlocal sequence
        if telemetry is None:
            return
        status = control.status()
        protocol_state = status["protocol_state"]
        stimulus_state = protocol_state.get("stimulus_state")
        if status["state"] in {"COMPLETE", "ERROR", "ABORTED"}:
            stimulus_state = {
                "phase": status["state"], "stimulus_kind": "gray", "image_id": None,
                "image_index": None, "image_filename": None, "sequence_index": None,
            }
        telemetry.publish(TelemetryMessage(
            "lifecycle", session_id, protocol, status["state"],
            sequence_number=sequence,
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
        ))
        sequence += 1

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
                telemetry = UdpTelemetryPublisher("127.0.0.1", telemetry_port)
            except OSError as exc:
                print(f"warning: optional telemetry unavailable: {exc}", file=sys.stderr)
        endpoint.start()
        prepared = prepare()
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
        if telemetry is not None:
            publish_status()
        while not control.wait(0.5):
            publish_status()
        control.join()
        publish_status()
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
        if endpoint is not None:
            endpoint.close()
        if telemetry is not None:
            telemetry.close()


def _telemetry_demo(messages: int) -> dict[str, object]:
    if messages < 1:
        raise ValueError("messages must be positive")
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    receiver.settimeout(1.0)
    publisher = UdpTelemetryPublisher("127.0.0.1", receiver.getsockname()[1])
    try:
        for sequence in range(messages):
            if not publisher.publish(
                TelemetryMessage(
                    "lifecycle",
                    "telemetry-demo",
                    "demo",
                    "TASK",
                    sequence_number=sequence,
                )
            ):
                raise RuntimeError("local telemetry handoff dropped a demo packet")
        publisher.close()
        received = 0
        while received < messages:
            receiver.recv(8192)
            received += 1
        return {
            "messages": messages,
            "received": received,
            "queued": publisher.queued_count,
            "sent": publisher.sent_count,
            "dropped": publisher.dropped_count,
            "errors": publisher.error_count,
        }
    finally:
        publisher.close()
        receiver.close()


def _representative_rgb888(width_px: int, height_px: int, phase: int) -> bytes:
    frame = bytearray(width_px * height_px * 3)
    for y in range(height_px):
        for x in range(width_px):
            offset = (y * width_px + x) * 3
            frame[offset] = (x * 255) // max(width_px - 1, 1)
            frame[offset + 1] = (y * 255) // max(height_px - 1, 1)
            frame[offset + 2] = (x + y + phase) % 256
    return bytes(frame)


def _run_operator_service(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        stopped = False

        def stop_signal(_signum: int, _frame: object) -> None:
            nonlocal stopped
            stopped = True

        previous = signal.signal(signal.SIGTERM, stop_signal)
        try:
            service = OperatorControlService(
                config,
                session_id=args.session_id,
                enable_keyboard=not args.no_keyboard,
            )
            service.run_forever(stop=lambda: stopped)
        finally:
            signal.signal(signal.SIGTERM, previous)
    except KeyboardInterrupt:
        return 130
    except (ConfigError, OSError, OperatorControlError, RuntimeError, ValueError) as exc:
        print(f"operator service failed: {exc}", file=sys.stderr)
        return 2
    return 0


def _run_water_prime(args: argparse.Namespace) -> int:
    backend = None
    try:
        validate_service_seconds(args.seconds)
        def stop_signal(_signum: int, _frame: object) -> None:
            raise KeyboardInterrupt

        config = load_config(args.config)
        previous = signal.signal(signal.SIGTERM, stop_signal)
        backend = LgpioBackend(
            config.hardware,
            roles=("reward_left",),
            ownership_path=config.paths.reward_hardware_lock_path,
        )
        backend.start()
        logger = JsonlEventLog(config.paths.operator_event_log)
        controller = WaterServiceController(
            backend,
            config.hardware,
            event_sink=logger,
        )
        events = controller.prime(args.seconds, source="terminal")
        payload = {
            "ok": True,
            "delivery_mode": "continuous_open_service",
            "requested_seconds": args.seconds,
            "events": [event.as_dict() for event in events],
        }
        signal.signal(signal.SIGTERM, previous)
    except KeyboardInterrupt:
        print("water prime interrupted; GPIO19 was closed", file=sys.stderr)
        return 130
    except (ConfigError, OSError, OperatorControlError, RuntimeError, ValueError) as exc:
        print(f"water prime failed: {exc}", file=sys.stderr)
        return 2
    finally:
        if "previous" in locals():
            signal.signal(signal.SIGTERM, previous)
        if backend is not None:
            backend.stop()
    print(json.dumps(payload, sort_keys=True) if args.as_json else "water prime complete")
    return 0


def _run_water_service(args: argparse.Namespace) -> int:
    backend = None
    monitor = None
    hold = None
    stopped = False
    try:
        config = load_config(args.config)
        controls = config.operator_controls
        validate_service_button_gpio(controls.bait_button_gpio)
        if controls.bait_button_idle_level is None or controls.bait_button_active_level is None:
            raise ConfigError("water service requires explicit GPIO23 idle and active levels")
        backend = LgpioBackend(
            config.hardware,
            roles=("reward_left",),
            ownership_path=config.paths.reward_hardware_lock_path,
        )
        backend.start()
        logger = JsonlEventLog(config.paths.operator_event_log)
        controller = WaterServiceController(backend, config.hardware, event_sink=logger)
        hold = WaterHoldStateMachine(
            controller,
            idle_level=controls.bait_button_idle_level,
            active_level=controls.bait_button_active_level,
            release_stable_ms=controls.bait_button_release_stable_ms,
        )
        monitor = LgpioOperatorBaitMonitor(
            config,
            on_raw_edge=lambda edge: hold.handle_level(edge.level, edge.timestamp_ns),
        )
        monitor.start()

        def stop_signal(_signum: int, _frame: object) -> None:
            nonlocal stopped
            stopped = True

        previous = signal.signal(signal.SIGTERM, stop_signal)
        try:
            while not stopped:
                hold.check_timeout()
                hold.check_release()
                time.sleep(0.02)
        finally:
            signal.signal(signal.SIGTERM, previous)
    except KeyboardInterrupt:
        return 130
    except (ConfigError, OSError, OperatorControlError, RuntimeError, ValueError) as exc:
        print(f"water service failed: {exc}", file=sys.stderr)
        return 2
    finally:
        try:
            if hold is not None:
                hold.close()
        finally:
            try:
                if monitor is not None:
                    monitor.stop()
            finally:
                if backend is not None:
                    backend.stop()
    return 0


def _visual_mapping_command(args: argparse.Namespace) -> int:
    protocol_name = args.command
    try:
        config = load_config(args.config)
        settings = None
        if args.visual_mapping_action == "run":
            selected_seed = args.seed
        else:
            selected_seed = None
        from .protocols.visual_mapping.config import load_protocol_settings

        settings = load_protocol_settings(
            protocol_name,
            args.protocol_config,
            refresh_hz=config.display.refresh_hz,
            seed=selected_seed,
        )
        if args.visual_mapping_action == "preview":
            if protocol_name == "drifting-gratings":
                from .protocols.drifting_gratings.cache import write_preview
            else:
                from .protocols.retinotopy.cache import write_preview
            output = args.output or Path.cwd() / f"{protocol_name.replace('-', '_')}_preview.png"
            result = write_preview(config, settings, output)
            print(result)
            return 0

        cache_root = args.cache_root or config.paths.cache_root / "visual-mapping"
        if args.visual_mapping_action == "build-cache":
            if protocol_name == "drifting-gratings":
                from .protocols.drifting_gratings.cache import build_cache
            else:
                from .protocols.retinotopy.cache import build_cache
            cache = build_cache(config, settings, cache_root)
            try:
                print(json.dumps({"cache_key": cache.cache_key, "cache_path": str(cache.path)}, sort_keys=True))
            finally:
                cache.close()
            return 0

        if args.simulate and args.cameras:
            raise ConfigError("simulated visual-mapping runs do not acquire cameras; omit --cameras")
        if args.output_root is not None:
            config = replace(config, paths=replace(config.paths, output_root=args.output_root))
        from .protocols.visual_mapping.runner import run_visual_mapping

        session_id = args.session_id or datetime.now(UTC).strftime(
            protocol_name + "-%Y%m%dT%H%M%S%fZ"
        )
        result = run_visual_mapping(
            config,
            protocol_name=protocol_name,
            settings=settings,
            session_id=session_id,
            seed=settings.sequence_seed,
            cache_root=cache_root,
            use_cameras=args.cameras,
            simulate=args.simulate,
            native_binary=args.native_binary,
        )
    except (ConfigError, OSError, TypeError, ValueError, RuntimeError, ImportError) as exc:
        print(f"{protocol_name} failed: {exc}", file=sys.stderr)
        return 2
    payload = {
        "status": result.status,
        "session_root": str(result.session_root),
        "error": result.error,
        "event_diagnostics": result.event_diagnostics,
        "camera_manifest": result.camera_manifest,
        "requested_frames": (
            result.display_payload.get("requested_frame_count") if result.display_payload else None
        ),
        "completed_frames": (
            result.display_payload.get("completed_frame_count") if result.display_payload else None
        ),
    }
    print(json.dumps(payload, indent=2, sort_keys=True) if args.as_json else f"{result.status}: {result.session_root}")
    return 0 if result.ok else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command in {"drifting-gratings", "retinotopy"}:
        return _visual_mapping_command(args)
    if args.command in BEHAVIOR_COMMANDS:
        return behavior_command(args)
    if args.command == "audio-pilot":
        try:
            config = load_config(args.config)
            if config.protocol.name != "audio-pilot":
                raise ConfigError("audio-pilot config must set protocol.name = 'audio-pilot'")
            settings = AudioPilotSettings.from_config(config)
            if args.seed is not None:
                settings = replace(settings, seed=args.seed)
            if args.smoke:
                settings = replace(settings, repeats_per_stimulus=2)
            if args.output_root is not None:
                config = replace(config, paths=replace(config.paths, output_root=args.output_root))
            config = replace(config, session=replace(config.session, simulation=args.simulate))
            session_id = args.session_id or datetime.now(UTC).strftime("audio-pilot-%Y%m%dT%H%M%S%fZ")
            audio = FakeAudio() if args.simulate else SoundDeviceAudio(settings.device_name_match)
            result = run_audio_pilot(config, settings, audio, session_id=session_id,
                                     simulated=args.simulate,
                                     sleep=(lambda _seconds: None) if args.simulate else time.sleep)
        except (AudioError, ConfigError, OSError, TypeError, ValueError, RuntimeError,
                KeyboardInterrupt) as exc:
            print(f"audio pilot failed: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2, sort_keys=True) if args.as_json else result)
        return 0
    if args.command == "list-protocols":
        for protocol in available_protocols():
            print(f"{protocol.name}\t{protocol.status}")
        return 0
    if args.command == "preflight":
        try:
            config = load_config(args.config)
            if args.protocol:
                protocol = get_protocol(args.protocol)
                config = replace(config, protocol=replace(config.protocol, name=args.protocol, version=protocol.version))
            report = build_dry_run_report(config, protocol_name=args.protocol, seed=args.seed)
        except (ConfigError, OSError, ValueError) as exc:
            print(f"preflight invalid: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(report, indent=2, sort_keys=True) if args.as_json else _format_preflight(report))
        return 0
    if args.command == "inspect-session" or (
        args.command == "session" and args.session_command == "validate"
    ):
        report = inspect_session(args.path, deep_camera_qc=getattr(args, "deep_camera_qc", False))
        print(json.dumps(report, indent=2, sort_keys=True) if args.as_json else _format_inspection(report))
        return 1 if report["corrupt_artifacts"] else 0
    if args.command == "doctor":
        return _doctor(args.config, args.as_json)
    if args.command == "telemetry" and args.telemetry_command == "demo":
        try:
            payload = _telemetry_demo(args.messages)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"telemetry demo failed: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(payload, sort_keys=True) if args.as_json else payload)
        return 0
    if args.command == "telemetry" and args.telemetry_command == "benchmark":
        try:
            payload = run_benchmark(args.messages)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"telemetry benchmark failed: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(payload, sort_keys=True))
        return 0
    if args.command == "natural-images" and args.natural_image_command == "run":
        try:
            config = load_config(args.config)
            if args.display_ownership is not None:
                config = replace(
                    config,
                    display=replace(config.display, ownership=args.display_ownership),
                )
            if args.simulate and args.stimulus_connector is not None:
                raise ConfigError("--stimulus-connector cannot be used with --simulate")
            if args.image_count is not None:
                parameters = dict(config.protocol.parameters)
                parameters["image_count"] = args.image_count
                config = replace(config, protocol=replace(config.protocol, parameters=parameters))
            if args.simulate:
                if args.output_root is None:
                    raise ConfigError("--simulate requires --output-root (use a temporary directory)")
                if args.licks or args.cameras or args.camera_preview or args.audio_coexistence:
                    raise ConfigError(
                        "--simulate cannot be combined with physical licks, cameras, preview, or audio"
                    )
            audio = None
            audio_settings = None
            if args.audio_coexistence:
                audio_config = load_config(args.audio_config)
                if audio_config.protocol.name != "audio-pilot":
                    raise ConfigError("--audio-config must use protocol.name = 'audio-pilot'")
                pilot_settings = AudioPilotSettings.from_config(audio_config)
                audio_settings = AudioCoexistenceSettings.from_config(
                    config,
                    device_name_match=pilot_settings.device_name_match,
                    gains_db=pilot_settings.gains_db,
                )
                audio = SoundDeviceAudio(audio_settings.device_name_match)
            if args.output_root is not None:
                config = replace(
                    config,
                    paths=replace(config.paths, output_root=args.output_root.expanduser()),
                )
            session_id = args.session_id or (
                f"{args.mouse_id}_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
            )
            if args.operator_control:
                operator_session_metadata = _load_operator_session_metadata(
                    args.operator_session_metadata, session_id=session_id, mouse_id=args.mouse_id,
                    image_count=args.image_count if args.image_count is not None else
                    config.protocol.parameters.get("image_count"),
                )
                prepared_run = {}

                def prepare_natural_images() -> dict[str, object]:
                    prepared_run["plan"] = prepare_natural_image_demo(
                        config,
                        seed=args.seed,
                        image_count=args.image_count,
                        use_licks=args.licks,
                        use_cameras=args.cameras,
                        camera_preview=args.camera_preview,
                        session_id=session_id,
                        simulate=args.simulate,
                        stimulus_connector=args.stimulus_connector,
                        selection_source="cli" if args.stimulus_connector is not None else None,
                    )
                    resolved_config = prepared_run["plan"].config
                    initial_lick_state = LickTelemetryState(
                        requested=args.licks,
                        active_level=config.hardware.lick_active_level,
                    ).snapshot()
                    return {
                        "duration_s": prepared_run["plan"].plan.total_frames
                        / resolved_config.display.refresh_hz,
                        "resolved_display": prepared_run["plan"].display_provenance,
                        "output_location": str(
                            resolved_config.paths.output_root / session_id
                        ),
                        "protocol_state": {
                            "stimulus_state": {
                                "phase": "READY", "stimulus_kind": "gray", "image_id": None,
                                "image_index": None, "image_filename": None,
                                "sequence_index": None,
                            },
                            "lick_state": initial_lick_state,
                        },
                    }

                def run_natural_images(control: ExperimentControl):
                    return run_natural_image_demo(
                        config,
                        mouse_id=args.mouse_id,
                        session_id=session_id,
                        seed=args.seed,
                        image_count=args.image_count,
                        use_licks=args.licks,
                        use_cameras=args.cameras,
                        camera_preview=args.camera_preview,
                        native_binary=args.native_binary,
                        audio=audio,
                        audio_settings=audio_settings,
                        prepared=prepared_run["plan"],
                        control=control,
                        simulate=args.simulate,
                        operator_session_metadata=operator_session_metadata,
                    )

                return _run_operator_session(
                    session_id=session_id,
                    protocol="natural-images",
                    prepare=prepare_natural_images,
                    run=run_natural_images,
                    socket_path=args.control_socket,
                    state_file_path=args.control_state_file,
                    telemetry_port=args.telemetry_port,
                )
            if (
                args.control_socket is not None
                or args.control_state_file is not None
                or args.operator_session_metadata is not None
                or args.telemetry_port is not None
            ):
                raise ConfigError(
                    "--control-socket, --control-state-file, --operator-session-metadata, and --telemetry-port "
                    "require --operator-control"
                )
            interactive_inventory = None
            stimulus_connector = args.stimulus_connector
            selection_source = "cli" if stimulus_connector is not None else None
            if _interactive_display_enabled(args, config):
                interactive_inventory = discover_modetest()
                if len(connected_hdmi_connectors(interactive_inventory)) > 1:
                    stimulus_connector = _prompt_stimulus_connector(
                        interactive_inventory, config.display
                    )
                    selection_source = "interactive"
            prepared = prepare_natural_image_demo(
                config,
                seed=args.seed,
                image_count=args.image_count,
                use_licks=args.licks,
                use_cameras=args.cameras,
                camera_preview=args.camera_preview,
                session_id=session_id,
                simulate=args.simulate,
                stimulus_connector=stimulus_connector,
                selection_source=selection_source,
                discover_displays=(
                    (lambda: interactive_inventory)
                    if interactive_inventory is not None
                    else None
                ),
            )
            config = prepared.config
            if not args.as_json:
                image_event = next(event for event in prepared.plan.events if event.kind == "image")
                timing = prepared.plan.metadata.get("duration_provenance", {}).get("image", {})
                requested_ms = timing.get(
                    "requested_ms", float(config.protocol.parameters.get("image_duration_s", 0.5)) * 1000
                )
                nominal_ms = image_event.frame_count * 1000 / config.display.refresh_hz
                mode = prepared.display_provenance.get(
                    "selected_drm_mode",
                    f"{config.display.width_px}x{config.display.height_px}@{config.display.refresh_hz:g}",
                )
                display_line = (
                    "Stimulus: simulated fake display"
                    if args.simulate
                    else f"Stimulus: {prepared.display_provenance.get('connector', config.display.stimulus_connector)} {mode} / {config.display.ownership} KMS"
                )
                print(
                    "\n".join((
                        f"Session: {session_id}",
                        "Protocol: natural-images",
                        display_line,
                        f"Requested image duration: {requested_ms:g} ms",
                        f"Resolved image duration: {image_event.frame_count} frames / {nominal_ms:g} ms nominal",
                        f"Output: {config.paths.output_root / session_id}",
                        f"Corpus: {config.paths.asset_root}",
                        "Cameras: DISABLED" if not args.cameras else "Cameras: ENABLED",
                        "Licks/GPIO: DISABLED" if not args.licks else "Licks/GPIO: ENABLED",
                        "USB audio: DISABLED" if audio_settings is None else "USB audio: ENABLED",
                        "Preview: DISABLED" if not args.camera_preview else "Preview: ENABLED",
                        "Reward: DISABLED",
                        "Suction: DISABLED",
                        "Operator baiting: DISABLED",
                        "Ctrl-C to stop safely.",
                    )),
                    flush=True,
                )
            result = run_natural_image_demo(
                config,
                mouse_id=args.mouse_id,
                session_id=session_id,
                seed=args.seed,
                image_count=args.image_count,
                use_licks=args.licks,
                use_cameras=args.cameras,
                camera_preview=args.camera_preview,
                native_binary=args.native_binary,
                audio=audio,
                audio_settings=audio_settings,
                prepared=prepared,
                simulate=args.simulate,
            )
        except InteractiveDisplaySelectionCancelled:
            print("Display selection cancelled; no session was created.")
            return 0
        except (AudioError, ConfigError, OSError, TypeError, ValueError, RuntimeError) as exc:
            print(f"natural-image demo failed: {exc}", file=sys.stderr)
            return 2
        payload = {
            "session_root": str(result.session_root),
            "status": result.status,
            "error": result.error,
            "raw_lick_count": result.raw_lick_count,
            "classified_lick_count": result.classified_lick_count,
            "camera_manifest": result.camera_manifest,
            "event_diagnostics": result.event_diagnostics,
            "camera_preview": result.camera_preview,
            "audio_summary": result.audio_summary,
            "display": prepared.display_provenance,
            "timing_provenance": json.loads(
                (result.session_root / "timing_provenance.json").read_text()
            ) if (result.session_root / "timing_provenance.json").is_file() else None,
        }
        if args.camera_preview and not result.camera_preview.get("enabled"):
            print(f"WARNING: camera preview unavailable: {result.camera_preview.get('reason')}", file=sys.stderr)
        print(
            json.dumps(payload, indent=2, sort_keys=True)
            if args.as_json
            else f"{result.status}: {result.session_root}"
        )
        if not result.ok:
            print(
                f"natural-image session failed: {result.error or result.status} "
                f"(session: {result.session_root})",
                file=sys.stderr,
            )
        return 0 if result.ok else 1
    if args.command == "operator" and args.operator_command == "bait":
        try:
            config = load_config(args.config)
            payload = send_manual_bait(config.paths.operator_control_socket)
        except (ConfigError, OSError, OperatorControlError, ValueError) as exc:
            print(f"operator bait failed: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(payload, sort_keys=True) if args.as_json else payload.get("status", "accepted"))
        return 0 if payload.get("ok") else 2
    if args.command == "operator" and args.operator_command == "service":
        return _run_operator_service(args)
    if args.command == "water" and args.water_command == "prime":
        return _run_water_prime(args)
    if args.command == "water" and args.water_command == "service":
        return _run_water_service(args)
    if args.command == "virtual-run":
        try:
            config = load_config(None)
            protocol = get_protocol(args.protocol)
            cameras = config.cameras
            if not cameras.devices:
                cameras = replace(
                    cameras,
                    devices=(
                        CameraDeviceConfig("face", "face", required=True, device="virtual-face"),
                        CameraDeviceConfig("behavior", "behavior", device="virtual-behavior"),
                    ),
                )
            config = replace(
                config,
                paths=replace(config.paths, output_root=args.output_root),
                protocol=replace(config.protocol, name=args.protocol, version=protocol.version),
                cameras=cameras,
            )
            failures = {item.strip() for item in args.fail_camera.split(",") if item.strip()}
            result = run_virtual_session(
                config,
                protocol_name=args.protocol,
                session_id=args.session_id,
                seed=args.seed,
                camera_mode=args.camera_mode,
                camera_failures=failures,
                interrupt=args.interrupt,
                fault=args.fault,
            )
            payload = {
                "final_state": result.final_state.value,
                "ok": result.ok,
                "error": result.error,
                "session_root": str(result.session.context.session_root),
                "degraded": result.degraded,
                "camera_manifest": result.services.cameras.manifest(),
                "display_metrics": result.services.display.sequence.metrics(),
                "telemetry": {
                    "published": result.services.telemetry.publish_count,
                    "retained": len(result.services.telemetry.messages),
                    "dropped": result.services.telemetry.dropped_count,
                },
            }
        except (ConfigError, OSError, ValueError, RuntimeError) as exc:
            print(f"virtual-run invalid: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(payload, indent=2, sort_keys=True) if args.as_json else f"{payload['final_state']}: {payload['session_root']}")
        return 0 if result.ok else 1
    if args.command == "hardware" and args.hardware_command == "display-probe":
        try:
            config = load_config(args.config).display
            print(display_probe(config, as_json=args.as_json))
        except (ConfigError, DisplayProbeError, OSError, ValueError) as exc:
            print(f"display probe failed: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.command == "hardware" and args.hardware_command == "display-list":
        try:
            config = load_config(args.config) if args.config is not None else None
            inventory = display_inventory(config)
        except (DisplayProbeError, OSError, ValueError) as exc:
            print(f"display discovery failed: {exc}", file=sys.stderr)
            return 2
        print(
            json.dumps(inventory, indent=2, sort_keys=True)
            if args.as_json
            else format_display_inventory(inventory)
        )
        return 0
    if args.command == "hardware" and args.hardware_command == "kms-render-smoke":
        display = KmsDisplayBackend(
            native_binary=args.binary,
            use_lease=True if args.lease else None,
        )
        try:
            loaded = load_config(args.config)
            config = loaded.display
            display.photodiode = PhotodiodePatch(
                loaded.photodiode.corner,
                loaded.photodiode.size_px,
                loaded.photodiode.on_value,
                loaded.photodiode.off_value,
            )
            display.open(config)
            display.present_rgb_pair(
                _representative_rgb888(config.width_px, config.height_px, 0),
                _representative_rgb888(config.width_px, config.height_px, 37),
                frames=args.frames,
                sequence_id="production-renderer-smoke",
            )
            payload = display.last_probe_payload
            if payload is None:
                raise NativeKmsError("production renderer returned no native result")
            print(json.dumps(payload, indent=2, sort_keys=True) if args.as_json else payload)
        except (ConfigError, NativeKmsError, OSError, ValueError) as exc:
            print(f"KMS renderer command failed: {exc}", file=sys.stderr)
            return 2
        finally:
            display.close()
        return 0
    if args.command == "hardware" and args.hardware_command in {"kms-probe", "kms-smoke"}:
        try:
            config = load_config(args.config).display
            payload = run_native_probe(
                config,
                frames=1 if args.hardware_command == "kms-probe" else args.frames,
                binary=args.binary,
                device=args.device,
                probe_only=args.hardware_command == "kms-probe",
                lease=args.lease or config.ownership == "lease",
            )
            print(json.dumps(payload, indent=2, sort_keys=True) if args.as_json else payload)
        except (ConfigError, NativeKmsError, OSError, ValueError) as exc:
            print(f"KMS command failed: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.command == "config" and args.config_command == "import-legacy":
        from .tools.migrate_config import main as import_legacy_main

        output = [] if args.output is None else ["--output", str(args.output)]
        return import_legacy_main([str(args.legacy_json), *output])
    if args.command == "config" and args.config_command == "validate":
        try:
            config = load_config(args.path)
            if args.experimental and (
                not config.session.experimental or config.session.simulation
            ):
                raise ConfigError(
                    "--experimental requires session.experimental=true and session.simulation=false"
                )
            config.validate(require_paths=args.experimental, repo_root=Path.cwd())
        except (ConfigError, OSError, ValueError) as exc:
            print(f"config invalid: {exc}", file=sys.stderr)
            return 2
        print(f"valid: {args.path or 'package defaults'}")
        return 0
    if args.command == "run":
        if args.dry_run:
            try:
                config = load_config(args.config)
                if args.config is None:
                    protocol = get_protocol(args.protocol)
                    config = replace(config, protocol=replace(config.protocol, name=args.protocol, version=protocol.version))
                report = build_dry_run_report(config, protocol_name=args.protocol, seed=args.seed)
            except (ConfigError, OSError, ValueError) as exc:
                print(f"dry-run invalid: {exc}", file=sys.stderr)
                return 2
            print(json.dumps(report, indent=2, sort_keys=True) if args.as_json else _format_preflight(report))
            return 0
        if args.simulate:
            try:
                config = load_config(args.config)
                if args.config is None:
                    protocol = get_protocol(args.protocol)
                    config = replace(
                        config,
                        protocol=replace(
                            config.protocol,
                            name=args.protocol,
                            version=protocol.version,
                        ),
                    )
                if args.cameras or args.camera:
                    if args.cameras in (None, "all"):
                        selected_ids = {device.id for device in config.cameras.devices}
                    else:
                        selected_ids = {item.strip() for item in args.cameras.split(",") if item.strip()}
                    unknown_ids = selected_ids - {device.id for device in config.cameras.devices}
                    if unknown_ids:
                        raise ConfigError(f"unknown camera ID(s): {', '.join(sorted(unknown_ids))}")
                    config = replace(
                        config,
                        cameras=replace(
                            config.cameras,
                            devices=tuple(
                                device for device in config.cameras.devices if device.id in selected_ids
                            ),
                        ),
                    )
                else:
                    config = replace(config, cameras=replace(config.cameras, devices=()))
                if args.output_root is not None:
                    config = replace(config, paths=replace(config.paths, output_root=args.output_root))
                result = run_simulated_session(
                    config,
                    protocol_name=args.protocol,
                    session_id=args.session_id,
                    seed=args.seed,
                )
            except (ConfigError, OSError, ValueError) as exc:
                print(f"simulation invalid: {exc}", file=sys.stderr)
                return 2
            print(f"{result.final_state.value}: {result.session.context.session_root}")
            if result.degraded:
                print(f"degraded: {', '.join(result.degraded)}")
            return 0 if result.ok else 1
        print(
            f"nothing was started. To run an experiment, use `rpi-vstim {args.protocol} run` "
            "(see its --help); `run` only offers --dry-run and --simulate",
            file=sys.stderr,
        )
        return 2
    build_parser().print_help()
    return 0


def _format_preflight(report: dict[str, object]) -> str:
    plan = report["plan"]
    cameras = report["camera_requirements"]
    camera_text = ", ".join(
        f"{camera['role']}={camera['stable_identity'] or '<unresolved>'}"
        for camera in cameras
    ) or "none"
    budget = report["resource_budget"]
    storage = report["storage"]
    return (
        f"protocol={report['protocol']} frames={plan['total_frames']} "
        f"duration_s={plan['estimated_duration_s']:.3f} assets={report['asset_status']} "
        f"asset_digest={report['asset_manifest_digest'] or '<deferred>'} "
        f"ram_bytes={budget['estimated_ram_bytes']} storage_bytes={storage['estimated_required_bytes']} "
        f"cameras={camera_text} hardware_access=False"
    )


def _format_inspection(report: dict[str, object]) -> str:
    return (
        f"status={report['status']} incomplete={report['incomplete']} "
        f"missing={len(report['missing_required_files'])} "
        f"corrupt={len(report['corrupt_artifacts'])}"
        + "".join(f"\nclock warning: {warning}" for warning in report["clock_warnings"])
    )
