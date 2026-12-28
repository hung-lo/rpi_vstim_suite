"""Shared run loop for sessions that deliver water while something is on the screen.

Three parts run at the same time:

* the display streams frames from a background thread and reports every flip;
* the valve and lick process (`hardware.behavior_worker`) carries out timed actions;
* the main thread runs the protocol, watches the other two, and handles Ctrl-C.

Any failure ends the session: the valves close first, then the display and cameras stop,
and everything recorded up to that point is saved.
"""

from __future__ import annotations

import csv
import json
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from threading import Event, Thread
from typing import Any

from rpi_vstim.camera.identity import enumerate_rpicam_cameras
from rpi_vstim.camera.session import SessionCameras, resolve_session_cameras
from rpi_vstim.control import ExperimentControl, RemoteKeys
from rpi_vstim.core.clock_check import ClockCheck
from rpi_vstim.core.config import Config, ConfigError
from rpi_vstim.core.interrupts import defer_session_signals, session_signals
from rpi_vstim.core.messages import operator_messages
from rpi_vstim.core.preflight import PreflightReport
from rpi_vstim.core.session import atomic_write_json, new_session
from rpi_vstim.core.storage import prepare_session_output_root
from rpi_vstim.core.terminal_keys import TerminalKeys
from rpi_vstim.core.unified_events import SessionClock, UnifiedEventStream
from rpi_vstim.display.fake import FakeDisplayBackend
from rpi_vstim.display.kms import KmsDisplayBackend
from rpi_vstim.display.photodiode import PhotodiodePatch
from rpi_vstim.display.renderer import ProductionFrameRenderer
from rpi_vstim.display.transport import DisplaySequenceFrame, DisplaySequenceMetadata, LiveFlip
from rpi_vstim.hardware.behavior_worker import BehaviorHardware, WorkerSetup, worker_setup
from rpi_vstim.hardware.ownership import RewardHardwareOwnership
from rpi_vstim.telemetry.payloads import TelemetryMessage
from rpi_vstim.telemetry.publisher import TelemetryPublisher, UdpTelemetryPublisher

BACKGROUND_GRAY = 127
_DISPLAY_START_TIMEOUT_S = 30.0
_FLIP_STALL_S = 2.0
# A long session's flip trace takes a while to print, read, and check.
_DISPLAY_STOP_TIMEOUT_S = 120.0
_POLL_S = 0.01


class BehaviorSessionError(RuntimeError):
    """The session could not continue safely."""


@dataclass(frozen=True)
class Segment:
    """One picture held on the screen for a number of frames, and until `done` is true.

    With both, whichever comes first ends it.
    """

    event_id: str
    payload: bytes
    frame_count: int | None = None
    done: Callable[[], bool] = lambda: False
    asset_key: str = "gray"
    photodiode: str = "off"
    trial_id: str = ""

    def continues(self, frames_sent: int) -> bool:
        if self.frame_count is not None and frames_sent >= self.frame_count:
            return False
        return not self.done()


class Screen:
    """Stream segments to the display from a background thread.

    `on_segment` is called from the display's flip reports, with the time at which the
    first frame of a segment reached the screen. If that flip is not reported, the stream
    ends as failed instead of guessing a time.
    """

    def __init__(
        self,
        display: Any,
        segments: Iterable[Segment],
        on_segment: Callable[[Segment, int], None],
    ) -> None:
        self.frames_shown = 0
        self.last_flip_seen_ns: int | None = None
        self.payload: dict[str, Any] | None = None
        self.error: str | None = None
        self._display = display
        self._segments = segments
        self._on_segment = on_segment
        self._starts: deque[tuple[int, Segment]] = deque()
        self._stop = Event()
        self._frames_sent: int | None = None
        self._thread = Thread(target=self._run, name="rpi-vstim-screen", daemon=True)

    @property
    def ended(self) -> bool:
        return self._thread.ident is not None and not self._thread.is_alive()

    @property
    def all_shown(self) -> bool:
        """The last frame is on the screen; the flip trace may still be on its way."""
        return self._frames_sent is not None and self.frames_shown >= self._frames_sent

    def start(self) -> None:
        self._thread.start()

    def finish(self) -> None:
        """End the stream after the frames that are already queued."""
        self._stop.set()

    def join(self, timeout_s: float) -> bool:
        if self._thread.ident is not None:
            self._thread.join(timeout=timeout_s)
        return not self._thread.is_alive()

    def _run(self) -> None:
        try:
            self.payload = self._display.present_sequence(self._frames(), on_flip=self._on_flip)
        except Exception as exc:  # noqa: BLE001 — the main thread stops the session
            self.payload = getattr(exc, "display_payload", None)
            self.error = str(exc)

    def _frames(self) -> Iterator[DisplaySequenceFrame]:
        index = 0
        for segment in self._segments:
            shown = 0
            while segment.continues(shown):
                # The display program needs two frames before it can start or stop.
                if self._stop.is_set() and index >= 2:
                    self._frames_sent = index
                    return
                if shown == 0:
                    self._starts.append((index, segment))
                yield DisplaySequenceFrame(
                    DisplaySequenceMetadata(
                        logical_frame_index=index,
                        event_id=segment.event_id,
                        sequence_id=segment.event_id,
                        asset_key=segment.asset_key,
                        photodiode_state=segment.photodiode,
                        payload_size=len(segment.payload),
                        producer_sequence=index,
                    ),
                    segment.payload,
                )
                index += 1
                shown += 1
        self._frames_sent = index

    def _on_flip(self, flip: LiveFlip) -> None:
        while self._starts and self._starts[0][0] <= flip.frame_index:
            index, segment = self._starts.popleft()
            if index != flip.frame_index:
                raise BehaviorSessionError(
                    f"the display did not report when {segment.event_id} appeared"
                )
            self._on_segment(segment, flip.monotonic_ns)
        self.last_flip_seen_ns = time.monotonic_ns()
        self.frames_shown = flip.frame_index + 1


@dataclass(frozen=True)
class RunOptions:
    session_id: str
    seed: int
    simulate: bool = False
    """Neither the screen nor the valves are real."""
    simulate_gpio: bool = False
    """The screen is real, the valves and lick inputs are not."""
    experimental: bool = False
    """The operator allows real water."""
    use_cameras: bool = False
    use_ttl: bool = False
    native_binary: Path | str | None = None
    display_factory: Callable[[], Any] | None = None
    camera_options: dict[str, Any] = field(default_factory=dict)
    control: ExperimentControl | None = None
    """The monitor starts and stops the session, and stands in for the keyboard."""
    telemetry: TelemetryPublisher | None = None
    """Where to report instead of what the rig profile says."""
    operator_metadata: dict[str, Any] | None = None

    @property
    def dry(self) -> bool:
        return self.simulate or self.simulate_gpio


@dataclass(frozen=True)
class BehaviorResult:
    session_root: Path
    status: str
    error: str | None
    report: dict[str, Any]

    @property
    def ok(self) -> bool:
        return self.status == "COMPLETE"


@dataclass(frozen=True)
class PreparedSession:
    """A session whose settings are accepted, before anything is opened or created."""

    session: BehaviorSession
    run: Callable[[], BehaviorResult]
    load: Callable[[], None] = lambda: None
    """Slow work that `run` would otherwise do after the start."""

    def preflight(self) -> None:
        """Do ahead of the start whatever can fail or takes time, and leave nothing open."""
        self.session.preflight()
        self.load()


def settings_from_config(kind: type, config: Config, protocol: str, **overrides: Any) -> Any:
    """Build protocol settings from the profile's [protocol] table and the command line."""
    values = dict(config.protocol.parameters) if config.protocol.name == protocol else {}
    values.pop("mode", None)
    values.update({name: value for name, value in overrides.items() if value is not None})
    values["refresh_hz"] = config.display.refresh_hz
    unknown = set(values) - {item.name for item in fields(kind)}
    if unknown:
        raise ConfigError(f"unknown {protocol} setting(s): {', '.join(sorted(unknown))}")
    try:
        return kind(**values)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"invalid {protocol} settings: {exc}") from exc


def water_problems(config: Config, options: RunOptions, planned_water_ul: float) -> list[str]:
    """Everything that must be settled before a session may open a real valve."""
    hardware = config.hardware
    problems = []
    if not options.dry:
        if not options.experimental:
            problems.append("--experimental was not given")
        if hardware.reward_target_ul is None:
            problems.append("no calibrated reward volume (reward_target_ul and its profile)")
        if hardware.reward_active_level is None:
            problems.append("reward_active_level is unset")
        if hardware.suction_active_level is None:
            problems.append("suction_active_level is unset")
        if hardware.suction_duration_ms is None:
            problems.append("suction_duration_ms is unset")
        if hardware.max_session_water_ul is None:
            problems.append("max_session_water_ul is unset")
    limit = hardware.max_session_water_ul
    if limit is not None and planned_water_ul > limit + 1e-6:
        problems.append(
            f"the plan needs {planned_water_ul:g} uL, above max_session_water_ul = {limit:g}"
        )
    return problems


# Names the older rigs used in their event logs, which analysis scripts look for.
_LEGACY_EVENT_TYPES = {
    "REWARD_COMMAND": "reward_command_received",
    "REWARD_VALVE_ON": "reward_valve_on",
    "REWARD_VALVE_OFF": "reward_valve_off",
    "REWARD_COMPLETE": "reward_complete",
    "SUCTION_ON": "suction_on",
    "SUCTION_OFF": "suction_off",
    "LICK": "lick_onset",
}


def legacy_event_type(event: str) -> str:
    return _LEGACY_EVENT_TYPES.get(event, event.lower())


def write_csv(path: Path, rows: Iterable[dict[str, Any]], columns: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore", restval="")
        writer.writeheader()
        writer.writerows(rows)


class BehaviorSession:
    """What one session owns, and the loop that always stops it safely."""

    def __init__(
        self,
        config: Config,
        options: RunOptions,
        *,
        protocol: str,
        version: str,
        parameters: dict[str, Any],
        planned_rewards: int,
        planned_baits: int = 0,
        lick_channel: str,
        say: Callable[[str], None] | None = None,
    ) -> None:
        if options.simulate and options.use_cameras:
            raise ConfigError("simulated sessions do not record cameras; omit --cameras")
        if options.simulate:
            config = replace(config, display=replace(config.display, backend="fake"))
        elif config.display.backend != "kms" and options.display_factory is None:
            raise ConfigError("this session needs the KMS display; use --simulate without a rig")
        if not options.dry and config.hardware.backend != "lgpio":
            raise ConfigError('real water needs hardware.backend = "lgpio"; or use --simulate-gpio')
        if options.dry:
            config = replace(config, hardware=replace(config.hardware, backend="simulated"))
        problems = water_problems(config, options, 0.0)
        if problems:
            raise ConfigError("real water is not allowed yet: " + "; ".join(problems))
        config = replace(
            config,
            session=replace(
                config.session, experimental=not options.dry, simulation=options.dry
            ),
            protocol=replace(
                config.protocol, name=protocol, version=version, parameters=parameters
            ),
        )
        config.validate()
        self.setup: WorkerSetup = worker_setup(
            config, session_id=options.session_id, simulate=options.dry, use_ttl=options.use_ttl
        )
        self.reward_volume_ul = float(self.setup.reward.target_volume_ul or 0.0)
        self.bait_volume_ul = float(self.setup.bait.target_volume_ul or 0.0)
        self.planned_task_water_ul = planned_rewards * self.reward_volume_ul
        problems = water_problems(
            config, options, self.planned_task_water_ul + planned_baits * self.bait_volume_ul
        )
        if problems:
            raise ConfigError("the water plan is not allowed: " + "; ".join(problems))
        self.config = replace(config, hardware=self.setup.hardware)
        self.options = options
        self.protocol = protocol
        self.version = version
        self.lick_channel = lick_channel
        self.say = operator_messages(say)
        self.phase = "SETUP"
        self.status = "FAILED"
        self.error: str | None = None
        self.events: list[dict[str, Any]] = []
        self.lick_times_ns: list[int] = []
        self.hardware_summary: dict[str, Any] = {}
        self.cleanup_errors: list[str] = []
        self.control = options.control
        self.keys = TerminalKeys() if self.control is None else RemoteKeys(self.control)
        self.stopped_early = False
        self.details: Callable[[], dict[str, Any]] = dict
        """The protocol's own part of the state shown on the monitor."""
        self._water: dict[str, float] = {}
        self._bait_drops = 0
        self._outcome: dict[str, Any] = {}
        self._withdrawn = False
        self.screen: Screen | None = None
        self.hardware = BehaviorHardware(self.setup, on_event=self._on_hardware_event)
        self._by_command: dict[tuple[str, str], dict[str, Any]] = {}
        patch = config.photodiode
        self.photodiode = PhotodiodePatch(
            patch.corner,
            patch.size_px,
            patch.on_value if patch.enabled else patch.off_value,
            patch.off_value,
        )
        self._renderer: ProductionFrameRenderer | None = None
        self._cameras: SessionCameras | None = None
        self._display: Any = None
        self._stream: UnifiedEventStream | None = None
        self._telemetry = options.telemetry or TelemetryPublisher()
        self._telemetry_sequence = 0
        if self.control is not None:
            self.control.bind_protocol_state(self._state)

    # Records

    @property
    def root(self) -> Path:
        return self.output.context.session_root

    def path(self, suffix: str) -> Path:
        """Session file named the way the older rigs named it."""
        return self.root / f"{self.options.session_id}_{suffix}"

    def record(self, event: str, monotonic_ns: int | None = None, **values: Any) -> None:
        """Log one event; safe to call from the flip and hardware threads."""
        monotonic_ns = time.monotonic_ns() if monotonic_ns is None else monotonic_ns
        values.setdefault("phase", self.phase)
        self.events.append({"event": event, "monotonic_ns": monotonic_ns, **values})
        assert self._stream is not None
        self._stream.emit(event, source_monotonic_ns=monotonic_ns, **values)

    def utc_ns(self, monotonic_ns: int | None) -> int | str:
        return "" if monotonic_ns is None else self.clock.fields(monotonic_ns)["utc_ns"]

    def _on_hardware_event(self, event: dict[str, Any]) -> None:
        values = dict(event)
        name = values.pop("event")
        monotonic_ns = values.pop("monotonic_ns")
        if name == "LICK" and values["channel"] == self.lick_channel:
            self.lick_times_ns.append(monotonic_ns)
        if command_id := values.get("command_id"):
            self._by_command[name, command_id] = event
        self._bait_drops += name == "BAIT_DELIVERED"
        if "session_water_ul" in values:
            self._water = {
                key: values[key] for key in ("task_water_ul", "bait_water_ul", "session_water_ul")
            }
        self.record(name, monotonic_ns, **values)

    def outcome(self, name: str, command_id: str) -> dict[str, Any] | None:
        """The event with which the hardware process answered a command, if any yet."""
        return self._by_command.get((name, command_id))

    def licks_between(self, start_ns: int, end_ns: int) -> list[int]:
        return [at for at in tuple(self.lick_times_ns) if start_ns <= at < end_ns]

    def publish(self, kind: str, *, trial_id: str | None = None, **state: Any) -> None:
        """Send best-effort telemetry; it never delays or stops the session."""
        self._telemetry_sequence += 1
        self._telemetry.publish(
            TelemetryMessage(
                kind,
                self.options.session_id,
                self.protocol,
                self.phase,
                sequence_number=self._telemetry_sequence,
                trial_id=trial_id,
                protocol_version=self.version,
                protocol_state=state,
            )
        )

    def _state(self) -> dict[str, Any]:
        """What the monitor shows between drops and trials. Called from its own thread."""
        return {
            "protocol_version": self.version,
            "phase": self.phase,
            "bait_drop_count": self._bait_drops,
            "bait_water_limit_ul": self.config.operator_controls.max_manual_bait_water_ul,
            **self._water,
            **self.details(),
            **self._outcome,
        }

    def _on_operator_event(self, item: dict[str, Any]) -> None:
        values = dict(item)
        values.pop("utc_time")
        self.record(values.pop("event"), values.pop("monotonic_ns"), **values)

    # Pictures

    def picture(self, asset_key: str, rgb888: bytes, photodiode: str = "off") -> bytes:
        """Pack one full-screen picture for the display, photodiode patch included."""
        if self.options.simulate:
            return f"{asset_key}:{photodiode}".encode()
        if self._renderer is None:
            self._renderer = ProductionFrameRenderer(
                self.config.display.width_px,
                self.config.display.height_px,
                self.config.display.pixel_format,
                photodiode=self.photodiode,
            )
        return self._renderer.prepare_payload(
            rgb888, photodiode_state=photodiode, asset_key=asset_key
        )

    def gray(self) -> bytes:
        pixels = self.config.display.width_px * self.config.display.height_px
        return self.picture("gray", bytes([BACKGROUND_GRAY]) * (pixels * 3))

    # Water

    def bait_allowed(self, already_given: int) -> bool:
        """Whether one more bait leaves enough water for every planned task reward."""
        bait_ul = (already_given + 1) * self.bait_volume_ul
        bait_limit = self.config.operator_controls.max_manual_bait_water_ul
        session_limit = self.config.hardware.max_session_water_ul
        return (bait_limit is None or bait_ul <= bait_limit + 1e-6) and (
            session_limit is None or self.planned_task_water_ul + bait_ul <= session_limit + 1e-6
        )

    # Running

    @property
    def stop_requested(self) -> bool:
        """The monitor asked for an orderly end: finish the drop or trial, then stop."""
        return self.control is not None and self.control.stop_requested

    def end_if_asked(self) -> None:
        """Stop here if the monitor asked for it; only call this between drops."""
        if self.stop_requested:
            raise EndedEarly("stopped by the operator")

    def withdraw_if_asked(self) -> None:
        """After a stop request, take back the actions that still wait for their time."""
        if self.stop_requested and not self._withdrawn:
            self._withdrawn = True
            self.hardware.cancel_pending()

    def check(self) -> None:
        """Raise as soon as a part of the session has failed, or the monitor aborts it."""
        self._check_parts()
        self._check_abort()

    def _check_abort(self) -> None:
        if self.control is not None and self.control.abort_requested:
            raise OperatorStop("aborted by the operator")

    def _check_parts(self) -> None:
        if self.hardware.failure:
            raise BehaviorSessionError(self.hardware.failure)
        if self._cameras is not None and self._cameras.failure:
            raise BehaviorSessionError(f"required camera failed: {self._cameras.failure}")
        screen = self.screen
        if screen is None:
            return
        if screen.error:
            raise BehaviorSessionError(f"display: {screen.error}")
        seen_ns = screen.last_flip_seen_ns
        if (
            seen_ns is not None
            and not (screen.all_shown or screen.ended)
            and time.monotonic_ns() - seen_ns > _FLIP_STALL_S * 1e9
        ):
            raise BehaviorSessionError(f"the display showed no frame for {_FLIP_STALL_S:g} s")

    def wait_until(
        self,
        condition: Callable[[], bool],
        *,
        what: str = "",
        timeout_s: float | None = None,
        tick: Callable[[], None] | None = None,
    ) -> None:
        """Wait in the main thread while watching for failures and stop signals."""
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while not condition():
            self.check()
            if tick is not None:
                tick()
            if deadline is not None and time.monotonic() > deadline:
                raise BehaviorSessionError(f"timed out waiting for {what}")
            time.sleep(_POLL_S)

    def wait_until_ns(self, monotonic_ns: int, tick: Callable[[], None] | None = None) -> None:
        self.wait_until(lambda: time.monotonic_ns() >= monotonic_ns, tick=tick)

    def show(
        self, segments: Iterable[Segment], on_segment: Callable[[Segment, int], None]
    ) -> None:
        """Start the display and return once its first frame is on the screen."""
        self.screen = Screen(self._display, segments, on_segment)
        self.screen.start()
        screen = self.screen
        self.wait_until(
            lambda: screen.frames_shown > 0 or screen.ended,
            what="the first frame",
            timeout_s=_DISPLAY_START_TIMEOUT_S,
        )
        self.check()

    def preflight(self) -> None:
        """Find out now what would otherwise make the start fail; nothing stays open."""
        options, config = self.options, self.config
        prepare_session_output_root(config.paths.output_root)
        root = config.paths.output_root / options.session_id
        if root.exists() or root.is_symlink():
            raise FileExistsError(f"session already exists: {options.session_id}")
        if self.setup.ownership_path is not None:
            with RewardHardwareOwnership(self.setup.ownership_path):
                pass
        self._check_abort()
        if options.use_cameras:
            resolve_session_cameras(config, root, enumerate_rpicam_cameras)
            self._check_abort()
        if not options.simulate and options.display_factory is None:
            display = KmsDisplayBackend(native_binary=options.native_binary)
            display.open(config.display)
            display.close()
            self._check_abort()

    def _start(self, plan: Any) -> None:
        options, config = self.options, self.config
        self.record("SESSION_START", protocol=self.protocol, seed=options.seed, dry_run=options.dry)
        self.record("CLOCK_SYNC", self.clock.reference_monotonic_ns, **self.clock.sync_fields())
        if self.control is not None:
            self.control.bind_event_sink(self._on_operator_event)
        self._clock_check.start()
        self.output.write_plan(plan)
        self.output.write_preflight_report(
            PreflightReport(
                checks=[
                    {"name": "water", "passed": True, "detail": "simulated" if options.dry else
                     f"calibrated, limit {config.hardware.max_session_water_ul:g} uL"},
                    {"name": "simulation", "passed": True, "detail": str(options.dry)},
                ]
            )
        )
        self.output.write_resource_summary(
            {
                "mode": "behavior_simulation" if options.dry else "behavior_hardware",
                "protocol": self.protocol,
                "display_connector": config.display.stimulus_connector,
                "camera_count": len(config.cameras.devices) if options.use_cameras else 0,
                "rewards_enabled": not options.dry,
                "vacuum_enabled": not options.dry,
                "ttl_enabled": options.use_ttl and not options.dry,
                "gpio_outputs_acquired": not options.dry,
            }
        )
        if config.telemetry.enabled and options.telemetry is None:
            self._telemetry = UdpTelemetryPublisher(config.telemetry.host, config.telemetry.port)
        self._check_abort()
        self.hardware.start()
        self._check_abort()
        if options.use_cameras:
            self._cameras = SessionCameras(config, self.root, self.record, **options.camera_options)
            self._cameras.start()
            self._check_abort()
        if options.display_factory is not None:
            self._display = options.display_factory()
        elif options.simulate:
            self._display = FakeDisplayBackend(paced=True)
        else:
            self._display = KmsDisplayBackend(native_binary=options.native_binary)
        self._display.photodiode = self.photodiode
        self._display.open(config.display)

    def run(
        self,
        plan: Any,
        body: Callable[[BehaviorSession], None],
        report: Callable[[BehaviorSession], dict[str, Any]],
        commit: Callable[[BehaviorResult], None] | None = None,
    ) -> BehaviorResult:
        """Run `body`, then save everything, whatever ended it.

        `report` writes the protocol's own files from `events`. It also runs for a session
        that stopped early. `commit` runs last, for real water and passing quality checks.
        It also runs if only a recording failed at the end: the animal did the whole session.
        """
        options = self.options
        self.output = new_session(
            self.config,
            protocol_name=self.protocol,
            session_id=options.session_id,
            seed=options.seed,
            operator_session_metadata=options.operator_metadata,
        )
        self.output.write_initial_outputs()
        self.clock = SessionClock.start(options.session_id)
        self._clock_check = ClockCheck(
            self.clock, self.root, simulated=options.simulate, say=self.say
        )
        self._stream = UnifiedEventStream(
            self.root / "events.jsonl",
            session_id=options.session_id,
            clock=self.clock,
            capacity=65536,
        )
        with session_signals(), self.keys:
            try:
                try:
                    self._start(plan)
                    body(self)
                    # The experiment is over, so a late Ctrl-C must not cut off saving it.
                    defer_session_signals()
                    self._end_control()
                    self._check_abort()
                    self.status = "COMPLETE"
                except EndedEarly as exc:
                    defer_session_signals()
                    self.status = "COMPLETE"
                    self.stopped_early = True
                    self.record("SESSION_STOPPED", reason=str(exc))
                except Exception as exc:  # noqa: BLE001 — saved as the session's error
                    self.error = str(exc) or type(exc).__name__
                    self.record("SESSION_FAILURE", error=self.error)
            except KeyboardInterrupt as exc:
                self.status = "INTERRUPTED"
                self.error = str(exc) if isinstance(exc, OperatorStop) else (
                    "operator interrupted session"
                )
                self.record("SESSION_INTERRUPTED", reason=getattr(exc, "signal_name", "SIGINT"))
            defer_session_signals()
            self._end_control()
            self._shut_down()
            written = self._save(report)
            result = BehaviorResult(self.root, self.status, self.error, written)
            if commit is not None and written.get("qc_pass") and not options.dry:
                commit(result)
        return result

    def _end_control(self) -> None:
        """From here on stop and abort are refused: saving must not be interrupted."""
        if self.control is not None:
            self.control.mark_finishing()

    def early_stop(self) -> dict[str, bool]:
        """Marks the files of a session that the monitor stopped before its end."""
        return {"stopped_early_by_operator": True} if self.stopped_early else {}

    @property
    def ran_to_its_end(self) -> bool:
        return self.status == "COMPLETE" and not self.stopped_early

    def _step(self, name: str, action: Callable[[], Any]) -> Any:
        try:
            return action()
        except Exception as exc:  # noqa: BLE001 — the remaining parts must still be released
            self.cleanup_errors.append(f"{name}: {exc}")
            return None

    def _shut_down(self) -> None:
        complete = self.status == "COMPLETE"
        # Valves first: nothing that follows may delay closing them.
        self.hardware_summary = (
            self._step("valves and licks", lambda: self.hardware.stop(abort=not complete)) or {}
        )
        payload = None
        if self.screen is not None:
            self.screen.finish()
            if not self.screen.join(_DISPLAY_STOP_TIMEOUT_S):
                self.cleanup_errors.append("the display did not stop in time")
            payload = self.screen.payload
        if payload is not None:
            self._step("display trace", lambda: self._save_display(payload))
        if self._cameras is not None:
            cameras = self._cameras
            self._step("cameras", lambda: cameras.stop(payload))
        if self._display is not None:
            self._step("display", self._display.close)
        problems = self._problems(payload) if complete else []
        if problems:
            self.status, self.error = "FAILED", "; ".join(problems)

    def _problems(self, payload: dict[str, Any] | None) -> list[str]:
        """Reasons why a session that ran to its end still cannot count as complete."""
        problems = [text for text in (self.hardware.failure, self.screen and self.screen.error) if text]
        summary = self.hardware_summary
        if not summary.get("outputs_closed"):
            problems.append("the outputs were not confirmed closed")
        if summary.get("dropped_event_count"):
            problems.append("the valve and lick process dropped events")
        if payload is None:
            problems.append("the display returned no flip trace")
        elif payload.get("flip_trace_truncated") or not payload.get("frame_index_contiguous"):
            problems.append("the flip trace has gaps")
        elif payload.get("aborted") or payload.get("restored") is not True:
            problems.append("the display did not end cleanly")
        return problems

    def _save_display(self, payload: dict[str, Any]) -> None:
        # A long session has hundreds of thousands of flips, so keep the file compact.
        trace = self.root / "kms_timing_trace.json"
        partial = trace.with_suffix(".partial")
        partial.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
        partial.replace(trace)
        self.output.write_display_result(
            {key: value for key, value in payload.items() if key != "flip_events"}
        )

    def _save(self, report: Callable[[BehaviorSession], dict[str, Any]]) -> dict[str, Any]:
        written = self._step("session files", lambda: report(self)) or {}
        assert self._stream is not None
        emit = self._stream.emit_reliable
        self._step("clock check", lambda: self._clock_check.finish(emit))
        self.record("SESSION_END", status=self.status, error=self.error)
        self._outcome = {"status": self.status, "qc_pass": bool(written.get("qc_pass"))}
        self._step("telemetry", lambda: self.publish("lifecycle", status=self.status))
        if self.control is not None:
            self.control.bind_event_sink(lambda _item: None)
        self._step("telemetry", self._telemetry.close)
        diagnostics = self._step("event log", self._stream.close) or self._stream.diagnostics()
        if diagnostics["dropped_count"] or diagnostics["error_count"]:
            self.cleanup_errors.append("the event log dropped or failed to write events")
        if self.cleanup_errors:
            self.status = "FAILED"
            self.error = "; ".join(filter(None, (self.error, *self.cleanup_errors)))
        self._step(
            "session summary",
            lambda: atomic_write_json(
                self.root / "behavior_session_summary.json",
                {
                    "protocol": self.protocol,
                    "status": self.status,
                    "error": self.error,
                    **self.early_stop(),
                    "dry_run": self.options.dry,
                    "hardware": self.hardware_summary,
                    "cameras": self._cameras.manifest if self._cameras else [],
                    "camera_commands": self._cameras.commands if self._cameras else [],
                    "event_diagnostics": diagnostics,
                    "report": written,
                },
            ),
        )
        self._step(
            "session status",
            lambda: self.output.update_status(
                self.status,
                lifecycle=self.status,
                error=self.error,
                degraded=self.cleanup_errors,
                cleanup_errors=self.cleanup_errors,
            ),
        )
        self._step("session close", self.output.close)
        return written


class OperatorStop(KeyboardInterrupt):
    """The operator ended the session from its own prompt, or aborted it on the monitor."""

    signal_name = "OPERATOR"


class EndedEarly(Exception):
    """The operator asked on the monitor for an orderly end before the plan was done."""
