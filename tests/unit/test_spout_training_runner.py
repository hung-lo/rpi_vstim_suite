"""Spout-training sessions, from the command line to the saved files."""

import json
import os
import signal
import sys
from dataclasses import replace

import pytest

from behavior_rig import ROOT, events, level_at_end, operator_terminal, rig, rows
from rpi_vstim.behavior_cli import RIG_PROFILE
from rpi_vstim.cli import main
from rpi_vstim.core.config import ConfigError, load_config
from rpi_vstim.core.session import inspect_session
from rpi_vstim.protocols.behavior import RunOptions, settings_from_config, water_problems
from rpi_vstim.protocols.reward_conditioning.runner import ConditioningSettings
from rpi_vstim.protocols.spout_training import SpoutTrainingSettings
from rpi_vstim.protocols.spout_training.runner import run_spout_training

pytestmark = pytest.mark.usefixtures("default_stop_signals", "fake_display_probe")

FAST = SpoutTrainingSettings(
    max_rewards=3,
    interval_min_s=0.6,
    interval_max_s=0.6,
    criterion_window=2,
    criterion_min_rewards=2,
    criterion_fraction=1.0,
    suction_delay_s=0.3,
    bait_mode="none",
    simulate_retrieval=False,
)


def test_simulated_training_stops_when_the_mouse_has_learned(tmp_path):
    settings = replace(FAST, max_rewards=8, simulate_retrieval=True)
    result = run_spout_training(
        rig(tmp_path), settings, RunOptions("s", 1, simulate=True), say=lambda _text: None
    )
    assert result.ok, result.error
    assert result.report["qc_pass"] and result.report["training_passed"]
    rewards = rows(result, "reward_summary.csv")
    # The synthetic mouse licks from the third drop on; two in a row are enough.
    assert [row["retrieval_success"] for row in rewards] == ["False", "False", "True", "True"]
    assert result.report["total_delivered_water_ul"] == 20.0
    for before, after in zip(rewards, rewards[1:], strict=False):
        gap = int(after["reward_on_monotonic_ns"]) - int(before["reward_on_monotonic_ns"])
        assert gap >= 600_000_000
    for row in rewards:
        delay = int(row["suction_on_monotonic_ns"]) - int(row["reward_on_monotonic_ns"])
        assert 300_000_000 <= delay < 400_000_000
    assert len(rows(result, "lick_events.csv")) == 2
    names = [row["event_type"] for row in rows(result, "event_log.csv")]
    assert names.count("reward_valve_on") == names.count("suction_on") == 4
    trace = json.loads((result.session_root / "kms_timing_trace.json").read_text())
    assert trace["completed_frame_count"] == len(trace["flip_events"]) > 60
    inspected = inspect_session(result.session_root)
    assert not inspected["incomplete"] and inspected["clock_warnings"] == []
    assert len(events(result, "CLOCK_CHECK")) == 1


def test_automatic_bait_is_kept_out_of_the_training_score(tmp_path):
    settings = replace(FAST, bait_mode="auto", bait_drops=2, bait_interval_s=0.5, settle_s=0.1)
    result = run_spout_training(
        rig(tmp_path), settings, RunOptions("s", 1, simulate=True), say=lambda _text: None
    )
    assert result.ok and result.report["qc_pass"], result.error
    assert result.report["training_reward_count"] == 3
    metadata = json.loads((result.session_root / "s_metadata.json").read_text())
    assert metadata["bait_reward_count"] == 2
    assert metadata["task_reward_water_ul"] == 15.0
    assert metadata["total_delivered_water_ul"] == 25.0
    assert len(rows(result, "reward_summary.csv")) == 3


def real_run(tmp_path, fake_kms, settings=FAST, **options):
    return run_spout_training(
        rig(tmp_path),
        settings,
        RunOptions("s", 1, experimental=True, native_binary=fake_kms, **options),
        say=lambda _text: None,
    )


def test_real_outputs_and_display_program_run_together(tmp_path, gpio, fake_kms, monkeypatch):
    # One lick on the reward spout shortly after each drop, seen from the lick inputs.
    monkeypatch.setenv("FAKE_LGPIO_LICKS", ",".join(f"26@{0.1 * step:.1f}" for step in range(4, 60)))
    result = real_run(tmp_path, fake_kms)
    assert result.ok, result.error
    assert result.report["qc_pass"] and result.report["training_passed"]
    assert len(events(result, "REWARD_VALVE_ON")) == result.report["training_reward_count"] == 2
    status = json.loads((result.session_root / "final_status.json").read_text())
    assert status["status"] == "COMPLETE"
    assert level_at_end(gpio, 19) == level_at_end(gpio, 25) == 0


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_stop_signal_closes_the_valves_and_keeps_the_data(
    tmp_path, gpio, fake_kms, monkeypatch, stop
):
    monkeypatch.setenv("FAKE_KMS_STOP_AT", f"200:{int(stop)}")
    result = real_run(tmp_path, fake_kms, replace(FAST, max_rewards=20))
    assert result.status == "INTERRUPTED"
    assert level_at_end(gpio, 19) == level_at_end(gpio, 25) == 0
    assert events(result, "SESSION_INTERRUPTED")[0]["reason"] == stop.name
    assert rows(result, "event_log.csv")
    trace = json.loads((result.session_root / "kms_timing_trace.json").read_text())
    assert trace["completed_frame_count"] >= 200
    assert signal.getsignal(stop) in (signal.SIG_DFL, signal.default_int_handler)


@pytest.mark.parametrize("fault", ["FAKE_KMS_FAIL_AT", "FAKE_KMS_HIDE_FLIP"])
def test_a_display_failure_ends_the_session_safely(tmp_path, gpio, fake_kms, monkeypatch, fault):
    # A hidden first flip means the runner cannot know when its picture appeared.
    monkeypatch.setenv(fault, "0" if fault.endswith("FLIP") else "150")
    result = real_run(tmp_path, fake_kms, replace(FAST, max_rewards=20))
    assert result.status == "FAILED"
    assert "display" in result.error
    assert level_at_end(gpio, 19) == level_at_end(gpio, 25) == 0
    assert rows(result, "event_log.csv")


def test_a_stuck_valve_line_is_reported_as_a_failure(tmp_path, gpio, fake_kms, monkeypatch):
    monkeypatch.setenv("FAKE_LGPIO_STUCK", "19")
    result = real_run(tmp_path, fake_kms)
    assert result.status == "FAILED"
    assert result.error


def test_real_water_needs_every_safeguard(tmp_path):
    config = rig(tmp_path, reward_target_ul=None, max_session_water_ul=None)
    problems = water_problems(config, RunOptions("s", 1), 0.0)
    assert any("--experimental" in text for text in problems)
    assert any("reward_target_ul" in text for text in problems)
    assert any("max_session_water_ul" in text for text in problems)
    with pytest.raises(ConfigError, match="real water is not allowed yet"):
        run_spout_training(config, FAST, RunOptions("s", 1, experimental=True))
    assert not (tmp_path / "sessions").exists()


def test_a_plan_above_the_water_limit_never_starts(tmp_path, gpio, fake_kms):
    with pytest.raises(ConfigError, match="above max_session_water_ul"):
        real_run(tmp_path, fake_kms, replace(FAST, max_rewards=60))
    assert gpio.read_text() == ""
    assert not (tmp_path / "sessions").exists()


def test_intervals_must_leave_time_for_suction(tmp_path):
    settings = replace(FAST, interval_min_s=0.35, interval_max_s=0.5)
    with pytest.raises(ConfigError, match="interval_min_s must be at least"):
        run_spout_training(rig(tmp_path), settings, RunOptions("s", 1, simulate=True))
    assert not (tmp_path / "sessions").exists()


def test_the_shipped_profile_refuses_real_water(tmp_path, capsys):
    hardware = load_config(RIG_PROFILE).hardware
    assert hardware.reward_target_ul is None and hardware.max_session_water_ul is None
    arguments = ["spout-training", "run", "--mouse-id", "m1", "--bait-mode", "none"]
    arguments += ["--output-root", str(tmp_path / "out")]
    assert main([*arguments, "--experimental"]) == 2
    assert "real water is not allowed yet" in capsys.readouterr().err
    assert main(arguments) == 2
    assert "--experimental was not given" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_manual_bait_uses_keys_and_restores_the_terminal(tmp_path):
    with operator_terminal(
        tmp_path, "spout-training", "run", "--mouse-id", "m1", "--simulate",
        "--max-rewards", "1", "--session-id", "keys",
    ) as (press, read_until):
        read_until(b"Manual bait")
        press(b"\n")
        read_until(b"Bait 1: licked NO")
        press(b"s")
        read_until(b"terminal restored: True")
    metadata = json.loads((tmp_path / "out" / "keys" / "keys_metadata.json").read_text())
    assert metadata["bait_reward_count"] == 1 and metadata["training_reward_count"] == 1


def test_manual_bait_without_a_terminal_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdin", open(os.devnull))  # noqa: SIM115
    with pytest.raises(ConfigError, match="interactive terminal"):
        run_spout_training(
            rig(tmp_path), replace(FAST, bait_mode="manual"), RunOptions("s", 1, simulate=True)
        )


@pytest.mark.parametrize(
    ("protocol", "kind"),
    [("spout-training", SpoutTrainingSettings), ("reward-conditioning", ConditioningSettings)],
)
def test_example_settings_are_the_defaults(protocol, kind):
    path = ROOT / "config/protocols" / f"{protocol.replace('-', '_')}.example.toml"
    config = load_config(path)
    assert config.protocol.parameters
    settings = settings_from_config(kind, config, protocol, mouse_id="m1")
    assert settings == kind(mouse_id="m1", refresh_hz=config.display.refresh_hz)
