"""One fail-safe timed activation of a digital output line."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


class TimedOutputError(RuntimeError):
    """An activation failed; `inactive_confirmed` says whether the line is off again."""

    def __init__(self, message: str, *, on_ns: int | None, inactive_confirmed: bool) -> None:
        super().__init__(message)
        self.on_ns = on_ns
        self.inactive_confirmed = inactive_confirmed


@dataclass(frozen=True)
class TimedActivation:
    role: str
    gpio_bcm: int
    requested_duration_ms: float
    on_ns: int
    off_ns: int

    @property
    def actual_on_interval_ns(self) -> int:
        return self.off_ns - self.on_ns


class TimedOutput:
    """Activate one configured line for a fixed time and always return it to idle."""

    def __init__(
        self,
        backend: Any,
        hardware_config: Any,
        role: str,
        *,
        duration_ms: float | None,
        maximum_ms: float,
        clock_ns: Callable[[], int] = time.monotonic_ns,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.line = hardware_config.output_line(role)
        if self.line.active_level is None:
            raise ValueError(f"{role} active level is unset; validate its polarity first")
        if self.line.active_level == self.line.initial_level:
            raise ValueError(f"{role} active and idle levels must differ")
        if duration_ms is None or not math.isfinite(duration_ms) or duration_ms <= 0:
            raise ValueError(f"{role} duration must be finite and positive")
        if duration_ms > maximum_ms:
            raise ValueError(f"{role} duration must not exceed {maximum_ms:g} ms")
        self.duration_ms = float(duration_ms)
        self._backend = backend
        self._clock_ns = clock_ns
        self._sleep = sleep

    def _deactivate(self) -> int:
        transition = self._backend.set_level(self.line.role, self.line.initial_level)
        readback = getattr(transition, "readback_level", None)
        if readback is not None and readback != self.line.initial_level:
            raise RuntimeError(f"{self.line.role} did not read back as idle")
        return getattr(transition, "completed_monotonic_ns", None) or self._clock_ns()

    def pulse(self, on_active: Callable[[int], None] | None = None) -> TimedActivation:
        on_ns: int | None = None
        try:
            transition = self._backend.set_level(self.line.role, self.line.active_level)
            on_ns = getattr(transition, "completed_monotonic_ns", None) or self._clock_ns()
            if on_active is not None:
                on_active(on_ns)
            deadline_ns = on_ns + round(self.duration_ms * 1_000_000)
            while (remaining_ns := deadline_ns - self._clock_ns()) > 0:
                self._sleep(remaining_ns / 1_000_000_000)
            off_ns = self._deactivate()
        except BaseException as exc:
            # Covers a failed activation too: the line may have switched before the error.
            try:
                self._deactivate()
            except BaseException as cleanup_error:  # noqa: BLE001 — reported with the cause
                raise TimedOutputError(
                    f"{self.line.role} may still be active: {cleanup_error}",
                    on_ns=on_ns,
                    inactive_confirmed=False,
                ) from exc
            raise TimedOutputError(str(exc), on_ns=on_ns, inactive_confirmed=True) from exc
        return TimedActivation(
            self.line.role, self.line.bcm_pin, self.duration_ms, on_ns, off_ns
        )
