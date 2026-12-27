"""Whether a session's UTC times can be compared with a recorded IRIG time code.

The NeuroKairos sender runs on the same computer and times its pulses from the system
clock. A session reads that clock once and counts on with the monotonic clock, so the two
agree unless the system clock jumps. Nothing here changes the clock or the sender, and a
problem never stops a session: it is saved and shown to the operator.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .messages import operator_messages
from .session import atomic_write_json
from .timestamps import clock_pair
from .unified_events import SessionClock

IRIG_SERVICE = "irig-sender"
CLOCK_STATUS_FILE = "clock_status.json"
# Slow corrections change both clocks alike, so any real difference comes from a jump.
MAX_UTC_ERROR_NS = 1_000_000


def _command(*args: str) -> str:
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=3,
            check=False,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C"},
            start_new_session=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


def _fields(text: str, separator: str) -> dict[str, str]:
    pairs = (line.partition(separator) for line in text.splitlines() if separator in line)
    return {name.strip().lower(): value.strip() for name, _, value in pairs}


def _number(text: str | None) -> float | None:
    try:
        return float((text or "").split()[0])
    except (IndexError, ValueError):
        return None


def chrony_state(command: Callable[..., str] = _command) -> dict[str, Any]:
    """Synchronization of the system clock; `synchronized` is None if chrony did not answer."""
    fields = _fields(command("chronyc", "-n", "tracking"), ":")
    leap = fields.get("leap status")
    offset = _number(fields.get("system time"))
    if offset is not None and "slow" in fields["system time"]:
        offset = -offset
    stratum = _number(fields.get("stratum"))
    return {
        "synchronized": None if leap is None else not leap.lower().startswith("not sync"),
        "stratum": None if stratum is None else int(stratum),
        "system_clock_ahead_s": offset,
        "root_dispersion_s": _number(fields.get("root dispersion")),
    }


def irig_state(command: Callable[..., str] = _command) -> dict[str, Any]:
    """State of the sender's service; `running` is None if systemd did not answer."""
    fields = _fields(
        command(
            "systemctl", "show", f"{IRIG_SERVICE}.service",
            "--property=LoadState,ActiveState,ActiveEnterTimestampMonotonic",
        ),
        "=",
    )
    since_us = _number(fields.get("activeentertimestampmonotonic"))
    return {
        "service": IRIG_SERVICE,
        "installed": fields["loadstate"] == "loaded" if "loadstate" in fields else None,
        "running": fields["activestate"] == "active" if "activestate" in fields else None,
        "running_since_monotonic_ns": int(since_us * 1000) if since_us else None,
    }


class ClockCheck:
    """Compares a session's clock with the system clock when it starts and ends.

    The result is in `clock_status.json`, which is written at the start already so that a
    crashed session has it too.
    """

    def __init__(
        self,
        clock: SessionClock,
        session_root: Path,
        *,
        simulated: bool,
        say: Callable[[str], None] | None = None,
    ) -> None:
        self.clock = clock
        self.path = Path(session_root) / CLOCK_STATUS_FILE
        self.simulated = simulated
        self.states: dict[str, dict[str, Any]] = {}
        self.warnings: list[str] = []
        self._say = operator_messages(say)

    def start(self) -> None:
        self._check("start")

    def finish(self, emit: Callable[..., Any]) -> None:
        """Check again and log the result as `CLOCK_CHECK`. Call it before closing the log."""
        state = self._check("end")
        try:
            emit(
                "CLOCK_CHECK",
                utc_error_ns=state["utc_error_ns"],
                clock_synchronized=state.get("chrony", {}).get("synchronized"),
                irig_running=state.get("irig", {}).get("running"),
                warnings=list(self.warnings),
            )
        except Exception as exc:  # noqa: BLE001 — the session must still be saved
            self._warn(f"the result is not in the event log: {exc}")

    def label(self, part: str) -> str:
        """One word about `irig` or `chrony` at the start, for a status display."""
        state = self.states.get("start", {}).get(part)
        if state is None:
            return "simulated" if self.simulated else "unknown"
        good, bad = {"irig": ("running", "not_running"), "chrony": ("synchronized", "not_synchronized")}[part]
        value = state["running" if part == "irig" else "synchronized"]
        return "unknown" if value is None else good if value else bad

    def _warn(self, text: str) -> None:
        self._say(f"clock warning: {text}")

    def _check(self, when: str) -> dict[str, Any]:
        utc_ns, monotonic_ns = clock_pair()
        state: dict[str, Any] = {
            "utc_ns": utc_ns,
            "monotonic_ns": monotonic_ns,
            "utc_error_ns": self.clock.fields(monotonic_ns)["utc_ns"] - utc_ns,
        }
        if not self.simulated:
            state |= {"chrony": chrony_state(), "irig": irig_state()}
        self.states[when] = state
        for warning in self._problems(when, state):
            if warning not in self.warnings:
                self.warnings.append(warning)
                self._warn(warning)
        try:
            atomic_write_json(
                self.path,
                {
                    "schema_version": 1,
                    "simulated": self.simulated,
                    "utc_error_semantics": "session UTC minus system clock; IRIG follows the system clock",
                    **self.states,
                    "warnings": self.warnings,
                },
            )
        except OSError as exc:
            self._warn(f"{self.path.name} was not saved: {exc}")
        return state

    def _problems(self, when: str, state: dict[str, Any]) -> list[str]:
        problems = []
        error_ns = state["utc_error_ns"]
        if abs(error_ns) > MAX_UTC_ERROR_NS:
            problems.append(
                f"the system clock jumped: UTC times of this session are {error_ns / 1e6:+.1f} ms "
                f"from the system clock at its {when}, so check them against the IRIG recording"
            )
        if self.simulated:
            return problems
        synchronized, irig = state["chrony"]["synchronized"], state["irig"]
        if synchronized is None:
            problems.append("chrony did not answer, so the system clock may not be synchronized")
        elif not synchronized:
            problems.append("the system clock is not synchronized and may jump")
        since_ns = irig["running_since_monotonic_ns"]
        if irig["running"] is None:
            problems.append(f"the state of the IRIG sender ({IRIG_SERVICE}) is unknown")
        elif not irig["running"]:
            problems.append(
                f"the IRIG sender ({IRIG_SERVICE}) is not running, so recordings get no time code"
            )
        elif since_ns is not None and since_ns > self.clock.reference_monotonic_ns:
            problems.append("the IRIG sender restarted during the session")
        return problems
