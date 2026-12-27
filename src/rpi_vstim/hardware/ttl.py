"""Optional TTL output that marks stimulus events for external recording systems."""

from __future__ import annotations

from typing import Any

from rpi_vstim.core.config import MAX_TTL_PULSE_MS

from .timed_output import TimedOutput


class TtlOutput(TimedOutput):
    """One pulse on `ttl_pin_bcm` per request."""

    def __init__(self, backend: Any, hardware_config: Any, **timing: Any) -> None:
        super().__init__(
            backend,
            hardware_config,
            "ttl",
            duration_ms=hardware_config.ttl_pulse_ms,
            maximum_ms=MAX_TTL_PULSE_MS,
            **timing,
        )
