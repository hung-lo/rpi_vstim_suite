"""Which image means what for each mouse, which phase it is in, and its trial order.

The files and the random draws are the same as those of the older rigs, so a mouse can
continue here with its files copied over, and the same seed gives the same session:

* `_exposure_reward_v1_14_image_panel.json`: the 14 images shared by the whole cohort;
* `<mouse>_exposure_reward_v1_assignment.json`: the role of each image for one mouse;
* `<mouse>_reward_conditioning_state.json`: its phase and completed sessions.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import random
import re
import shutil
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rpi_vstim.core.session import atomic_write_json

from . import ALL_ROLES, PROTOCOL_VERSION, REWARDED_ROLES_BY_PHASE, RewardPhase
from . import role_metadata as _base_metadata

ASSIGNMENT_SCHEMA_VERSION = 3
PANEL_SCHEMA_VERSION = 2
STATE_SCHEMA_VERSION = 1
PANEL_SEED = 777
ASSIGNMENT_MASTER_SEED = 20260804
PANEL_FILENAME = "_exposure_reward_v1_14_image_panel.json"
LOCK_FILENAME = ".reward_conditioning_assignments.lock"
PANEL_SIZE = 14
TRIALS_PER_BLOCK = 50
PHASES = tuple(phase.value for phase in RewardPhase)


class CohortError(RuntimeError):
    """The saved files of a mouse or cohort are missing, damaged, or inconsistent."""


def stable_seed(*parts: object) -> int:
    digest = hashlib.sha256("|".join(map(str, parts)).encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big")


def role_metadata(role: str) -> dict[str, Any]:
    values = _base_metadata(role)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "image_category": f"{values['exposure_level']}_exposure",
        **values,
    }


# Saved files


@dataclass(frozen=True)
class Mouse:
    """The saved files of one mouse."""

    mouse_id: str
    images: tuple[dict[str, Any], ...]
    state: dict[str, Any]
    is_new: bool

    @property
    def phase(self) -> str:
        return self.state["current_phase"]


class CohortStore:
    def __init__(self, root: Path, images: Iterable[Path] = ()) -> None:
        self.root = Path(root)
        self.images = {path.name: path for path in sorted(map(Path, images))}
        self.panel_path = self.root / PANEL_FILENAME

    def _path(self, mouse_id: str, suffix: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", mouse_id):
            raise CohortError("mouse ID may only contain letters, digits, '.', '_' and '-'")
        return self.root / f"{mouse_id}_{suffix}.json"

    def assignment_path(self, mouse_id: str) -> Path:
        return self._path(mouse_id, "exposure_reward_v1_assignment")

    def state_path(self, mouse_id: str) -> Path:
        return self._path(mouse_id, "reward_conditioning_state")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / LOCK_FILENAME).open("a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    @staticmethod
    def _load(path: Path, schema_version: int) -> dict[str, Any]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CohortError(f"cannot read {path}: {exc}") from exc
        if (
            not isinstance(value, dict)
            or value.get("schema_version") != schema_version
            or value.get("protocol_version") != PROTOCOL_VERSION
        ):
            raise CohortError(f"{path} belongs to another protocol or file version")
        return value

    def exists(self, mouse_id: str) -> bool:
        """Whether this mouse has files; one of the two alone is an error."""
        assignment = self.assignment_path(mouse_id).exists()
        state = self.state_path(mouse_id).exists()
        if assignment != state:
            missing = self.state_path(mouse_id) if assignment else self.assignment_path(mouse_id)
            raise CohortError(f"{missing} is missing; restore it before running mouse {mouse_id}")
        return assignment

    def load(self, mouse_id: str) -> Mouse:
        """Read a mouse without changing anything."""
        if not self.exists(mouse_id):
            raise CohortError(f"mouse {mouse_id} has no files in {self.root}")
        panel = self._load_panel()
        assignment = self._load(self.assignment_path(mouse_id), ASSIGNMENT_SCHEMA_VERSION)
        if assignment.get("mouse_id") != mouse_id:
            raise CohortError(f"{self.assignment_path(mouse_id)} belongs to another mouse")
        images = tuple(assignment.get("images", ()))
        self._check_images(images, panel["image_filenames"])
        if str(assignment.get("global_panel_seed")) != str(panel["panel_seed"]):
            raise CohortError(f"the assignment of mouse {mouse_id} was made for another image panel")
        return Mouse(mouse_id, images, self._load_state(mouse_id), is_new=False)

    def _load_state(self, mouse_id: str) -> dict[str, Any]:
        path = self.state_path(mouse_id)
        state = self._load(path, STATE_SCHEMA_VERSION)
        if state.get("mouse_id") != mouse_id or state.get("current_phase") not in PHASES:
            raise CohortError(f"{path} is not a valid state of mouse {mouse_id}")
        return state

    def _load_panel(self) -> dict[str, Any]:
        panel = self._load(self.panel_path, PANEL_SCHEMA_VERSION)
        names = panel.get("image_filenames", [])
        if len(names) != PANEL_SIZE or len(set(names)) != PANEL_SIZE or "panel_seed" not in panel:
            raise CohortError(f"{self.panel_path} must list {PANEL_SIZE} different images")
        if missing := sorted(set(names) - set(self.images)):
            raise CohortError(f"images of the panel are missing: {', '.join(missing)}")
        return panel

    @staticmethod
    def _check_images(images: tuple[dict[str, Any], ...], panel: list[str]) -> None:
        if sorted(row.get("image_role", "") for row in images) != sorted(ALL_ROLES):
            raise CohortError("the assignment must give each role to exactly one image")
        if {row.get("image_filename") for row in images} != set(panel):
            raise CohortError("the assignment and the image panel list different images")
        for row in images:
            expected = role_metadata(row["image_role"])
            if any(row.get(name) != value for name, value in expected.items()):
                raise CohortError(f"the saved details of role {row['image_role']} do not match it")

    def draft(self, mouse_id: str) -> tuple[Mouse, dict[str, Any], dict[str, Any]]:
        """What a new mouse would get, without writing it: mouse, assignment, and panel."""
        if self.panel_path.exists():
            panel = self._load_panel()
        elif any(self.root.glob("*_exposure_reward_v1_assignment.json")):
            raise CohortError(f"{self.panel_path} is missing although mice were assigned from it")
        elif len(self.images) < PANEL_SIZE:
            raise CohortError(f"need at least {PANEL_SIZE} images, found {len(self.images)}")
        else:
            names = random.Random(PANEL_SEED).sample(list(self.images), PANEL_SIZE)
            panel = {
                "schema_version": PANEL_SCHEMA_VERSION,
                "protocol_version": PROTOCOL_VERSION,
                "panel_seed": PANEL_SEED,
                "image_filenames": sorted(names),
            }
        seed = stable_seed("exposure-reward-role-assignment", ASSIGNMENT_MASTER_SEED, mouse_id)
        names = list(panel["image_filenames"])
        random.Random(seed).shuffle(names)
        images = tuple(
            {
                **role_metadata(role),
                "image_filename": name,
                "image_path": str(self.images[name]),
                "image_id": _image_id(name),
            }
            for role, name in zip(ALL_ROLES, names, strict=True)
        )
        assignment = {
            "schema_version": ASSIGNMENT_SCHEMA_VERSION,
            "protocol_version": PROTOCOL_VERSION,
            "mouse_id": mouse_id,
            "assignment_master_seed": ASSIGNMENT_MASTER_SEED,
            "resolved_assignment_seed": seed,
            "global_panel_seed": int(panel["panel_seed"]),
            "global_panel_path": str(self.panel_path),
            "global_panel_created_with_this_assignment": not self.panel_path.exists(),
            "images": list(images),
        }
        state = {
            "schema_version": STATE_SCHEMA_VERSION,
            "mouse_id": mouse_id,
            "protocol_version": PROTOCOL_VERSION,
            "current_phase": "acquisition",
            "reversal_has_started": False,
            "first_reversal_session_id": None,
            "first_reversal_utc_iso": None,
            "last_completed_session_id": None,
            "last_completed_utc_iso": None,
            "last_completed_phase": None,
            "completed_session_count": 0,
        }
        return Mouse(mouse_id, images, state, is_new=True), assignment, panel

    def create(self, mouse_id: str) -> Mouse:
        """Assign images to a new mouse and save its files."""
        with self._locked():
            if self.exists(mouse_id):
                raise CohortError(f"mouse {mouse_id} already has files in {self.root}")
            mouse, assignment, panel = self.draft(mouse_id)
            if not self.panel_path.exists():
                atomic_write_json(self.panel_path, panel)
            atomic_write_json(self.assignment_path(mouse_id), assignment)
            atomic_write_json(self.state_path(mouse_id), mouse.state)
        return mouse

    def record_completed_session(self, mouse_id: str, phase: str, session_id: str) -> dict[str, Any]:
        """Count a finished session, after keeping a copy of the previous state."""
        with self._locked():
            path = self.state_path(mouse_id)
            state = self._load_state(mouse_id)
            stamp = datetime.now(UTC)
            backup = self.root / "backups" / f"{path.stem}_{stamp:%Y%m%dT%H%M%S%fZ}.json"
            backup.parent.mkdir(exist_ok=True)
            shutil.copy2(path, backup)
            completed = stamp.isoformat().replace("+00:00", "Z")
            if phase == "reversal" and not state.get("reversal_has_started"):
                state.update(
                    reversal_has_started=True,
                    first_reversal_session_id=session_id,
                    first_reversal_utc_iso=completed,
                )
            state.update(
                current_phase=phase,
                last_completed_session_id=session_id,
                last_completed_utc_iso=completed,
                last_completed_phase=phase,
                completed_session_count=int(state.get("completed_session_count", 0)) + 1,
            )
            atomic_write_json(path, state)
        return state

    def states(self) -> tuple[list[dict[str, Any]], list[str]]:
        """Every readable mouse state, latest session first, and the files that are not."""
        states, unreadable = [], []
        for path in sorted(self.root.glob("*_reward_conditioning_state.json")):
            try:
                states.append(self._load(path, STATE_SCHEMA_VERSION))
            except CohortError as exc:
                unreadable.append(str(exc))
        states.sort(key=lambda state: state.get("last_completed_utc_iso") or "", reverse=True)
        return states, unreadable


def _image_id(name: str) -> int | None:
    return next((int(part) for part in reversed(Path(name).stem.split("_")) if part.isdigit()), None)


def choose_phase(mouse: Mouse, requested: str | None, *, allow_rollback: bool = False) -> str:
    """Phases only ever change because the experimenter asks for it."""
    if requested is None or requested == mouse.phase:
        return mouse.phase
    if requested not in PHASES:
        raise CohortError(f"phase must be one of {', '.join(PHASES)}")
    if mouse.is_new:
        raise CohortError("a new mouse must start in acquisition")
    if requested == "acquisition" and not allow_rollback:
        raise CohortError("going back from reversal to acquisition needs --allow-phase-rollback")
    return requested


# Trial order


def make_trials(
    images: Iterable[dict[str, Any]],
    *,
    phase: str,
    seed: int,
    blocks: int = 10,
    iti_min_s: float = 3.0,
    iti_max_s: float = 4.5,
    image_s: float = 1.5,
    reward_delay_s: float = 1.0,
    suction_delay_s: float = 3.5,
) -> list[dict[str, Any]]:
    """Draw a session: 50 trials a block, no image twice in a row, exactly 90% rewarded."""
    if blocks < 1 or blocks % 10:
        raise ValueError("blocks must be a positive multiple of 10, for exactly 90% rewards")
    if not 0 < iti_min_s <= iti_max_s:
        raise ValueError("inter-trial intervals must satisfy 0 < minimum <= maximum")
    if not 0 < reward_delay_s < image_s <= suction_delay_s:
        raise ValueError("the reward must come during the image and suction after it")
    rng = random.Random(seed)
    rewarded_roles = set(REWARDED_ROLES_BY_PHASE[RewardPhase(phase)])
    by_role = {row["image_role"]: row for row in images}
    trials: list[dict[str, Any]] = []
    previous = None
    for block in range(blocks):
        presentations = [
            by_role[role]
            for role in ALL_ROLES
            for _ in range(role_metadata(role)["presentations_per_block"])
        ]
        for within, image in enumerate(_shuffle_without_repeats(presentations, rng, previous)):
            eligible = image["image_role"] in rewarded_roles
            trials.append(
                {
                    **image,
                    "contingency_phase": phase,
                    "current_reward_state": "R" if eligible else "U",
                    "reward_eligible": eligible,
                    "trial_index": len(trials),
                    "trial_number": len(trials) + 1,
                    "block_index": block,
                    "block_number": block + 1,
                    "within_block_index": within,
                    "within_block_number": within + 1,
                    "planned_stim_duration_sec": image_s,
                    "planned_reward_delay_sec": reward_delay_s,
                    "planned_post_reward_stim_sec": image_s - reward_delay_s,
                    "planned_iti_duration_sec": round(rng.uniform(iti_min_s, iti_max_s), 6),
                    "suction_scheduled": eligible,
                    "planned_suction_delay_sec": suction_delay_s,
                    "reward_scheduled": False,
                    "reward_omission_scheduled": False,
                    "rewarded_cue_presentation_ordinal": "",
                }
            )
        previous = trials[-1]["image_filename"]
    _assign_rewards(trials, rewarded_roles, random.Random(stable_seed("reward-schedule", seed, phase)))
    _check_trials(trials, blocks)
    return trials


def _shuffle_without_repeats(
    rows: list[dict[str, Any]], rng: random.Random, previous: str | None
) -> list[dict[str, Any]]:
    for _ in range(1000):
        left: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            left.setdefault(row["image_filename"], []).append(row)
        for same in left.values():
            rng.shuffle(same)
        ordered, last = [], previous
        while left:
            after = sum(map(len, left.values())) - 1
            # Taking `name` must leave an order in which no image has to follow itself.
            candidates = [
                name
                for name in left
                if name != last
                and max(len(same) - (name == other) for other, same in left.items())
                <= math.ceil(after / 2)
            ]
            if not candidates:
                break
            last = rng.choice([name for name in candidates for _ in left[name]])
            ordered.append(left[last].pop())
            if not left[last]:
                del left[last]
        if len(ordered) == len(rows):
            return ordered
    raise CohortError("could not order a block without repeating an image")


def _assign_rewards(
    trials: list[dict[str, Any]], rewarded_roles: set[str], rng: random.Random
) -> None:
    for role in ALL_ROLES:
        if role not in rewarded_roles:
            continue
        shown = [trial for trial in trials if trial["image_role"] == role]
        omitted = _spread_omissions(len(shown), len(shown) // 10, rng)
        for ordinal, trial in enumerate(shown):
            trial["reward_scheduled"] = ordinal not in omitted
            trial["reward_omission_scheduled"] = ordinal in omitted
            trial["rewarded_cue_presentation_ordinal"] = ordinal + 1


def _spread_omissions(shown: int, omissions: int, rng: random.Random) -> set[int]:
    """One omission in each tenth of the presentations, never two in a row."""
    for _ in range(10000):
        chosen = []
        for part in range(omissions):
            start = math.floor(part * shown / omissions)
            stop = max(start + 1, math.floor((part + 1) * shown / omissions))
            chosen.append(rng.randrange(start, min(shown, stop)))
        chosen = sorted(set(chosen))
        if len(chosen) == omissions and all(b - a > 1 for a, b in zip(chosen, chosen[1:])):
            return set(chosen)
    return set(rng.sample(range(shown), omissions))


def _check_trials(trials: list[dict[str, Any]], blocks: int) -> None:
    rewards = sum(trial["reward_scheduled"] for trial in trials)
    omissions = sum(trial["reward_omission_scheduled"] for trial in trials)
    repeated = any(a["image_filename"] == b["image_filename"] for a, b in zip(trials, trials[1:]))
    if (
        len(trials) != blocks * TRIALS_PER_BLOCK
        or rewards * 10 != blocks * 198
        or omissions * 10 != blocks * 22
        or repeated
    ):
        raise CohortError("the trial plan does not have the exact counts this protocol needs")


def summarize_plan(trials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for role in ALL_ROLES:
        shown = [trial for trial in trials if trial["image_role"] == role]
        if not shown:
            continue
        rewards = sum(trial["reward_scheduled"] for trial in shown)
        rows.append(
            {
                "image_role": role,
                "image_filename": shown[0]["image_filename"],
                "exposure_level": shown[0]["exposure_level"],
                "reward_trajectory": shown[0]["reward_trajectory"],
                "n_presentations": len(shown),
                "n_rewards": rewards,
                "n_omissions": sum(trial["reward_omission_scheduled"] for trial in shown),
                "realized_reward_probability": rewards / len(shown),
            }
        )
    return rows
