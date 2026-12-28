"""Run spout training: water at random intervals on a gray screen, until the mouse licks.

A reward counts as retrieved when the mouse licks between the valve opening and the
suction that clears the leftover drop. Training ends when enough of the recent rewards
were retrieved, or after the last planned reward.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

from rpi_vstim.core.config import Config, ConfigError
from rpi_vstim.core.session import atomic_write_json
from rpi_vstim.core.terminal_keys import TerminalKeys
from rpi_vstim.protocols.behavior import (
    BehaviorResult,
    BehaviorSession,
    BehaviorSessionError,
    OperatorStop,
    PreparedSession,
    RunOptions,
    Segment,
    legacy_event_type,
    write_csv,
)

from . import (
    SpoutTrainingSettings,
    anchor_training_schedule,
    build_plan,
    build_training_intervals,
    evaluate_training_criterion,
)

PROTOCOL = "spout-training"
VERSION = "spout_training_v1"
_SECOND = 1_000_000_000
_EPISODE_MARGIN_S = 2.0

PLANNED_COLUMNS = [
    "training_reward_index", "planned_interval_sec", "planned_reward_target_monotonic_ns",
]
REWARD_COLUMNS = [
    "training_reward_index", "planned_interval_sec", "planned_reward_target_monotonic_ns",
    "reward_command_id", "reward_command_unix_ns", "reward_command_monotonic_ns",
    "reward_on_unix_ns", "reward_on_monotonic_ns", "reward_off_unix_ns",
    "reward_off_monotonic_ns", "reward_complete_unix_ns", "reward_complete_monotonic_ns",
    "effective_reward_target_monotonic_ns", "software_reward_timing_error_sec",
    "suction_command_id", "suction_target_monotonic_ns", "suction_on_unix_ns",
    "suction_on_monotonic_ns", "suction_off_unix_ns", "suction_off_monotonic_ns",
    "suction_complete_unix_ns", "suction_complete_monotonic_ns", "software_suction_delay_sec",
    "lick_count_pre_reward_1p0_sec", "lick_count_reward_to_0p5_sec",
    "lick_count_reward_to_1p0_sec", "lick_count_reward_to_2p5_sec", "first_lick_latency_sec",
    "retrieval_success", "recent_20_success_count", "recent_20_success_fraction",
    "criterion_evaluable", "criterion_passed_after_this_reward",
]
LICK_COLUMNS = [
    "unix_time_ns", "monotonic_ns", "event_type", "phase", "training_reward_index",
    "reward_command_id", "channel",
]
EVENT_COLUMNS = [
    "utc_iso", "unix_time_utc_sec", "unix_time_ns", "monotonic_ns", "event_type",
    "message_type", "phase", "training_reward_index", "reward_command_id",
    "suction_command_id", "command_id", "lick_edge", "notes",
]


class _Training:
    def __init__(self, session: BehaviorSession, settings: SpoutTrainingSettings) -> None:
        self.session = session
        self.settings = settings
        self.schedule: tuple[dict[str, Any], ...] = ()
        self.rows: list[dict[str, Any]] = []
        self.criterion = self._evaluate()
        self.baits = 0
        self.baits_contacted = 0
        self.start_requested = False
        self.abort_requested = False
        # (time, training index, reward command) of each episode, to label licks later.
        self.episodes: list[tuple[int, int | str, str]] = []
        session.details = lambda: {"bait_drops_licked": self.baits_contacted}

    def _evaluate(self) -> dict[str, Any]:
        return evaluate_training_criterion(
            [row["retrieval_success"] for row in self.rows],
            minimum_rewards=self.settings.criterion_min_rewards,
            window=self.settings.criterion_window,
            fraction=self.settings.criterion_fraction,
        )

    @property
    def passed(self) -> bool:
        return bool(self.criterion["criterion_passed"])

    def body(self, session: BehaviorSession) -> None:
        settings = self.settings
        session.show([Segment("gray", session.gray())], lambda _segment, _at_ns: None)
        session.phase = "BAIT"
        if settings.bait_mode == "manual":
            self._bait_by_hand()
            self._pause("START_DELAY", settings.start_delay_s)
        elif settings.bait_mode == "auto":
            for index in range(1, settings.bait_drops + 1):
                started_ns = time.monotonic_ns()
                session.end_if_asked()
                self._bait("auto")
                if index < settings.bait_drops:
                    session.wait_until_ns(
                        started_ns + round(settings.bait_interval_s * _SECOND),
                        tick=session.end_if_asked,
                    )
            self._pause("SETTLE", settings.settle_s)
        session.phase = "TRAINING"
        self._train()

    def _pause(self, phase: str, seconds: float) -> None:
        if seconds > 0:
            self.session.phase = phase
            self.session.say(f"{phase.replace('_', ' ').lower()}: {seconds:g} s")
            self.session.wait_until_ns(
                time.monotonic_ns() + round(seconds * _SECOND), tick=self.session.end_if_asked
            )

    # Bait

    def _read_keys(self) -> bool:
        """Remember S and Q at any time; returns whether Enter was pressed."""
        key = self.session.keys.poll()
        if key in ("s", "S"):
            self.start_requested = True
        elif key in ("q", "Q"):
            self.abort_requested = True
        return key in ("\r", "\n")

    def _bait_by_hand(self) -> None:
        session = self.session
        session.keys.discard()
        session.say(
            "Manual bait: Enter = one drop, S = start training, Q = abort"
            if session.control is None
            else "Manual bait: waiting for the monitor"
        )
        while not (self.start_requested or self.abort_requested):
            session.check()
            session.end_if_asked()
            allowed = session.bait_allowed(self.baits)
            session.keys.offer(begin_task="s", deliver_bait="\n" if allowed else None)
            if self._read_keys():
                if session.bait_allowed(self.baits):
                    self._bait("manual")
                else:
                    session.say("Bait water limit reached; press S to start or Q to abort")
            time.sleep(0.01)
        if self.abort_requested:
            raise OperatorStop("manual bait aborted by operator")

    def _bait(self, source: str) -> None:
        if source == "manual":
            self.session.keys.offer(begin_task="s")
        self.baits += 1
        row = self._episode(f"bait-{self.baits}", "bait", None, tick=self._read_keys, source=source)
        self.baits_contacted += row["retrieval_success"]
        self.session.say(
            f"Bait {self.baits}: licked {'YES' if row['retrieval_success'] else 'NO'}"
        )

    # Rewards

    def _episode(
        self,
        name: str,
        kind: str,
        target_ns: int | None,
        *,
        index: int | str = "",
        tick: Callable[[], Any] | None = None,
        **command: Any,
    ) -> dict[str, Any]:
        """Deliver one drop, clear it with suction, and count the licks in between."""
        session, settings, hardware = self.session, self.settings, self.session.hardware
        suction = f"suction-{name}"
        hardware.schedule(
            kind,
            name,
            deadline_ns=target_ns,
            max_late_ms=settings.max_reward_lateness_ms,
            trial_id=str(index),
            **command,
        )
        delivered, missed = f"{kind.upper()}_DELIVERED", f"{kind.upper()}_MISSED"
        cancelled = "COMMAND_CANCELLED"
        wait_s = max(0.0, ((target_ns or 0) - time.monotonic_ns()) / _SECOND)
        session.wait_until(
            lambda: any(session.outcome(end, name) for end in (delivered, missed, cancelled)),
            what=f"the valve ({name})",
            timeout_s=wait_s + _EPISODE_MARGIN_S,
            tick=tick or session.withdraw_if_asked,
        )
        if session.outcome(cancelled, name):
            session.end_if_asked()
        reward = session.outcome(delivered, name)
        if reward is None:
            raise BehaviorSessionError(f"{name} could not be delivered on time")
        on_ns = reward["valve_on_monotonic_ns"]
        self.episodes.append((on_ns, index, name))
        suction_target_ns = on_ns + round(settings.suction_delay_s * _SECOND)
        hardware.schedule(
            "suction",
            suction,
            deadline_ns=suction_target_ns,
            max_late_ms=settings.max_reward_lateness_ms,
            trial_id=str(index),
        )
        session.wait_until(
            lambda: session.outcome("SUCTION_OFF", suction)
            or session.outcome("SUCTION_MISSED", suction),
            what=f"suction ({name})",
            timeout_s=settings.suction_delay_s + _EPISODE_MARGIN_S + 2.0,
            tick=tick,
        )
        cleared = session.outcome("SUCTION_OFF", suction)
        if cleared is None:
            raise BehaviorSessionError(f"{suction} could not run on time")
        suction_ns = cleared["on_monotonic_ns"]
        licks = session.licks_between(on_ns, suction_ns)
        command_ns = session.outcome("REWARD_COMMAND", name)["monotonic_ns"]
        complete_ns = session.outcome("REWARD_COMPLETE", name)["monotonic_ns"]
        row = {
            "reward_command_id": name,
            "suction_command_id": suction,
            "effective_reward_target_monotonic_ns": target_ns or command_ns,
            "software_reward_timing_error_sec": (on_ns - (target_ns or command_ns)) / _SECOND,
            "suction_target_monotonic_ns": suction_target_ns,
            "software_suction_delay_sec": (suction_ns - on_ns) / _SECOND,
            "lick_count_pre_reward_1p0_sec": len(session.licks_between(on_ns - _SECOND, on_ns)),
            "lick_count_reward_to_0p5_sec": len(session.licks_between(on_ns, on_ns + _SECOND // 2)),
            "lick_count_reward_to_1p0_sec": len(session.licks_between(on_ns, on_ns + _SECOND)),
            "lick_count_reward_to_2p5_sec": len(licks),
            "first_lick_latency_sec": (min(licks) - on_ns) / _SECOND if licks else "",
            "retrieval_success": bool(licks),
        }
        for column, at_ns in (
            ("reward_command", command_ns),
            ("reward_on", on_ns),
            ("reward_off", reward["valve_off_monotonic_ns"]),
            ("reward_complete", complete_ns),
            ("suction_on", suction_ns),
            ("suction_off", cleared["monotonic_ns"]),
            ("suction_complete", cleared["monotonic_ns"]),
        ):
            row[f"{column}_monotonic_ns"] = at_ns
            row[f"{column}_unix_ns"] = session.utc_ns(at_ns)
        return row

    def _train(self) -> None:
        session, settings = self.session, self.settings
        self.schedule = anchor_training_schedule(
            # A short lead, so that the first reward is not late before it is requested.
            time.monotonic_ns() + _SECOND // 5,
            build_training_intervals(settings),
        )
        write_csv(session.path("planned_rewards.csv"), self.schedule, PLANNED_COLUMNS)
        previous_on_ns = None
        for planned in self.schedule:
            session.end_if_asked()
            index = planned["training_reward_index"]
            target_ns = planned["planned_reward_target_monotonic_ns"]
            if previous_on_ns is not None:
                interval_ns = round(planned["planned_interval_sec"] * _SECOND)
                target_ns = max(target_ns, previous_on_ns + interval_ns)
            if settings.simulate_retrieval:
                self._simulate_lick(index, target_ns)
            row = planned | self._episode(f"reward-{index}", "reward", target_ns, index=index)
            previous_on_ns = row["reward_on_monotonic_ns"]
            self.rows.append(row)
            self.criterion = self._evaluate()
            fraction = self.criterion["recent_success_fraction"]
            row.update(
                recent_20_success_count=self.criterion["recent_success_count"],
                recent_20_success_fraction=fraction,
                criterion_evaluable=self.criterion["criterion_evaluable"],
                criterion_passed_after_this_reward=self.passed,
            )
            session.say(
                f"Reward {index}/{settings.max_rewards}: licked "
                f"{'YES' if row['retrieval_success'] else 'NO'}, recent {fraction:.0%}"
            )
            session.publish(
                "trial",
                trial_id=str(index),
                training_reward_index=index,
                maximum_training_rewards=settings.max_rewards,
                retrieval_success=row["retrieval_success"],
                recent_20_success_count=self.criterion["recent_success_count"],
                recent_20_success_fraction=fraction,
                criterion_evaluable=self.criterion["criterion_evaluable"],
                training_passed=self.passed,
                training_water_ul=index * session.reward_volume_ul,
            )
            if self.passed:
                session.say("Training criterion reached")
                return

    def _simulate_lick(self, index: int, reward_ns: int) -> None:
        """Synthetic mouse for dry runs: it finds the water from the third drop on."""
        if index > 2:
            self.session.hardware.schedule(
                "lick",
                f"lick-{index}",
                deadline_ns=reward_ns + _SECOND // 5,
                channel=self.settings.lick_channel,
            )

    # Files

    def report(self, session: BehaviorSession) -> dict[str, Any]:
        settings = self.settings
        write_csv(session.path("reward_summary.csv"), self.rows, REWARD_COLUMNS)
        ordered = sorted(session.events, key=lambda event: event["monotonic_ns"])
        write_csv(session.path("event_log.csv"), map(self._event_row, ordered), EVENT_COLUMNS)
        write_csv(
            session.path("lick_events.csv"),
            (self._event_row(event) for event in ordered if event["event"] == "LICK"),
            LICK_COLUMNS,
        )
        qc = self._quality(session)
        atomic_write_json(session.path("session_qc.json"), qc)
        counts = session.hardware_summary.get("water", {})
        metadata = {
            "protocol_name": "spout_training",
            "protocol_version": VERSION,
            "mouse_id": settings.mouse_id,
            "session_id": session.options.session_id,
            "status": session.status,
            "dry_run": session.options.dry,
            "settings": asdict(settings),
            "schedule_seed": settings.seed,
            "reward_volume_ul": session.reward_volume_ul,
            "bait_volume_ul": session.bait_volume_ul,
            "reward_open_duration_ms": session.setup.reward.open_duration_ms,
            "suction_duration_ms": session.setup.hardware.suction_duration_ms,
            "bait_reward_count": self.baits,
            "bait_contacted_count_session": self.baits_contacted,
            "training_reward_count": len(self.rows),
            "retrieval_success_count": sum(row["retrieval_success"] for row in self.rows),
            "training_passed": self.passed,
            **session.early_stop(),
            "planned_training_water_ul": session.planned_task_water_ul,
            **counts,
        }
        atomic_write_json(session.path("metadata.json"), metadata)
        return {
            "qc_pass": qc["qc_pass"],
            "training_passed": self.passed,
            "training_reward_count": len(self.rows),
            "total_delivered_water_ul": counts.get("total_delivered_water_ul"),
        }

    def _event_row(self, event: dict[str, Any]) -> dict[str, Any]:
        at_ns = event["monotonic_ns"]
        utc = self.session.clock.fields(at_ns)
        index, reward = "", ""
        for on_ns, episode_index, name in self.episodes:
            if on_ns > at_ns:
                break
            index, reward = episode_index, name
        command = event.get("command_id", "")
        return {
            "utc_iso": utc["utc_time"],
            "unix_time_utc_sec": utc["utc_ns"] / _SECOND,
            "unix_time_ns": utc["utc_ns"],
            "monotonic_ns": at_ns,
            "event_type": legacy_event_type(event["event"]),
            "phase": event.get("phase", ""),
            "training_reward_index": event.get("trial_id") or index,
            "reward_command_id": "" if command.startswith("suction-") else command or reward,
            "suction_command_id": command if command.startswith("suction-") else "",
            "command_id": command,
            "lick_edge": "onset" if event["event"] == "LICK" else "",
            "channel": event.get("channel", ""),
            "notes": event.get("error", ""),
        }

    def _quality(self, session: BehaviorSession) -> dict[str, Any]:
        """Hardware quality, kept separate from how well the mouse did."""
        summary = session.hardware_summary
        counts = summary.get("counts", {})
        episodes = self.baits + len(self.rows)
        checks = {
            "every drop was delivered": counts.get("reward_done", 0) + counts.get("bait_done", 0)
            == episodes,
            "every drop was followed by suction": counts.get("suction_done", 0) == episodes,
            "no action was missed": not any(
                value for name, value in counts.items() if name.endswith("_missed")
            ),
            "the outputs were closed": bool(summary.get("outputs_closed")),
            "the session ran to its end": session.ran_to_its_end,
        }
        return {
            "qc_pass": all(checks.values()),
            "qc_fail_reasons": [name for name, passed in checks.items() if not passed],
            "training_passed": self.passed,
            "attempted_training_reward_count": len(self.rows),
            "attempted_bait_reward_count": self.baits,
            "hardware_counts": counts,
            "criterion_window_size": self.settings.criterion_window,
            "final_criterion_success_fraction": self.criterion["recent_success_fraction"],
        }


def run_spout_training(
    config: Config,
    settings: SpoutTrainingSettings,
    options: RunOptions,
    *,
    say: Callable[[str], None] | None = None,
) -> BehaviorResult:
    return prepare_spout_training(config, settings, options, say=say).run()


def prepare_spout_training(
    config: Config,
    settings: SpoutTrainingSettings,
    options: RunOptions,
    *,
    say: Callable[[str], None] | None = None,
) -> PreparedSession:
    keyboard = options.control is None
    if settings.bait_mode == "manual" and keyboard and not TerminalKeys().available:
        raise ConfigError(
            "manual bait needs an interactive terminal; use --bait-mode auto or --bait-mode none"
        )
    if settings.simulate_retrieval and not options.dry:
        raise ConfigError("synthetic licks are only for dry runs")
    session = BehaviorSession(
        config,
        options,
        protocol=PROTOCOL,
        version=VERSION,
        parameters={key: value for key, value in asdict(settings).items() if key != "refresh_hz"},
        planned_rewards=settings.max_rewards,
        planned_baits=settings.bait_drops if settings.bait_mode == "auto" else 0,
        lick_channel=settings.lick_channel,
        say=say,
    )
    episode_s = settings.suction_delay_s + session.setup.hardware.suction_duration_ms / 1000 + 0.1
    if settings.interval_min_s < episode_s:
        raise ConfigError(
            f"interval_min_s must be at least {episode_s:g}, so that suction ends before the next drop"
        )
    settings = replace(settings, reward_volume_ul=session.reward_volume_ul)
    training = _Training(session, settings)
    return PreparedSession(
        session, lambda: session.run(build_plan(settings), training.body, training.report)
    )
