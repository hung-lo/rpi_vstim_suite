"""Small, auditable water-delivery accounting helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Self


# Repeated sums of volumes such as 5.1 uL must not trip a limit they exactly reach.
_ROUNDING_UL = 1e-6


class WaterLimitError(RuntimeError):
    """Raised before a delivery that would exceed a water limit."""


@dataclass
class WaterAccounting:
    """Track task and operator water without inferring service flow volume."""

    max_manual_bait_water_ul: float | None = None
    task_reward_water_ul: float = 0.0
    operator_bait_water_ul: float = 0.0
    max_session_water_ul: float | None = None

    def __post_init__(self) -> None:
        for name in ("max_manual_bait_water_ul", "max_session_water_ul"):
            value = getattr(self, name)
            if value is not None and (not math.isfinite(value) or value <= 0):
                raise ValueError(f"{name} must be finite and positive")

    @classmethod
    def from_config(cls, config: Any) -> Self:
        return cls(
            max_manual_bait_water_ul=config.operator_controls.max_manual_bait_water_ul,
            max_session_water_ul=config.hardware.max_session_water_ul,
        )

    @property
    def total_delivered_water_ul(self) -> float:
        return self.task_reward_water_ul + self.operator_bait_water_ul

    def record_task_reward(self, volume_ul: float) -> None:
        self._validate_volume(volume_ul)
        self.task_reward_water_ul += volume_ul

    def _check_session_limit(self, volume_ul: float) -> None:
        proposed = self.total_delivered_water_ul + volume_ul
        if (
            self.max_session_water_ul is not None
            and proposed > self.max_session_water_ul + _ROUNDING_UL
        ):
            raise WaterLimitError(
                "session water limit reached: "
                f"{proposed:g} uL would exceed {self.max_session_water_ul:g} uL"
            )

    def reserve_task_reward(self, volume_ul: float) -> None:
        """Count a task reward before the valve opens, or refuse it."""
        self._validate_volume(volume_ul)
        self._check_session_limit(volume_ul)
        self.task_reward_water_ul += volume_ul

    def rollback_task_reward(self, volume_ul: float) -> None:
        """Undo a reservation for a reward whose valve certainly never opened."""
        self._validate_volume(volume_ul)
        self.task_reward_water_ul = max(0.0, self.task_reward_water_ul - volume_ul)

    def reserve_manual_bait(self, volume_ul: float) -> None:
        self._validate_volume(volume_ul)
        proposed = self.operator_bait_water_ul + volume_ul
        if (
            self.max_manual_bait_water_ul is not None
            and proposed > self.max_manual_bait_water_ul + _ROUNDING_UL
        ):
            raise WaterLimitError(
                "manual bait water limit reached: "
                f"{proposed:g} uL would exceed {self.max_manual_bait_water_ul:g} uL"
            )
        self._check_session_limit(volume_ul)
        self.operator_bait_water_ul = proposed

    def rollback_manual_bait(self, volume_ul: float) -> None:
        self._validate_volume(volume_ul)
        self.operator_bait_water_ul = max(0.0, self.operator_bait_water_ul - volume_ul)

    @staticmethod
    def _validate_volume(volume_ul: float) -> None:
        if not math.isfinite(volume_ul) or volume_ul <= 0:
            raise ValueError("water volume must be finite and positive")

    def as_dict(self) -> dict[str, float | None]:
        return {
            "task_reward_water_ul": self.task_reward_water_ul,
            "operator_bait_water_ul": self.operator_bait_water_ul,
            "total_delivered_water_ul": self.total_delivered_water_ul,
            "max_manual_bait_water_ul": self.max_manual_bait_water_ul,
            "max_session_water_ul": self.max_session_water_ul,
        }
