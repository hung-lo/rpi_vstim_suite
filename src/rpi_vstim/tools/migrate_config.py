"""Turn an older rig's JSON settings into a TOML profile and a report of what was done.

The JSON file is only read. The valve timing of the older rigs is never converted: they gave
a drop as several short pulses, and this suite opens the valve once, so the volume has to be
measured again (docs/reward_calibration.md).
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rpi_vstim.core.config import ConfigError, load_config

_PINS = {
    "reward_pin_bcm": "reward_pin_bcm",
    "suction_pin_bcm": "suction_pin_bcm",
    "lick_pin_bcm": "lick_pin_bcm",
}
_NOT_CONVERTED = {
    "reward_num_pulses": "pulse trains are not used any more; calibrate one continuous opening",
    "reward_pulse_on_sec": "a pulse duration says nothing about one continuous opening",
    "reward_pulse_off_sec": "pulse trains are not used any more",
    "lick_bounce_time_sec": "licks are now classified by release_stable_ms and "
    "min_classified_lick_interval_ms",
    "suction_delay_from_stim_onset_sec": "part of the protocol; 3.5 s is its default",
    "display_timing_calibration_id": "display timing is now measured on every frame",
    "display_timing_calibration_refresh_rate_hz": "display timing is now measured on every frame",
    "stim_segment1_refreshes": "images are no longer played in two parts",
    "stim_segment2_refreshes": "images are no longer played in two parts",
    "stimulus_onset_compensation_sec": "water is now timed from the reported image onset",
    "simulate_gpio": "use the --simulate-gpio option",
    "notes": "copied into this report only",
}


@dataclass
class Migration:
    hardware: dict[str, Any] = field(default_factory=dict)
    converted: list[dict[str, Any]] = field(default_factory=list)
    not_converted: list[dict[str, Any]] = field(default_factory=list)

    def _keep(self, old: str, value: Any, new: str, new_value: Any) -> None:
        self.hardware[new] = new_value
        self.converted.append({"setting": old, "value": value, "new_setting": new,
                               "new_value": new_value})

    def add(self, name: str, value: Any) -> None:
        if value is None:
            self._skip(name, value, "it was not set")
        elif name in _PINS:
            self._keep(name, value, _PINS[name], int(value))
        elif name == "suction_duration_sec":
            self._keep(name, value, "suction_duration_ms", round(float(value) * 1000, 6))
        elif name == "maximum_session_reward_ul":
            self._keep(name, value, "max_session_water_ul", float(value))
        elif name in ("reward_volume_ul", "reward_volume_ul_per_train"):
            self._skip(
                name, value, "set reward_target_ul to this volume once the valve is calibrated"
            )
        else:
            self._skip(name, value, _NOT_CONVERTED.get(name, "not known to this suite"))

    def _skip(self, name: str, value: Any, reason: str) -> None:
        self.not_converted.append({"setting": name, "value": value, "reason": reason})

    def toml(self, source: Path) -> str:
        lines = [
            f"# Settings taken from {source.name}. Copy them into the rig profile you use, for",
            "# example a copy of config/rigs/pi5_reward.example.toml, and read the report beside",
            "# this file: the valve still has to be calibrated for this suite.",
            "",
            "[hardware]",
        ]
        lines += [f"{name} = {value}" for name, value in self.hardware.items()]
        return "\n".join(lines) + "\n"


def import_legacy(source: Path, output: Path) -> tuple[Path, Path]:
    """Write `output` and a report beside it; neither may exist yet."""
    report_path = output.with_suffix(".migration.json")
    for path in (output, report_path):
        if path.exists():
            raise ConfigError(f"{path} exists; choose another output file")
    try:
        legacy = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {source}: {exc}") from exc
    if not isinstance(legacy, dict):
        raise ConfigError(f"{source} does not contain a settings object")
    migration = Migration()
    for name, value in legacy.items():
        try:
            migration.add(name, value)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{source}: {name} has an invalid value: {value!r}") from exc
    if not migration.hardware:
        raise ConfigError(f"{source} has no settings that this suite can use")
    output.write_text(migration.toml(source), encoding="utf-8")
    try:
        load_config(output)
    except ConfigError:
        output.unlink()
        raise
    report = {
        "source": str(source),
        "output": str(output),
        "converted": migration.converted,
        "not_converted": migration.not_converted,
    }
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return output, report_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("legacy_json", type=Path)
    parser.add_argument("--output", type=Path, help="new TOML file; default: beside the JSON file")
    args = parser.parse_args(argv)
    try:
        output, report_path = import_legacy(
            args.legacy_json, args.output or args.legacy_json.with_suffix(".toml")
        )
    except (ConfigError, OSError) as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        return 2
    report = json.loads(report_path.read_text(encoding="utf-8"))
    print(f"{output}\n{report_path}")
    for item in report["not_converted"]:
        print(f"not converted: {item['setting']} = {item['value']!r}: {item['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
