"""Suction that clears leftover water from the spout."""

from __future__ import annotations

from typing import Any

from rpi_vstim.core.config import MAX_SUCTION_OPEN_MS

from .timed_output import TimedOutput


class SuctionController(TimedOutput):
    """One continuous opening of the vacuum line per request."""

    def __init__(self, backend: Any, hardware_config: Any, **timing: Any) -> None:
        super().__init__(
            backend,
            hardware_config,
            "vacuum",
            duration_ms=hardware_config.suction_duration_ms,
            maximum_ms=MAX_SUCTION_OPEN_MS,
            **timing,
        )
