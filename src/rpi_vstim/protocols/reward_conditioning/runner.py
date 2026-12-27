"""Run reward conditioning: 14 images, some of which predict water one second after onset.

Order: gray screen until the operator starts, gray baseline (PRE), 500 image trials (TASK),
gray baseline (POST). Reward and suction are timed from the moment the display hardware
reports the first frame of the image.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from threading import Event
from typing import Any

from rpi_vstim.core.assets import AssetPreparer, AssetResolver
from rpi_vstim.core.config import Config, ConfigError
from rpi_vstim.core.plan import PlannedEvent, SessionPlan, with_frame_offsets
from rpi_vstim.core.session import atomic_write_json
from rpi_vstim.core.terminal_keys import TerminalKeys
from rpi_vstim.protocols.behavior import (
    BACKGROUND_GRAY,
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

from . import PROTOCOL_VERSION
from .cohort import TRIALS_PER_BLOCK, CohortError, CohortStore, Mouse, choose_phase, make_trials
from .cohort import summarize_plan as summarize_trial_plan
from .summary import (
    GROUP_COLUMNS,
    TRIAL_COLUMNS,
    check_protocol,
    describe_behavior,
    summarize_behavior,
    summarize_trial,
)

PROTOCOL = "reward-conditioning"
FULL_BLOCKS = 10
FULL_TRIALS = FULL_BLOCKS * TRIALS_PER_BLOCK
_SECOND = 1_000_000_000
_CLEAN_GRAY_S = 0.75
"""Gray left between the end of suction and the next image."""
_REPORT_EVERY = 10

EVENT_COLUMNS = [
    "utc_iso", "unix_time_utc_sec", "unix_time_ns", "monotonic_ns", "event_type", "phase",
    "trial_index", "trial_number", "block_number", "image_role", "image_filename",
    "reward_scheduled", "suction_scheduled", "command_id", "channel", "notes",
]
LICK_COLUMNS = [
    "unix_time_ns", "monotonic_ns", "event_type", "phase", "trial_index", "trial_number",
    "block_number", "image_role", "image_filename", "reward_scheduled", "suction_scheduled",
    "channel",
]


@dataclass(frozen=True)
class ConditioningSettings:
    mouse_id: str
    seed: int = 0
    refresh_hz: float = 60.0
    phase: str | None = None
    """None keeps the phase the mouse is in."""
    allow_phase_rollback: bool = False
    new_mouse: bool = False
    blocks: int = FULL_BLOCKS
    trial_limit: int | None = None
    """Dry runs only: stop after this many trials."""
    iti_min_s: float = 3.0
    iti_max_s: float = 4.5
    image_s: float = 1.5
    reward_delay_s: float = 1.0
    suction_delay_s: float = 3.5
    pre_gray_s: float = 300.0
    post_gray_s: float = 300.0
    lick_channel: str = "lick_left"
    max_reward_lateness_ms: float = 50.0
    start_immediately: bool = False
    simulate_licks: bool = False
    session_notes: str = ""

    def __post_init__(self) -> None:
        if min(self.pre_gray_s, self.post_gray_s) < 0:
            raise ValueError("gray baselines must not be negative")
        if self.trial_limit is not None and self.trial_limit < 1:
            raise ValueError("the trial limit must be at least 1")
        if self.lick_channel not in {"lick_left", "lick_right"}:
            raise ValueError("lick_channel must be lick_left or lick_right")
        if self.max_reward_lateness_ms <= 0:
            raise ValueError("max_reward_lateness_ms must be positive")

    def frames(self, seconds: float) -> int:
        return round(seconds * self.refresh_hz)


class _Conditioning:
    def __init__(
        self,
        session: BehaviorSession,
        settings: ConditioningSettings,
        mouse: Mouse,
        phase: str,
        trials: list[dict[str, Any]],
        store: CohortStore,
    ) -> None:
        self.session = session
        self.settings = settings
        self.mouse = mouse
        self.phase = phase
        self.trials = trials
        self.store = store
        # Suction of the last trial, which has no gray interval of its own, needs its time.
        tail_s = settings.suction_delay_s - settings.image_s + 2.0
        self.post_s = max(settings.post_gray_s, tail_s)
        self.onsets: list[int] = []
        self.offsets: list[int] = []
        self.rows: list[dict[str, Any]] = []
        self.image_hashes: dict[str, str] = {}
        self._go = Event()
        self._pictures: dict[str, bytes] = {}
        self._gray = b""
        self._images_sent = 0
        self._cut_short = False
        if settings.start_immediately:
            self._go.set()

    # Pictures

    def plan(self) -> SessionPlan:
        settings = self.settings
        events = [
            PlannedEvent("pre", "gray", settings.frames(settings.pre_gray_s), phase="PRE")
        ]
        for trial in self.trials:
            number = str(trial["trial_number"])
            details = {
                name: trial[name]
                for name in (
                    "image_filename", "image_role", "current_reward_state", "reward_eligible",
                    "reward_scheduled", "reward_omission_scheduled", "suction_scheduled",
                )
            }
            common = {"trial_id": number, "sequence_id": f"block-{trial['block_number']}"}
            events.append(
                PlannedEvent(
                    f"image-{number}",
                    "image",
                    settings.frames(settings.image_s),
                    photodiode="on",
                    metadata=details,
                    **common,
                )
            )
            if trial is not self.trials[-1]:
                gray = settings.frames(trial["planned_iti_duration_sec"])
                events.append(PlannedEvent(f"iti-{number}", "gray", gray, **common))
        events.append(PlannedEvent("post", "gray", settings.frames(self.post_s), phase="POST"))
        return SessionPlan(
            PROTOCOL,
            settings.seed,
            with_frame_offsets(events),
            metadata={"mouse_id": settings.mouse_id, "contingency_phase": self.phase},
        )

    def prepare_pictures(self) -> None:
        session, display = self.session, self.session.config.display
        self._gray = session.gray()
        resolver = AssetResolver(session.config.paths.asset_root)
        preparer = AssetPreparer(
            resolver,
            display.width_px,
            display.height_px,
            transform="crop",
            background_value=BACKGROUND_GRAY,
        )
        for name in sorted({trial["image_filename"] for trial in self.trials}):
            session.check()
            self.image_hashes[name] = resolver.metadata(name).sha256
            rgb888 = b"" if session.options.simulate else preparer.prepare(name).rgb888
            self._pictures[name] = session.picture(name, rgb888, "on")

    def _segments(self) -> Iterator[Segment]:
        yield Segment("waiting", self._gray, done=self._go.is_set)
        for event in self.plan().events:
            name = event.metadata.get("image_filename")
            if self._cut_short or (name and self.session.stop_requested):
                self._cut_short = True
                # The display cannot stop before its second frame.
                yield Segment("ending", self._gray, 2)
                return
            self._images_sent += bool(name)
            yield Segment(
                event.event_id,
                self._pictures[name] if name else self._gray,
                event.frame_count,
                (lambda: False) if name else self._end_here,
                asset_key=name or "gray",
                photodiode=event.photodiode,
                trial_id=event.trial_id or "",
            )

    def _end_here(self) -> bool:
        """Cut this gray short: the monitor asked to stop, and no water is left to clear."""
        session, shown = self.session, len(self.onsets)
        if not session.stop_requested or shown < self._images_sent:
            return False
        if (
            shown
            and self.trials[shown - 1]["suction_scheduled"]
            and session.outcome("SUCTION_OFF", f"suction-{shown}") is None
        ):
            return False
        self._cut_short = True
        return True

    def _on_segment(self, segment: Segment, at_ns: int) -> None:
        """Called at the first flip of a picture, so all timing starts here."""
        session = self.session
        kind = segment.event_id.split("-")[0]
        if kind == "image":
            trial = self.trials[int(segment.trial_id) - 1]
            session.phase = "TASK"
            self._schedule(trial, at_ns)
            session.record(
                "IMAGE_ON",
                at_ns,
                trial_id=segment.trial_id,
                image_filename=trial["image_filename"],
                image_role=trial["image_role"],
            )
            self.onsets.append(at_ns)
            return
        if len(self.offsets) < len(self.onsets):
            session.record("IMAGE_OFF", at_ns, trial_id=str(len(self.onsets)))
            self.offsets.append(at_ns)
        if kind in ("pre", "post"):
            session.phase = kind.upper()
            session.record(f"{session.phase}_START", at_ns)

    def _schedule(self, trial: dict[str, Any], onset_ns: int) -> None:
        settings, hardware = self.settings, self.session.hardware
        number = str(trial["trial_number"])
        if self.session.options.use_ttl:
            hardware.schedule("ttl", f"ttl-{number}", trial_id=number)
        for kind, scheduled, delay_s in (
            ("reward", trial["reward_scheduled"], settings.reward_delay_s),
            ("suction", trial["suction_scheduled"], settings.suction_delay_s),
        ):
            if scheduled:
                hardware.schedule(
                    kind,
                    f"{kind}-{number}",
                    deadline_ns=onset_ns + round(delay_s * _SECOND),
                    max_late_ms=settings.max_reward_lateness_ms,
                    trial_id=number,
                )
        if settings.simulate_licks and trial["reward_eligible"]:
            hardware.schedule(
                "lick",
                f"lick-{number}",
                deadline_ns=onset_ns + 6 * _SECOND // 10,
                channel=settings.lick_channel,
            )

    # Running

    def body(self, session: BehaviorSession) -> None:
        if not self._pictures:
            self.prepare_pictures()
        session.show(self._segments(), self._on_segment)
        if not self._go.is_set():
            self._wait_for_operator()
            self._go.set()
        if session.control is not None:
            session.control.set_remaining(self.plan().total_frames / self.settings.refresh_hz)
        screen = session.screen
        assert screen is not None
        session.wait_until(lambda: screen.all_shown, tick=self._follow)
        self._follow(ended=True)
        if self._cut_short:
            session.end_if_asked()

    def _wait_for_operator(self) -> None:
        """Hold the gray screen until the recording is ready; test drops count as bait."""
        session = self.session
        session.phase = "SETUP"
        session.keys.discard()
        session.say(
            "Gray screen is on. Enter = start the baseline, R = one test drop, "
            "V = test suction, Q = abort"
            if session.control is None
            else "Gray screen is on: waiting for the monitor"
        )
        tests = 0
        while True:
            session.check()
            session.end_if_asked()
            allowed = session.bait_allowed(tests)
            session.keys.offer(
                begin_task="\n", test_suction="v", deliver_bait="r" if allowed else None
            )
            key = session.keys.poll()
            if key is None:
                time.sleep(0.01)
            elif key in ("\r", "\n"):
                return
            elif key in ("q", "Q"):
                raise OperatorStop("aborted by operator before the baseline")
            elif key in ("r", "R") and not allowed:
                session.say("Water limit reached: no more test drops")
            elif key in ("r", "R"):
                tests += 1
                self._test("bait", f"test-reward-{tests}", "BAIT_DELIVERED", source="setup")
                session.say(f"Test drop {tests} delivered")
            elif key in ("v", "V"):
                self._test("suction", f"test-suction-{len(session.events)}", "SUCTION_OFF")
                session.say("Test suction done")

    def _test(self, kind: str, name: str, done: str, **fields: Any) -> None:
        session = self.session
        session.hardware.schedule(kind, name, **fields)
        session.wait_until(lambda: session.outcome(done, name), what=name, timeout_s=5.0)

    def _follow(self, ended: bool = False) -> None:
        """Check every finished trial, and stop if a reward or suction did not happen."""
        finished = len(self.offsets) if ended else len(self.onsets) - 1
        while len(self.rows) < finished:
            trial = self.trials[len(self.rows)]
            row = self._row(trial)
            number = trial["trial_number"]
            if not row["trial_completed"]:
                raise BehaviorSessionError(
                    f"trial {number}: a scheduled reward or suction did not happen on time"
                )
            self.rows.append(row)
            self._publish(row)
            if number % _REPORT_EVERY == 0:
                self._say_progress(number)

    def _row(self, trial: dict[str, Any]) -> dict[str, Any]:
        session, index, number = self.session, trial["trial_index"], trial["trial_number"]
        return summarize_trial(
            trial,
            onset_ns=self.onsets[index] if index < len(self.onsets) else None,
            offset_ns=self.offsets[index] if index < len(self.offsets) else None,
            reward=session.outcome("REWARD_DELIVERED", f"reward-{number}"),
            suction=session.outcome("SUCTION_OFF", f"suction-{number}"),
            count_licks=lambda start, end: len(session.licks_between(start, end)),
            utc_ns=session.utc_ns,
        )

    def _publish(self, row: dict[str, Any]) -> None:
        names = (
            "trial_number", "block_number", "contingency_phase", "image_role", "image_filename",
            "exposure_level", "current_reward_state", "reward_eligible", "reward_scheduled",
            "reward_omission_scheduled", "suction_scheduled", "anticipatory_lick_0_to_1p0",
            "lick_count_0_to_1p0_sec",
        )
        self.session.publish(
            "trial",
            trial_id=str(row["trial_number"]),
            mouse_id=self.settings.mouse_id,
            total_trials=len(self.trials),
            task_reward_water_ul=self._water_ul(),
            **{name: row[name] for name in names},
        )

    def _water_ul(self) -> float:
        return sum(row["reward_scheduled"] for row in self.rows) * self.session.reward_volume_ul

    def _say_progress(self, number: int) -> None:
        summary = summarize_behavior(self.rows, self.phase, full_trial_count=FULL_TRIALS)
        shares = [
            "n/a" if value is None else f"{value:.0%}"
            for value in (
                summary["r_plus_anticipatory_response_fraction_0_to_1s"],
                summary["r_minus_anticipatory_response_fraction_0_to_1s"],
            )
        ]
        left_s = self.post_s + sum(
            trial["planned_iti_duration_sec"] + self.settings.image_s
            for trial in self.trials[number:]
        )
        self.session.say(
            f"Trial {number}/{len(self.trials)}: licked before reward time on R+ {shares[0]}, "
            f"R- {shares[1]}; water {self._water_ul():g} uL; about {left_s / 60:.0f} min left"
        )

    # Files

    def report(self, session: BehaviorSession) -> dict[str, Any]:
        rows = [self._row(trial) for trial in self.trials]
        write_csv(session.path("planned_sequence.csv"), self.trials, list(self.trials[0]))
        write_csv(session.path("trial_summary.csv"), rows, TRIAL_COLUMNS)
        images = [
            {**image, "sha256": self.image_hashes.get(image["image_filename"], "")}
            for image in self.mouse.images
        ]
        write_csv(session.path("image_assignment.csv"), images, list(images[0]))
        plan_summary = summarize_trial_plan(self.trials)
        write_csv(session.path("plan_summary.csv"), plan_summary, list(plan_summary[0]))
        ordered = sorted(session.events, key=lambda event: event["monotonic_ns"])
        events = [self._event_row(event) for event in ordered]
        write_csv(session.path("event_log.csv"), events, EVENT_COLUMNS)
        licks = [row for row in events if row["event_type"] == "lick_onset"]
        write_csv(session.path("lick_events.csv"), licks, LICK_COLUMNS)

        behavior = summarize_behavior(rows, self.phase, full_trial_count=FULL_TRIALS)
        atomic_write_json(session.path("behavior_summary.json"), behavior)
        write_csv(
            session.path("behavior_summary.csv"),
            [{"scope": "group", **row} for row in behavior["groups"]]
            + [{"scope": "role", **row} for row in behavior["roles"]],
            GROUP_COLUMNS,
        )
        qc = self._quality(session, rows)
        atomic_write_json(session.path("session_qc.json"), qc)
        water = session.hardware_summary.get("water", {})
        atomic_write_json(
            session.path("metadata.json"),
            {
                "protocol_name": "reward_conditioning",
                "protocol_version": PROTOCOL_VERSION,
                "mouse_id": self.settings.mouse_id,
                "session_id": session.options.session_id,
                "status": session.status,
                "dry_run": session.options.dry,
                **session.early_stop(),
                "contingency_phase": self.phase,
                "phase_before_session": self.mouse.phase,
                "sequence_seed": self.settings.seed,
                "settings": asdict(self.settings),
                "session_notes": self.settings.session_notes,
                "assignment_path": str(self.store.assignment_path(self.settings.mouse_id)),
                "state_path": str(self.store.state_path(self.settings.mouse_id)),
                "timing_reference": "first flip of each image, reported by the display hardware",
                "reward_volume_ul": session.reward_volume_ul,
                "reward_open_duration_ms": session.setup.reward.open_duration_ms,
                "suction_duration_ms": session.setup.hardware.suction_duration_ms,
                "planned_task_water_ul": session.planned_task_water_ul,
                **water,
            },
        )
        for line in describe_behavior(behavior):
            session.say(line)
        return {
            "qc_pass": qc["qc_pass"],
            "contingency_phase": self.phase,
            "completed_trials": sum(row["trial_completed"] for row in rows),
            "total_delivered_water_ul": water.get("total_delivered_water_ul"),
            "reversal_readiness_candidate": behavior["reversal_readiness_candidate"],
        }

    def _quality(self, session: BehaviorSession, rows: list[dict[str, Any]]) -> dict[str, Any]:
        summary = session.hardware_summary
        counts = summary.get("counts", {})
        protocol = check_protocol(
            self.trials,
            rows,
            phase=self.phase,
            rewards_delivered=counts.get("reward_done", 0),
            full_trial_count=FULL_TRIALS,
        )
        checks = {
            "the session ran to its end": session.ran_to_its_end,
            "the protocol was followed exactly": protocol["qc_pass"],
            "no action was missed": not any(
                value for name, value in counts.items() if name.endswith("_missed")
            ),
            "the outputs were closed": bool(summary.get("outputs_closed")),
        }
        return {
            "qc_pass": all(checks.values()),
            "qc_fail_reasons": [name for name, passed in checks.items() if not passed],
            "protocol_qc": protocol,
            "hardware_counts": counts,
        }

    def _event_row(self, event: dict[str, Any]) -> dict[str, Any]:
        at_ns = event["monotonic_ns"]
        utc = self.session.clock.fields(at_ns)
        number = event.get("trial_id") or str(sum(onset <= at_ns for onset in self.onsets) or "")
        trial = self.trials[int(number) - 1] if number else {}
        return {
            **trial,
            "utc_iso": utc["utc_time"],
            "unix_time_utc_sec": utc["utc_ns"] / _SECOND,
            "unix_time_ns": utc["utc_ns"],
            "monotonic_ns": at_ns,
            "event_type": legacy_event_type(event["event"]),
            "phase": event.get("phase", ""),
            "command_id": event.get("command_id", ""),
            "channel": event.get("channel", ""),
            "notes": event.get("error", ""),
        }


def _find_mouse(
    store: CohortStore, settings: ConditioningSettings, options: RunOptions
) -> Mouse:
    if store.exists(settings.mouse_id):
        if settings.new_mouse:
            raise CohortError(f"mouse {settings.mouse_id} already has files; omit --new-mouse")
        return store.load(settings.mouse_id)
    if options.dry or settings.new_mouse:
        return store.draft(settings.mouse_id)[0]
    raise CohortError(
        f"mouse {settings.mouse_id} has no files in {store.root}. Copy them from the older rig "
        "to keep its images and phase, or use --new-mouse if it has never done this task"
    )


def run_reward_conditioning(
    config: Config,
    settings: ConditioningSettings,
    options: RunOptions,
    *,
    cohort_root: Path,
    say: Callable[[str], None] | None = None,
) -> BehaviorResult:
    return prepare_reward_conditioning(
        config, settings, options, cohort_root=cohort_root, say=say
    ).run()


def prepare_reward_conditioning(
    config: Config,
    settings: ConditioningSettings,
    options: RunOptions,
    *,
    cohort_root: Path,
    say: Callable[[str], None] | None = None,
) -> PreparedSession:
    keyboard = options.control is None
    if not settings.start_immediately and keyboard and not TerminalKeys().available:
        raise ConfigError(
            "starting by key press needs an interactive terminal; or use --start-immediately"
        )
    if not options.dry:
        if settings.simulate_licks or settings.trial_limit is not None:
            raise ConfigError("synthetic licks and trial limits are only for dry runs")
        if settings.blocks != FULL_BLOCKS:
            raise ConfigError(f"real sessions have {FULL_BLOCKS} blocks")
    store = CohortStore(cohort_root, Path(config.paths.asset_root).glob("*.png"))
    mouse = _find_mouse(store, settings, options)
    phase = choose_phase(mouse, settings.phase, allow_rollback=settings.allow_phase_rollback)
    trials = make_trials(
        mouse.images,
        phase=phase,
        seed=settings.seed,
        blocks=settings.blocks,
        iti_min_s=settings.iti_min_s,
        iti_max_s=settings.iti_max_s,
        image_s=settings.image_s,
        reward_delay_s=settings.reward_delay_s,
        suction_delay_s=settings.suction_delay_s,
    )[: settings.trial_limit]
    session = BehaviorSession(
        config,
        options,
        protocol=PROTOCOL,
        version=PROTOCOL_VERSION,
        parameters={
            key: value for key, value in asdict(settings).items() if key != "refresh_hz"
        }
        | {"phase": phase},
        planned_rewards=sum(trial["reward_scheduled"] for trial in trials),
        lick_channel=settings.lick_channel,
        say=say,
    )
    suction_s = session.setup.hardware.suction_duration_ms / 1000
    needed_s = settings.suction_delay_s + suction_s + _CLEAN_GRAY_S - settings.image_s
    if settings.iti_min_s < needed_s:
        raise ConfigError(
            f"the shortest interval must be at least {needed_s:g} s, to leave "
            f"{_CLEAN_GRAY_S:g} s of gray after suction"
        )
    task = _Conditioning(session, settings, mouse, phase, trials, store)
    return PreparedSession(session, lambda: _run(task), task.prepare_pictures)


def _run(task: _Conditioning) -> BehaviorResult:
    session, settings, store, phase = task.session, task.settings, task.store, task.phase
    options, trials = session.options, task.trials
    if task.mouse.is_new and not options.dry:
        task.mouse = replace(store.create(settings.mouse_id), is_new=True)
    mouse = task.mouse
    minutes = task.plan().total_frames / settings.refresh_hz / 60
    session.say(
        f"Mouse {settings.mouse_id} ({'new' if mouse.is_new else 'files in ' + str(store.root)}): "
        f"{phase}, {mouse.state['completed_session_count']} completed session(s) so far\n"
        f"{len(trials)} trials, {session.planned_task_water_ul:g} uL planned, about "
        f"{minutes:.0f} min, seed {settings.seed}"
    )

    def commit(result: BehaviorResult) -> None:
        try:
            state = store.record_completed_session(settings.mouse_id, phase, options.session_id)
        except (OSError, CohortError) as exc:
            raise CohortError(
                f"the session is saved in {result.session_root}, but this mouse's state could "
                f"not be updated: {exc}"
            ) from exc
        session.say(
            f"Mouse {settings.mouse_id}: {state['completed_session_count']} completed "
            f"session(s), phase {phase}"
        )

    result = session.run(task.plan(), task.body, task.report, commit)
    if not options.dry and not result.report.get("qc_pass"):
        session.say(
            f"This session does not count for mouse {settings.mouse_id}, which stays in "
            f"{mouse.phase}. Name the phase you want next time with --contingency-phase"
        )
    return result
