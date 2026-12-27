"""Separate process that owns the reward valve, suction, TTL output, and lick inputs.

The session process renders frames and writes logs, so it can stall. Valve timing and
valve safety therefore live here: the process closes every output when it is told to
abort, when the session process disappears, and when an activation fails.

Rewards and suction are requested for an absolute CLOCK_MONOTONIC time. A request that
can no longer be met on time is reported as missed and never carried out late.
"""

from __future__ import annotations

import heapq
import multiprocessing
import queue
import signal
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

from rpi_vstim.core.config import MAX_REWARD_OPEN_MS, Config, HardwareConfig, OperatorControlsConfig

from .lgpio_backend import LgpioBackend
from .lgpio_lick import ClassifiedLick, LgpioLickMonitor, RawLickEdge
from .reward import (
    BoundedEventHandoff,
    RewardArbiter,
    RewardController,
    RewardDurationResolution,
    SimulatedRewardBackend,
    resolve_reward_duration,
)
from .suction import SuctionController
from .timed_output import TimedOutput
from .ttl import TtlOutput
from .water import WaterAccounting, WaterLimitError

KINDS = ("reward", "bait", "suction", "ttl", "lick")
DEFAULT_MAX_LATE_MS = 10.0
SIMULATED_REWARD = RewardDurationResolution(30.0, 5.0, "simulated")
_SPIN_NS = 1_000_000
_OUTBOX_CAPACITY = 65536
_SIMULATED_LICK_MS = 30


class BehaviorHardwareError(RuntimeError):
    """The valve and lick process could not start, or stopped working."""


class OutputsAborted(RuntimeError):
    """An output was cut short because the session is being aborted."""


@dataclass(frozen=True)
class WorkerSetup:
    session_id: str
    hardware: HardwareConfig
    operator_controls: OperatorControlsConfig
    simulate: bool
    use_licks: bool
    use_ttl: bool
    reward: RewardDurationResolution
    bait: RewardDurationResolution
    ownership_path: Path | None


def simulated_hardware(hardware: HardwareConfig) -> HardwareConfig:
    """Fill in the wiring a desktop profile leaves unset; no real line is ever opened."""
    canonical = HardwareConfig()
    values: dict[str, Any] = {
        name: getattr(canonical, name)
        for name in ("reward_pin_bcm", "suction_pin_bcm", "lick_pin_bcm", "lick_right_pin_bcm")
        if getattr(hardware, name) == -1
    }
    if hardware.reward_active_level is None:
        values["reward_active_level"] = 1 - hardware.reward_initial_level
    if hardware.suction_active_level is None:
        values["suction_active_level"] = 1 - hardware.suction_initial_level
    if hardware.suction_duration_ms is None:
        values["suction_duration_ms"] = 100.0
    if hardware.ttl_pin_bcm in (None, -1):
        values["ttl_pin_bcm"] = 24
    return replace(hardware, **values)


def worker_setup(
    config: Config,
    *,
    session_id: str,
    simulate: bool,
    use_licks: bool = True,
    use_ttl: bool = False,
) -> WorkerSetup:
    """Resolve every duration once, before the process starts."""
    if simulate:
        config = replace(config, hardware=simulated_hardware(config.hardware))
    hardware = config.hardware
    configured = (
        hardware.reward_open_duration_ms is not None or hardware.reward_target_ul is not None
    )
    if configured:
        reward = resolve_reward_duration(config)
    elif simulate:
        reward = SIMULATED_REWARD
    else:
        raise BehaviorHardwareError("no reward volume is configured")
    bait = reward
    if configured and config.operator_controls.bait_reward_ul is not None:
        bait = resolve_reward_duration(
            config, target_volume_ul=config.operator_controls.bait_reward_ul
        )
    for resolution in (reward, bait):
        if resolution.open_duration_ms > MAX_REWARD_OPEN_MS:
            raise BehaviorHardwareError(
                f"reward opening of {resolution.open_duration_ms:g} ms exceeds the "
                f"{MAX_REWARD_OPEN_MS:g} ms safety limit"
            )
    return WorkerSetup(
        session_id,
        hardware,
        config.operator_controls,
        simulate,
        use_licks,
        use_ttl,
        reward,
        bait,
        None if simulate else config.paths.reward_hardware_lock_path,
    )


class _OutboxHandoff(BoundedEventHandoff):
    """Send reward events straight to the worker's own bounded outbox."""

    def __init__(self, publish: Callable[[Any], None]) -> None:
        self._publish = publish

    def publish(self, event: Any) -> bool:
        self._publish(event)
        return True

    def diagnostics(self) -> dict[str, object]:
        return {}

    def close(self, timeout_s: float = 5.0) -> None:
        return None


class _Worker:
    def __init__(self, setup: WorkerSetup, connection: Connection) -> None:
        self.setup = setup
        self.connection = connection
        self.terminate = threading.Event()
        self.abort = threading.Event()
        self.outbox: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=_OUTBOX_CAPACITY)
        self.dropped = 0
        self.condition = threading.Condition()
        self.schedule: list[tuple[int, int, dict[str, Any]]] = []
        self.order = 0
        self.seen: set[str] = set()
        self.closing = False
        self.counts = {f"{kind}_{outcome}": 0 for kind in KINDS for outcome in ("done", "missed")}
        self.fault = ""
        self.backend: Any = None
        self.licks: LgpioLickMonitor | None = None
        self.suction: TimedOutput | None = None
        self.ttl: TimedOutput | None = None
        self.accounting = WaterAccounting(
            setup.operator_controls.max_manual_bait_water_ul,
            max_session_water_ul=setup.hardware.max_session_water_ul,
        )
        self.arbiter: RewardArbiter | None = None

    # Reporting

    def emit(self, event: str, *, monotonic_ns: int | None = None, **fields: Any) -> None:
        try:
            self.outbox.put_nowait(
                {
                    "event": event,
                    "monotonic_ns": time.monotonic_ns() if monotonic_ns is None else monotonic_ns,
                    **fields,
                }
            )
        except queue.Full:
            self.dropped += 1

    def _send(self) -> None:
        while (event := self.outbox.get()) is not None:
            try:
                self.connection.send(event)
            except OSError:
                return

    def _emit_reward(self, event: Any) -> None:
        fields = event.as_dict()
        name = str(fields.pop("event")).upper()
        fields.pop("session_id", None)
        self.emit(name, monotonic_ns=fields.pop("monotonic_ns"), **fields)

    def _emit_raw_lick(self, edge: RawLickEdge) -> None:
        self.emit(
            "LICK_RAW_EDGE",
            monotonic_ns=edge.timestamp_ns,
            channel=edge.channel,
            gpio_bcm=edge.bcm_pin,
            level=edge.level,
        )

    def _emit_lick(self, lick: ClassifiedLick) -> None:
        self.emit(
            "LICK",
            monotonic_ns=lick.timestamp_ns,
            channel=lick.channel,
            gpio_bcm=lick.bcm_pin,
            raw_edge_index=lick.raw_edge_index,
        )

    def _water(self) -> dict[str, float]:
        return {
            "task_water_ul": self.accounting.task_reward_water_ul,
            "bait_water_ul": self.accounting.operator_bait_water_ul,
            "session_water_ul": self.accounting.total_delivered_water_ul,
        }

    # Hardware

    def _sleep(self, seconds: float) -> None:
        """Wait during an activation, but give up at once on an abort."""
        if self.abort.is_set():
            raise OutputsAborted("outputs were aborted")
        if seconds > 0.002:
            self.abort.wait((seconds - 0.001) * 0.8)
        else:
            time.sleep(max(0.0, seconds))

    def open(self) -> None:
        setup = self.setup
        hardware = setup.hardware
        if setup.simulate:
            self.backend = SimulatedRewardBackend()
        else:
            roles = ("reward", "vacuum", "ttl") if setup.use_ttl else ("reward", "vacuum")
            self.backend = LgpioBackend(hardware, roles=roles, ownership_path=setup.ownership_path)
            self.backend.start()
        controller = RewardController(
            self.backend,
            hardware,
            duration_ms=setup.reward.open_duration_ms,
            sleep=self._sleep,
            event_sink=_OutboxHandoff(self._emit_reward),
            resolution=setup.reward,
        )
        self.arbiter = RewardArbiter(
            controller,
            task_resolution=setup.reward,
            manual_resolution=setup.bait,
            accounting=self.accounting,
        )
        if hardware.suction_duration_ms is not None:
            self.suction = SuctionController(self.backend, hardware, sleep=self._sleep)
        if setup.use_ttl:
            self.ttl = TtlOutput(self.backend, hardware, sleep=self._sleep)
        if setup.use_licks and not setup.simulate:
            self.licks = LgpioLickMonitor(
                hardware, on_raw_edge=self._emit_raw_lick, on_classified=self._emit_lick
            )
            self.licks.start()

    def close(self) -> list[str]:
        errors = []
        if self.licks is not None:
            try:
                self.licks.stop()
            except Exception as exc:  # noqa: BLE001 — the valves must still be closed
                errors.append(f"lick inputs: {exc}")
        if self.backend is not None and not self.setup.simulate:
            try:
                self.backend.stop()
            except Exception as exc:  # noqa: BLE001 — reported to the session
                errors.append(f"outputs: {exc}")
        return errors

    # Actions

    def _run_actions(self) -> None:
        while True:
            with self.condition:
                while True:
                    if self.closing or self.abort.is_set():
                        return
                    if not self.schedule:
                        self.condition.wait()
                        continue
                    wait_ns = self.schedule[0][0] - time.monotonic_ns() - _SPIN_NS
                    if wait_ns <= 0:
                        break
                    # In steps, since a system may end a long wait late in proportion to it.
                    self.condition.wait(max(wait_ns * 0.8, 200_000) / 1_000_000_000)
                deadline_ns, _order, command = heapq.heappop(self.schedule)
            while time.monotonic_ns() < deadline_ns:
                time.sleep(0.0001)
            if self.abort.is_set():
                return
            self._execute(command, deadline_ns)

    def _execute(self, command: dict[str, Any], deadline_ns: int) -> None:
        kind = command["kind"]
        name = kind.upper()
        context = {
            "command_id": command["command_id"],
            "trial_id": command["trial_id"],
            "requested_monotonic_ns": deadline_ns,
        }
        late_ns = time.monotonic_ns() - deadline_ns
        if command["max_late_ns"] is not None and late_ns > command["max_late_ns"]:
            self.counts[f"{kind}_missed"] += 1
            self.emit(f"{name}_MISSED", late_ns=late_ns, **context)
            return
        try:
            if kind in ("reward", "bait"):
                self._deliver(kind, command, context)
            elif kind == "suction":
                self._activate(name, self.suction, context)
            elif kind == "ttl":
                self._activate(name, self.ttl, context)
            else:
                self._simulate_lick(command, deadline_ns)
            self.counts[f"{kind}_done"] += 1
        except Exception as exc:  # noqa: BLE001 — a failed action must reach the session log
            if kind == "bait" and isinstance(exc, WaterLimitError):
                self.emit("BAIT_REJECTED", reason=str(exc), **self._water(), **context)
                return
            inactive_confirmed = getattr(exc, "inactive_confirmed", True)
            self.fault = self.fault or f"{kind} {command['command_id']}: {exc}"
            self.emit(
                f"{name}_FAILED",
                error=str(exc),
                inactive_confirmed=inactive_confirmed,
                water_may_have_been_delivered=getattr(exc, "may_have_activated", False),
                **self._water(),
                **context,
            )
            if not inactive_confirmed:
                self.abort.set()

    def _deliver(self, kind: str, command: dict[str, Any], context: dict[str, Any]) -> None:
        assert self.arbiter is not None
        identity = {
            "command_id": command["command_id"],
            "session_id": self.setup.session_id,
            "trial_id": command["trial_id"],
        }
        if kind == "reward":
            delivery = self.arbiter.deliver_task(**identity)
            resolution = self.setup.reward
        else:
            delivery = self.arbiter.deliver_manual(source=command.get("source", "bait"), **identity)
            resolution = self.setup.bait
        times = {item.event: item.monotonic_ns for item in delivery.events}
        self.emit(
            f"{kind.upper()}_DELIVERED",
            monotonic_ns=times["reward_valve_on"],
            valve_on_monotonic_ns=times["reward_valve_on"],
            valve_off_monotonic_ns=times["reward_valve_off"],
            actual_on_interval_ns=delivery.actual_on_interval_ns,
            volume_ul=resolution.target_volume_ul,
            **self._water(),
            **context,
        )

    def _activate(self, name: str, output: TimedOutput | None, context: dict[str, Any]) -> None:
        if output is None:
            raise BehaviorHardwareError(f"{name.lower()} is not configured")
        gpio = output.line.bcm_pin
        result = output.pulse(
            lambda on_ns: self.emit(f"{name}_ON", monotonic_ns=on_ns, gpio_bcm=gpio, **context)
        )
        self.emit(
            f"{name}_OFF",
            monotonic_ns=result.off_ns,
            gpio_bcm=gpio,
            on_monotonic_ns=result.on_ns,
            actual_on_interval_ns=result.actual_on_interval_ns,
            **context,
        )

    def _simulate_lick(self, command: dict[str, Any], deadline_ns: int) -> None:
        if not self.setup.simulate:
            raise BehaviorHardwareError("simulated licks are refused with real inputs")
        channel = command.get("channel", "lick_left")
        pin = {
            "lick_left": self.setup.hardware.lick_pin_bcm,
            "lick_right": self.setup.hardware.lick_right_pin_bcm,
        }[channel]
        release_ns = deadline_ns + _SIMULATED_LICK_MS * 1_000_000
        self._emit_raw_lick(RawLickEdge(channel, pin, 1, deadline_ns))
        self._emit_lick(ClassifiedLick(channel, pin, deadline_ns, 0))
        self._emit_raw_lick(RawLickEdge(channel, pin, 0, release_ns))

    # Commands

    def _handle(self, command: dict[str, Any]) -> bool:
        """Carry out one command; returns False once the process should stop."""
        operation = command["op"]
        if operation == "stop":
            return False
        if operation == "schedule":
            identifier = command["command_id"]
            if identifier in self.seen:
                self.emit("DUPLICATE_COMMAND_IGNORED", command_id=identifier)
                return True
            self.seen.add(identifier)
            with self.condition:
                self.order += 1
                deadline_ns = command["deadline_ns"] or time.monotonic_ns()
                heapq.heappush(self.schedule, (deadline_ns, self.order, command))
                self.condition.notify_all()
            return True
        if operation == "abort":
            self.abort.set()
        self._cancel()
        return True

    def _cancel(self) -> None:
        with self.condition:
            cancelled, self.schedule = self.schedule, []
            self.condition.notify_all()
        for _deadline, _order, command in sorted(cancelled, key=lambda item: item[:2]):
            self.emit(
                "COMMAND_CANCELLED",
                command_id=command["command_id"],
                kind=command["kind"],
                trial_id=command["trial_id"],
            )

    def _read_commands(self) -> None:
        while not self.terminate.is_set():
            try:
                if not self.connection.poll(0.1):
                    continue
                command = self.connection.recv()
            except (EOFError, OSError):
                break
            if not self._handle(command):
                return
        # The session process is gone, or something asked this one to end.
        self.abort.set()

    def run(self) -> None:
        sender = threading.Thread(target=self._send, name="behavior-events", daemon=True)
        sender.start()
        actions = threading.Thread(target=self._run_actions, name="behavior-actions", daemon=True)
        errors: list[str] = []
        try:
            self.open()
            hardware = self.setup.hardware
            self.emit(
                "HARDWARE_READY",
                simulated=self.setup.simulate,
                reward_gpio_bcm=hardware.reward_pin_bcm,
                suction_gpio_bcm=hardware.suction_pin_bcm if self.suction else None,
                ttl_gpio_bcm=hardware.ttl_pin_bcm if self.ttl else None,
                suction_duration_ms=hardware.suction_duration_ms,
                lick_inputs=self.licks.diagnostics() if self.licks is not None else None,
                **self.setup.reward.provenance_dict(),
            )
            actions.start()
            self._read_commands()
        except Exception as exc:  # noqa: BLE001 — the session must learn why this stopped
            errors.append(str(exc))
            self.emit("HARDWARE_ERROR", error=str(exc))
        finally:
            self._cancel()
            with self.condition:
                self.closing = True
                self.condition.notify_all()
            if actions.ident is not None:
                actions.join(timeout=MAX_REWARD_OPEN_MS / 1000 + 2.0)
                if actions.is_alive():
                    self.abort.set()
                    actions.join(timeout=1.0)
            errors.extend(self.close())
            self.emit(
                "HARDWARE_STOPPED",
                aborted=self.abort.is_set(),
                outputs_closed=not errors,
                errors=errors,
                fault=self.fault,
                dropped_event_count=self.dropped,
                counts=dict(self.counts),
                water=self.accounting.as_dict(),
                lick_inputs=self.licks.diagnostics() if self.licks is not None else None,
            )
            with suppress(queue.Full):
                self.outbox.put(None, timeout=1.0)
            sender.join(timeout=5.0)


def _worker_main(setup: WorkerSetup, connection: Connection) -> None:
    worker = _Worker(setup, connection)
    # Ctrl-C and a closed terminal reach this process too. The session decides when to
    # stop, and its disappearance is noticed through the closed connection.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: worker.terminate.set())
    worker.run()


class BehaviorHardware:
    """Session-side handle of the valve and lick process.

    `failure` is set as soon as an action fails or the process goes away; the session
    checks it and stops. `on_event` runs on a background thread.
    """

    def __init__(
        self, setup: WorkerSetup, *, on_event: Callable[[dict[str, Any]], None] | None = None
    ) -> None:
        self.setup = setup
        self.failure: str | None = None
        self.ready: dict[str, Any] | None = None
        self.summary: dict[str, Any] | None = None
        self._on_event = on_event
        self._send_lock = threading.Lock()
        self._changed = threading.Condition()
        self._stopping = False
        self._process: Any = None
        self._connection: Connection | None = None
        self._reader: threading.Thread | None = None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def start(self, timeout_s: float = 20.0) -> dict[str, Any]:
        context = multiprocessing.get_context("spawn")
        self._connection, child = context.Pipe(duplex=True)
        self._process = context.Process(
            target=_worker_main,
            args=(self.setup, child),
            name="rpi-vstim-behavior-hardware",
            daemon=True,
        )
        self._process.start()
        # Without this copy, the reader sees the end of the stream when the process ends.
        child.close()
        self._reader = threading.Thread(
            target=self._read_events, name="behavior-hardware-events", daemon=True
        )
        self._reader.start()
        with self._changed:
            self._changed.wait_for(
                lambda: self.ready is not None or self.failure is not None, timeout=timeout_s
            )
        if self.ready is None:
            failure = self.failure or "the valve and lick process did not report ready"
            self.stop(abort=True)
            raise BehaviorHardwareError(failure)
        return self.ready

    def _read_events(self) -> None:
        assert self._connection is not None
        while True:
            try:
                event = self._connection.recv()
            except (EOFError, OSError):
                break
            name = event["event"]
            if name.endswith(("_FAULT", "_FAILED")) or name == "HARDWARE_ERROR":
                self._fail(f"{name.lower().replace('_', ' ')}: {event['error']}")
            if self._on_event is not None:
                try:
                    self._on_event(event)
                except Exception as exc:  # noqa: BLE001 — a handler error must stop the session
                    self._fail(f"behavior event handling failed: {exc}")
            with self._changed:
                if name == "HARDWARE_READY":
                    self.ready = event
                elif name == "HARDWARE_STOPPED":
                    self.summary = event
                self._changed.notify_all()
        if self.summary is None or not self._stopping:
            self._fail("the valve and lick process stopped unexpectedly")

    def _fail(self, message: str) -> None:
        with self._changed:
            self.failure = self.failure or message
            self._changed.notify_all()

    def _send(self, command: dict[str, Any]) -> None:
        if self._connection is None:
            raise BehaviorHardwareError("the valve and lick process is not running")
        try:
            with self._send_lock:
                self._connection.send(command)
        except OSError as exc:
            self._fail("the valve and lick process stopped unexpectedly")
            raise BehaviorHardwareError(self.failure or str(exc)) from exc

    def schedule(
        self,
        kind: str,
        command_id: str,
        *,
        deadline_ns: int | None = None,
        max_late_ms: float | None = DEFAULT_MAX_LATE_MS,
        trial_id: str = "",
        **fields: Any,
    ) -> None:
        """Request one action at a CLOCK_MONOTONIC time, or now if none is given."""
        if kind not in KINDS:
            raise ValueError(f"unknown behavior action: {kind}")
        # A synthetic lick keeps its requested time however late it is handled.
        timed = deadline_ns is not None and max_late_ms is not None and kind != "lick"
        self._send(
            {
                "op": "schedule",
                "kind": kind,
                "command_id": command_id,
                "deadline_ns": deadline_ns,
                "max_late_ns": round(max_late_ms * 1_000_000) if timed else None,
                "trial_id": trial_id,
                **fields,
            }
        )

    def cancel_pending(self) -> None:
        self._send({"op": "cancel"})

    def abort(self) -> None:
        """Close the outputs now, even in the middle of an activation."""
        self._send({"op": "abort"})

    def stop(self, *, abort: bool = False, timeout_s: float = 10.0) -> dict[str, Any]:
        """Drop pending actions, close the outputs, and return the final counts."""
        self._stopping = True
        if self._process is None or self._connection is None:
            return self.summary or {}
        with suppress(BehaviorHardwareError):
            if abort:
                self._send({"op": "abort"})
            self._send({"op": "stop"})
        self._process.join(timeout=timeout_s)
        if self._process.is_alive():
            self._fail("the valve and lick process did not stop in time")
            self._process.terminate()
            self._process.join(timeout=3.0)
            if self._process.is_alive():
                self._process.kill()
                self._process.join(timeout=2.0)
        if self._reader is not None:
            self._reader.join(timeout=5.0)
        self._connection.close()
        self._process = None
        return self.summary or {}
