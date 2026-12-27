"""Turn the events of a reward-conditioning session into per-trial and session results."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from . import REWARDED_ROLES_BY_PHASE, RewardPhase

_SECOND = 1_000_000_000

READINESS_THRESHOLD = 0.80
HIGH_UNREWARDED_LICKING = 0.50
WEAK_DISCRIMINATION = 0.20

# Lick windows after image onset, in seconds.
LICK_WINDOWS = {
    "lick_count_pre_0p5_sec": (-0.5, 0.0),
    "lick_count_0_to_0p5_sec": (0.0, 0.5),
    "lick_count_0_to_1p0_sec": (0.0, 1.0),
    "lick_count_0p5_to_1p0_sec": (0.5, 1.0),
    "lick_count_1p0_to_1p5_sec": (1.0, 1.5),
    "lick_count_1p5_to_2p0_sec": (1.5, 2.0),
    "lick_count_2p0_to_3p0_sec": (2.0, 3.0),
    "lick_count_3p0_to_3p5_sec": (3.0, 3.5),
    "lick_count_3p5_to_4p0_sec": (3.5, 4.0),
}

# The columns of the older rigs. "stim_request" is now the moment the display hardware
# reports the first image frame, so no display delay has to be estimated any more. The
# columns about the older two-part image playback stay empty.
TRIAL_COLUMNS = [
    "trial_index", "trial_number", "block_number", "protocol_version", "contingency_phase",
    "image_role", "image_category", "exposure_level", "reward_trajectory",
    "current_reward_state", "presentation_probability", "presentations_per_block", "image_id",
    "image_filename", "reward_eligible", "reward_scheduled", "reward_omission_scheduled",
    "suction_scheduled", "trial_executed", "stim_presented", "trial_completed",
    "planned_iti_duration_sec", "stim_request_unix_ns", "stim_request_monotonic_ns",
    "stim_segment1_return_unix_ns", "stim_segment2_request_unix_ns",
    "stim_offset_request_unix_ns", "stim_offset_monotonic_ns", "segment_boundary_gap_sec",
    "reward_command_id", "suction_command_id", "suction_command_unix_ns",
    "suction_command_monotonic_ns", "suction_on_unix_ns", "suction_on_monotonic_ns",
    "suction_off_unix_ns", "suction_off_monotonic_ns", "suction_complete_unix_ns",
    "suction_complete_monotonic_ns", "software_suction_delay_sec",
    "estimated_suction_delay_from_physical_onset_sec", "first_reward_valve_on_unix_ns",
    "actual_reward_delay_from_software_stim_request_sec", *LICK_WINDOWS,
    "anticipatory_lick_0_to_1p0", "anticipatory_lick_0p5_to_1p0", "notes",
]
GROUP_COLUMNS = [
    "scope", "group", "n_trials", "n_trials_with_anticipatory_lick_0_to_1s",
    "anticipatory_response_fraction_0_to_1s", "n_trials_with_anticipatory_lick_0p5_to_1s",
    "anticipatory_response_fraction_0p5_to_1s", "mean_lick_count_0_to_1s",
    "mean_lick_count_0p5_to_1s",
]


def summarize_trial(
    trial: dict[str, Any],
    *,
    onset_ns: int | None,
    offset_ns: int | None,
    reward: dict[str, Any] | None,
    suction: dict[str, Any] | None,
    count_licks: Callable[[int, int], int],
    utc_ns: Callable[[int | None], int | str],
) -> dict[str, Any]:
    """One row of the trial table; a trial that was not reached keeps empty results."""
    row = dict(trial, trial_executed=onset_ns is not None, stim_presented=offset_ns is not None)
    row["trial_completed"] = (
        offset_ns is not None
        and bool(reward) == trial["reward_scheduled"]
        and bool(suction) == trial["suction_scheduled"]
    )
    if onset_ns is None:
        return row
    row.update(stim_request_monotonic_ns=onset_ns, stim_request_unix_ns=utc_ns(onset_ns))
    if offset_ns is not None:
        row.update(stim_offset_monotonic_ns=offset_ns, stim_offset_request_unix_ns=utc_ns(offset_ns))
    if reward is not None:
        on_ns = reward["valve_on_monotonic_ns"]
        row.update(
            reward_command_id=reward["command_id"],
            first_reward_valve_on_unix_ns=utc_ns(on_ns),
            actual_reward_delay_from_software_stim_request_sec=(on_ns - onset_ns) / _SECOND,
        )
    if suction is not None:
        on_ns, off_ns = suction["on_monotonic_ns"], suction["monotonic_ns"]
        delay_s = (on_ns - onset_ns) / _SECOND
        row.update(
            suction_command_id=suction["command_id"],
            software_suction_delay_sec=delay_s,
            estimated_suction_delay_from_physical_onset_sec=delay_s,
        )
        for name, at_ns in (("on", on_ns), ("off", off_ns), ("complete", off_ns)):
            row[f"suction_{name}_monotonic_ns"] = at_ns
            row[f"suction_{name}_unix_ns"] = utc_ns(at_ns)
    for name, (start_s, end_s) in LICK_WINDOWS.items():
        row[name] = count_licks(
            onset_ns + round(start_s * _SECOND), onset_ns + round(end_s * _SECOND)
        )
    row["anticipatory_lick_0_to_1p0"] = int(row["lick_count_0_to_1p0_sec"] > 0)
    row["anticipatory_lick_0p5_to_1p0"] = int(row["lick_count_0p5_to_1p0_sec"] > 0)
    return row


def _group(name: str, rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = [row for row in rows if row["trial_completed"]]
    values: dict[str, Any] = {"group": name, "n_trials": len(rows)}
    for window, column, licked in (
        ("0_to_1s", "lick_count_0_to_1p0_sec", "anticipatory_lick_0_to_1p0"),
        ("0p5_to_1s", "lick_count_0p5_to_1p0_sec", "anticipatory_lick_0p5_to_1p0"),
    ):
        responses = sum(row[licked] for row in rows)
        values[f"n_trials_with_anticipatory_lick_{window}"] = responses
        values[f"anticipatory_response_fraction_{window}"] = (
            responses / len(rows) if rows else None
        )
        values[f"mean_lick_count_{window}"] = (
            sum(row[column] for row in rows) / len(rows) if rows else None
        )
    return values


def summarize_behavior(
    rows: list[dict[str, Any]], phase: str, *, full_trial_count: int
) -> dict[str, Any]:
    """Licking before the reward time, by cue; this never changes the phase by itself."""
    plus = [row for row in rows if row["reward_eligible"]]
    minus = [row for row in rows if not row["reward_eligible"]]

    def level(group: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
        return [row for row in group if row["exposure_level"] == name]

    groups = [
        _group("all current R+", plus),
        _group("all current R-", minus),
        _group("high current R+", level(plus, "high")),
        _group("high current R-", level(minus, "high")),
        _group("medium current R+", level(plus, "medium")),
        _group("medium current R-", level(minus, "medium")),
        _group("low current R-", level(minus, "low")),
        _group("R+ omission trials", [row for row in plus if row["reward_omission_scheduled"]]),
    ]
    roles = [
        _group(role, [row for row in rows if row["image_role"] == role])
        for role in dict.fromkeys(row["image_role"] for row in rows)
    ]
    column = "anticipatory_response_fraction_0_to_1s"
    plus_fraction, minus_fraction = groups[0][column], groups[1][column]
    difference = (
        None if plus_fraction is None or minus_fraction is None else plus_fraction - minus_fraction
    )
    warnings = []
    if minus_fraction is not None and minus_fraction >= HIGH_UNREWARDED_LICKING:
        warnings.append("high unrewarded-cue licking / possible indiscriminate licking")
    if difference is not None and difference < WEAK_DISCRIMINATION:
        warnings.append("weak R+ vs R- lick discrimination")
    partial = sum(row["trial_completed"] for row in rows) < full_trial_count
    return {
        "schema_version": 1,
        "contingency_phase": phase,
        "partial": partial,
        "reversal_readiness_threshold": READINESS_THRESHOLD,
        "reversal_readiness_candidate": None
        if partial
        else plus_fraction is not None and plus_fraction >= READINESS_THRESHOLD,
        "r_plus_anticipatory_response_fraction_0_to_1s": plus_fraction,
        "r_minus_anticipatory_response_fraction_0_to_1s": minus_fraction,
        "r_plus_minus_r_minus_fraction_difference": difference,
        "r_plus_omission_anticipatory_response_fraction_0_to_1s": groups[-1][column],
        "warnings": warnings,
        "groups": groups,
        "roles": roles,
    }


def describe_behavior(summary: dict[str, Any]) -> list[str]:
    """The end-of-session lines the operator reads to decide about reversal."""
    names = {"all current R+": "R+", "all current R-": "R-", "R+ omission trials": "R+ omission"}
    lines = [
        f"BEHAVIOR SUMMARY: {summary['contingency_phase']}"
        + (" (partial session)" if summary["partial"] else "")
    ]
    for group in summary["groups"]:
        if group["group"] in names:
            fraction = group["anticipatory_response_fraction_0_to_1s"]
            share = "n/a" if fraction is None else f"{fraction:.1%}"
            lines.append(
                f"{names[group['group']]} trials with licks before the reward time: "
                f"{group['n_trials_with_anticipatory_lick_0_to_1s']}/{group['n_trials']} = {share}"
            )
    ready = summary["reversal_readiness_candidate"]
    verdict = "not assessed (partial session)" if ready is None else "YES" if ready else "NO"
    lines.append(f"R+ response of at least {READINESS_THRESHOLD:.0%} (reversal candidate): {verdict}")
    lines += [f"WARNING: {text}" for text in summary["warnings"]]
    lines.append("The phase only changes when you ask for it with --contingency-phase.")
    return lines


def _counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts = {
        "total_trials": len(rows),
        "scheduled_reward_count": sum(row["reward_scheduled"] for row in rows),
        "scheduled_omission_count": sum(row["reward_omission_scheduled"] for row in rows),
    }
    for sign, eligible in (("r_plus", True), ("r_minus", False)):
        group = [row for row in rows if row["reward_eligible"] is eligible]
        counts[f"{sign}_cue_trials"] = len(group)
        for level in ("high", "medium", "low"):
            counts[f"{level}_{sign}_cue_trials"] = sum(
                row["exposure_level"] == level for row in group
            )
    return counts


def check_protocol(
    planned: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    phase: str,
    rewards_delivered: int,
    full_trial_count: int,
) -> dict[str, Any]:
    """Compare what happened with what this protocol promises for a full session."""
    expected, actual = _counts(planned), _counts([row for row in rows if row["trial_completed"]])
    expected["reward_delivery_count"] = expected["scheduled_reward_count"]
    actual["reward_delivery_count"] = rewards_delivered
    rewarded_roles = REWARDED_ROLES_BY_PHASE[RewardPhase(phase)]
    errors = []
    if any(row["reward_eligible"] != (row["image_role"] in rewarded_roles) for row in rows):
        errors.append("reward eligibility does not match the phase")
    if any(row.get("reward_command_id") and not row["reward_scheduled"] for row in rows):
        errors.append("a reward was delivered on a trial without one")
    if len(planned) != full_trial_count:
        errors.append(f"{len(planned)} trials were planned instead of {full_trial_count}")
    errors += [
        f"{name}: expected {value}, got {actual[name]}"
        for name, value in expected.items()
        if actual[name] != value
    ]
    return {
        "contingency_phase": phase,
        "full_session_qc": "fail" if errors else "pass",
        "qc_pass": not errors,
        "expected": expected,
        "actual": actual,
        "errors": errors,
    }
