"""Reward-conditioning sessions: mouse files, trial order, timing, and saved results."""

import csv
import hashlib
import json
import signal
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from behavior_rig import events, level_at_end, operator_terminal, rig, rows
from PIL import Image

from rpi_vstim.camera import CameraWorkerStatus
from rpi_vstim.cli import main
from rpi_vstim.core.camera import CameraState
from rpi_vstim.core.config import ConfigError
from rpi_vstim.protocols.behavior import RunOptions
from rpi_vstim.protocols.reward_conditioning import runner
from rpi_vstim.protocols.reward_conditioning.cohort import (
    CohortError,
    CohortStore,
    choose_phase,
    make_trials,
)
from rpi_vstim.protocols.reward_conditioning.runner import (
    ConditioningSettings,
    run_reward_conditioning,
)

pytestmark = pytest.mark.usefixtures("default_stop_signals", "fake_display_probe")

FAST = ConditioningSettings(
    mouse_id="m1",
    seed=5,
    iti_min_s=0.6,
    iti_max_s=0.7,
    image_s=0.2,
    reward_delay_s=0.1,
    suction_delay_s=0.3,
    pre_gray_s=0.2,
    post_gray_s=0.2,
    start_immediately=True,
)


# Mouse files and trial order


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def test_files_and_trials_are_those_of_the_older_rigs(tmp_path):
    # Digests of what reward_conditioning_protocol.py of the older rigs gives for this input.
    images = [Path(f"/images/natural_image_{index:04d}.png") for index in range(100)]
    store = CohortStore(tmp_path, images)
    mouse = store.create("TEST_MOUSE")
    assignment = json.loads(store.assignment_path("TEST_MOUSE").read_text())
    assert assignment.pop("global_panel_path") == str(store.panel_path)
    assert digest(assignment) == "5a6e6151bdbf2353affbece2c73997b8f795aee7e30d26e0d3a88c02558763b7"
    panel = json.loads(store.panel_path.read_text())
    assert digest(panel) == "ff8c3e49a043b990bd1fcd9a47f0db659aa772fbcb568f9b99cc1e32a4f6f9ae"
    for phase, expected in {
        "acquisition": "42c9236d1fb1dcef7d9ba3be04f04ae9a7c53dd72bdb2f2c712e6a64a59948b6",
        "reversal": "66f354e3a829cbc7c6e055e1be10eed3ba99ea28fdd6a63fb891041f3316002d",
    }.items():
        assert digest(make_trials(mouse.images, phase=phase, seed=12345)) == expected


@pytest.mark.parametrize("phase", ["acquisition", "reversal"])
@pytest.mark.parametrize("seed", range(5))
def test_a_session_has_exact_counts(tmp_path, phase, seed):
    store = CohortStore(tmp_path, [Path(f"i_{index}.png") for index in range(14)])
    trials = make_trials(store.draft("m")[0].images, phase=phase, seed=seed)
    assert len(trials) == 500
    assert sum(trial["reward_scheduled"] for trial in trials) == 198
    assert sum(trial["reward_omission_scheduled"] for trial in trials) == 22
    assert all(a["image_filename"] != b["image_filename"] for a, b in zip(trials, trials[1:]))
    per_role = Counter(trial["image_role"] for trial in trials if trial["block_number"] == 3)
    assert sorted(per_role.values()) == [1] * 6 + [3] * 4 + [8] * 4


@pytest.fixture
def store(tmp_path):
    return CohortStore(tmp_path / "mice", [Path(f"i_{index}.png") for index in range(20)])


def test_phase_changes_only_on_request(store):
    mouse = store.create("m1")
    with pytest.raises(CohortError, match="must start in acquisition"):
        choose_phase(replace(mouse, is_new=True), "reversal")
    mouse = store.load("m1")
    assert choose_phase(mouse, None) == "acquisition"
    assert choose_phase(mouse, "reversal") == "reversal"
    store.record_completed_session("m1", "acquisition", "s1")
    state = store.record_completed_session("m1", "reversal", "s2")
    assert state["completed_session_count"] == 2
    assert state["first_reversal_session_id"] == state["last_completed_session_id"] == "s2"
    mouse = store.load("m1")
    assert choose_phase(mouse, None) == "reversal"
    with pytest.raises(CohortError, match="--allow-phase-rollback"):
        choose_phase(mouse, "acquisition")
    assert choose_phase(mouse, "acquisition", allow_rollback=True) == "acquisition"
    # Each update keeps the state it replaced.
    backups = sorted((store.root / "backups").iterdir())
    assert [json.loads(path.read_text())["completed_session_count"] for path in backups] == [0, 1]


def test_incomplete_or_foreign_files_are_never_replaced(store):
    store.create("m1")
    with pytest.raises(CohortError, match="already has files"):
        store.create("m1")
    state = store.state_path("m1").read_text()
    store.state_path("m1").unlink()
    with pytest.raises(CohortError, match="is missing; restore it"):
        store.load("m1")
    store.state_path("m1").write_text(state.replace('"schema_version": 1', '"schema_version": 9'))
    with pytest.raises(CohortError, match="another protocol or file version"):
        store.load("m1")
    store.state_path("m1").write_text(state)
    store.panel_path.unlink()
    with pytest.raises(CohortError):
        store.load("m1")
    with pytest.raises(CohortError, match="missing although mice were assigned"):
        store.create("m2")
    with pytest.raises(CohortError, match="mouse ID"):
        store.state_path("../m1")


# Sessions


@pytest.fixture
def conditioning(tmp_path):
    """Run short sessions on small images; returns the runner and the mouse files."""
    assets = tmp_path / "images"
    assets.mkdir()
    for index in range(16):
        Image.new("L", (8, 8), index * 10).save(assets / f"image_{index:04d}.png")
    config = rig(tmp_path, max_session_water_ul=1000.0)
    config = replace(config, paths=replace(config.paths, asset_root=assets))
    messages = []

    def run(settings=FAST, **options):
        options = {"session_id": "s", "seed": settings.seed, **options}
        return run_reward_conditioning(
            config,
            settings,
            RunOptions(**options),
            cohort_root=tmp_path / "mice",
            say=lambda text: run.say(text),
        )

    run.say = messages.append
    run.store = CohortStore(tmp_path / "mice", assets.glob("*.png"))
    run.messages = messages
    return run


@pytest.fixture
def short_protocol(monkeypatch):
    """Make eight trials a full session, with a reward, an omission, and unrewarded images."""
    make = runner.make_trials

    def shortened(*args, **kwargs):
        trials = make(*args, **kwargs)
        first = next(t for t in trials if t["reward_omission_scheduled"])["trial_index"]
        chosen = trials[first : first + 8]
        assert any(trial["reward_scheduled"] for trial in chosen)
        for index, trial in enumerate(chosen):
            trial.update(trial_index=index, trial_number=index + 1)
        return chosen

    monkeypatch.setattr(runner, "make_trials", shortened)
    monkeypatch.setattr(runner, "FULL_TRIALS", 8)
    monkeypatch.setattr(runner, "_CLEAN_GRAY_S", 0.1)


@pytest.fixture
def real_time_kms(fake_kms, monkeypatch):
    monkeypatch.setenv("FAKE_KMS_PERIOD_S", "0.0155")
    return fake_kms


@pytest.mark.usefixtures("short_protocol")
def test_a_real_session_times_water_from_the_image_and_counts_for_the_mouse(
    conditioning, gpio, real_time_kms
):
    settings = replace(FAST, new_mouse=True)
    result = conditioning(settings, experimental=True, native_binary=real_time_kms)
    assert result.ok, result.error
    assert result.report["qc_pass"], (result.session_root / "s_session_qc.json").read_text()

    trials = rows(result, "trial_summary.csv")
    shown = {event["trial_id"]: event["monotonic_ns"] for event in events(result, "IMAGE_ON")}
    opened = {event["trial_id"]: event["monotonic_ns"] for event in events(result, "REWARD_VALVE_ON")}
    cleared = {event["trial_id"]: event["monotonic_ns"] for event in events(result, "SUCTION_ON")}
    assert len(trials) == len(shown) == 8
    assert opened.keys() == {t["trial_number"] for t in trials if t["reward_scheduled"] == "True"}
    # Suction also follows the omitted rewards, so that it does not reveal them.
    assert cleared.keys() == {t["trial_number"] for t in trials if t["reward_eligible"] == "True"}
    assert len(cleared) > len(opened)
    for number, at_ns in opened.items():
        assert 100_000_000 <= at_ns - shown[number] < 150_000_000
    for number, at_ns in cleared.items():
        assert 300_000_000 <= at_ns - shown[number] < 350_000_000
    # The onset times are the display's own flip times.
    trace = json.loads((result.session_root / "kms_timing_trace.json").read_text())
    first_on = next(flip for flip in trace["flip_events"] if flip["photodiode_state"] == "on")
    assert first_on["kernel_event_ns"] == shown["1"]

    state = conditioning.store.load("m1").state
    assert state["completed_session_count"] == 1
    assert state["last_completed_session_id"] == "s"
    assert level_at_end(gpio, 19) == level_at_end(gpio, 25) == 0

    # The next session continues with the same mouse files.
    again = conditioning(
        replace(FAST, phase="reversal"), session_id="s2", experimental=True,
        native_binary=real_time_kms,
    )
    assert again.ok and again.report["contingency_phase"] == "reversal", again.error
    assert conditioning.store.load("m1").state["first_reversal_session_id"] == "s2"


@pytest.mark.usefixtures("short_protocol")
def test_an_interrupted_session_is_saved_but_does_not_count(
    conditioning, gpio, real_time_kms, monkeypatch
):
    monkeypatch.setenv("FAKE_KMS_STOP_AT", f"120:{int(signal.SIGINT)}")
    result = conditioning(
        replace(FAST, new_mouse=True), experimental=True, native_binary=real_time_kms
    )
    assert result.status == "INTERRUPTED"
    trials = rows(result, "trial_summary.csv")
    assert len(trials) == 8
    assert trials[0]["trial_completed"] == "True" and trials[-1]["trial_executed"] == "False"
    summary = json.loads((result.session_root / "s_behavior_summary.json").read_text())
    assert summary["partial"] and summary["reversal_readiness_candidate"] is None
    assert conditioning.store.load("m1").state["completed_session_count"] == 0
    assert "does not count for mouse m1" in conditioning.messages[-1]
    assert level_at_end(gpio, 19) == level_at_end(gpio, 25) == 0


@pytest.mark.usefixtures("short_protocol", "gpio")
def test_a_lost_terminal_does_not_cost_the_mouse_its_session(conditioning, real_time_kms):
    def lost(_text):
        raise OSError(5, "Input/output error")

    conditioning.say = lost
    result = conditioning(
        replace(FAST, new_mouse=True), experimental=True, native_binary=real_time_kms
    )
    assert result.ok, result.error
    assert result.report["qc_pass"]
    assert conditioning.store.load("m1").state["completed_session_count"] == 1


class Cameras:
    """Stand-in for the camera supervisor."""

    fail_after_polls = None
    final = CameraState.COMPLETED

    def __init__(self, specs, **_options):
        self.specs = specs
        self.polls = 0

    def _statuses(self, state):
        return [
            CameraWorkerStatus(spec.camera_id, spec.role, "id", "fake", True, state=state)
            for spec in self.specs
        ]

    def start(self, _root):
        pass

    def manifest(self):
        return [status.as_dict() for status in self._statuses(CameraState.RECORDING)]

    def poll(self):
        self.polls += 1
        failed = self.fail_after_polls is not None and self.polls > self.fail_after_polls
        return self._statuses(CameraState.FAILED if failed else CameraState.RECORDING)

    def stop(self, *, scientific_interval_monotonic_ns, coverage_timing_source):
        self.interval = scientific_interval_monotonic_ns
        return self._statuses(self.final)


@pytest.mark.usefixtures("short_protocol")
@pytest.mark.parametrize("fault", [None, "during", "after"])
def test_cameras_run_with_the_session(conditioning, gpio, real_time_kms, monkeypatch, fault):
    monkeypatch.setattr(
        "rpi_vstim.camera.session.resolve_session_cameras",
        lambda *_args: ((SimpleNamespace(camera_id="a", role="camera_0"),), [["rpicam-vid"]]),
    )
    supervisor = type(
        "Faulty",
        (Cameras,),
        {
            "fail_after_polls": 4 if fault == "during" else None,
            "final": CameraState.FAILED if fault else CameraState.COMPLETED,
        },
    )
    result = conditioning(
        replace(FAST, new_mouse=True), experimental=True, native_binary=real_time_kms,
        use_cameras=True, camera_options={"supervisor_factory": supervisor},
    )
    assert result.status == ("FAILED" if fault else "COMPLETE"), result.error
    # A recording that fails at the very end does not undo what the animal has learned.
    counted = conditioning.store.load("m1").state["completed_session_count"]
    assert counted == (0 if fault == "during" else 1)
    if fault == "during":
        assert "required camera failed" in result.error
        assert len(events(result, "IMAGE_ON")) < 8
    summary = json.loads((result.session_root / "behavior_session_summary.json").read_text())
    assert summary["cameras"][0]["camera_id"] == "a"
    assert level_at_end(gpio, 19) == level_at_end(gpio, 25) == 0


@pytest.mark.usefixtures("short_protocol")
def test_an_unreported_image_onset_ends_the_session_without_a_guess(
    conditioning, gpio, real_time_kms, monkeypatch
):
    # 12 gray frames come before the first image.
    monkeypatch.setenv("FAKE_KMS_HIDE_FLIP", "12")
    result = conditioning(
        replace(FAST, new_mouse=True), experimental=True, native_binary=real_time_kms
    )
    assert result.status == "FAILED"
    assert "did not report when image-1 appeared" in result.error
    assert events(result, "REWARD_VALVE_ON") == []
    assert conditioning.store.load("m1").state["completed_session_count"] == 0


@pytest.mark.usefixtures("short_protocol")
def test_a_dry_run_scores_licks_and_leaves_no_mouse_files(conditioning):
    result = conditioning(replace(FAST, simulate_licks=False), simulate=True)
    assert result.ok and result.report["qc_pass"], result.error
    assert not conditioning.store.root.exists()
    assert result.report["reversal_readiness_candidate"] is False
    with (result.session_root / "s_image_assignment.csv").open(newline="") as handle:
        assert len(list(csv.DictReader(handle))) == 14


def test_a_shortened_dry_run_is_not_a_full_session(conditioning):
    settings = replace(
        ConditioningSettings("m1", seed=5, start_immediately=True),
        trial_limit=1, pre_gray_s=0.0, post_gray_s=0.0, simulate_licks=True,
    )
    result = conditioning(settings, simulate=True)
    assert result.ok, result.error
    assert not result.report["qc_pass"]
    assert result.report["reversal_readiness_candidate"] is None


def test_a_mouse_without_files_needs_a_decision(conditioning, gpio):
    with pytest.raises(CohortError, match="--new-mouse"):
        conditioning(experimental=True)
    with pytest.raises(ConfigError, match="leave 0.75 s of gray"):
        conditioning(replace(FAST, new_mouse=True), experimental=True)
    for only_dry in ({"trial_limit": 3}, {"simulate_licks": True}, {"blocks": 20}):
        with pytest.raises(ConfigError):
            conditioning(replace(FAST, new_mouse=True, **only_dry), experimental=True)
    assert not conditioning.store.root.exists()
    assert gpio.read_text() == ""


def test_the_operator_starts_the_session_by_key(tmp_path):
    with operator_terminal(
        tmp_path, "reward-conditioning", "run", "--mouse-id", "m1", "--simulate", "--trials", "1",
        "--pre-background-min", "0", "--post-background-min", "0", "--session-id", "keys",
    ) as (press, read_until):
        read_until(b"Gray screen is on")
        press(b"r")
        read_until(b"Test drop 1 delivered")
        press(b"v")
        read_until(b"Test suction done")
        press(b"\n")
        read_until(b"COMPLETE")
        read_until(b"terminal restored: True")
    metadata = json.loads((tmp_path / "out" / "keys" / "keys_metadata.json").read_text())
    assert metadata["operator_bait_water_ul"] == 5.0


def test_inspect_lists_the_mice(tmp_path, store, capsys):
    store.create("m1")
    store.create("m2")
    store.record_completed_session("m2", "acquisition", "s1")
    arguments = ["reward-conditioning", "inspect", "--cohort-dir", str(store.root)]
    assert main(arguments) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("m2: acquisition, 1 completed session(s)")
    assert lines[1] == "m1: acquisition, 0 completed session(s), last never"
    assert main([*arguments, "--mouse-id", "m9"]) == 1
