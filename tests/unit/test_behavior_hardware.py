import os
import signal
import subprocess
import sys
import textwrap
import time
from dataclasses import replace
from pathlib import Path

import pytest

from rpi_vstim.core.config import Config, ConfigError, HardwareConfig
from rpi_vstim.hardware.behavior_worker import (
    BehaviorHardware,
    BehaviorHardwareError,
    worker_setup,
)
from rpi_vstim.hardware.reward import (
    RewardArbiter,
    RewardConfigurationError,
    RewardDurationResolution,
    SimulatedRewardBackend,
)
from rpi_vstim.hardware.suction import SuctionController
from rpi_vstim.hardware.timed_output import TimedOutputError
from rpi_vstim.hardware.ttl import TtlOutput
from rpi_vstim.hardware.water import WaterAccounting, WaterLimitError

FAKE_LGPIO = Path(__file__).parents[1] / "fixtures" / "fake_lgpio"
SOURCE = Path(__file__).parents[2] / "src"
REWARD, SUCTION, TTL = 19, 25, 24


def real_config(tmp_path, **hardware):
    """A profile for the real output path; its durations need no calibration file."""
    values = {
        "backend": "lgpio",
        "reward_active_level": 1,
        "suction_active_level": 1,
        "reward_open_duration_ms": 40.0,
        "suction_duration_ms": 30.0,
        "ttl_pin_bcm": TTL,
        **hardware,
    }
    config = Config()
    config = replace(
        config,
        hardware=replace(config.hardware, **values),
        paths=replace(config.paths, reward_hardware_lock_path=tmp_path / "reward.lock"),
    )
    config.validate()
    return config


@pytest.fixture
def gpio_log(tmp_path, monkeypatch):
    log = tmp_path / "gpio.log"
    log.touch()
    monkeypatch.setenv("FAKE_LGPIO_LOG", str(log))
    # The spawned process copies this path, so it imports the stand-in.
    monkeypatch.syspath_prepend(str(FAKE_LGPIO))
    return log


def changes(log, pin):
    rows = [tuple(map(int, line.split())) for line in log.read_text().splitlines()]
    return [(at, level) for at, row_pin, level in rows if row_pin == pin]


def openings(log, pin):
    """Return (on, off) times, with None for a line that was never switched off."""
    result = []
    for at, level in changes(log, pin):
        if level:
            result.append((at, None))
        elif result and result[-1][1] is None:
            result[-1] = (result[-1][0], at)
    return result


class Session:
    def __init__(self, config, **options):
        self.events = []
        simulate = options.pop("simulate", False)
        self.hardware = BehaviorHardware(
            worker_setup(config, session_id="s", simulate=simulate, **options),
            on_event=self.events.append,
        )

    def __enter__(self):
        self.hardware.start()
        return self

    def __exit__(self, *_exc):
        self.hardware.stop()

    def named(self, name):
        return [event for event in self.events if event["event"] == name]

    def wait_for(self, name, count=1, timeout_s=5.0):
        deadline = time.monotonic() + timeout_s
        while len(self.named(name)) < count and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(self.named(name)) >= count, [event["event"] for event in self.events]
        return self.named(name)


def test_reward_suction_and_ttl_run_at_their_requested_times(tmp_path, gpio_log):
    with Session(real_config(tmp_path), use_ttl=True) as session:
        start = time.monotonic_ns() + 100_000_000
        # Requested out of order on purpose.
        session.hardware.schedule("suction", "s1", deadline_ns=start + 150_000_000, trial_id="1")
        session.hardware.schedule("reward", "r1", deadline_ns=start, trial_id="1")
        session.hardware.schedule("ttl", "t1", deadline_ns=start - 50_000_000, trial_id="1")
        session.wait_for("SUCTION_OFF")
        summary = session.hardware.stop()

    ((reward_on, reward_off),) = openings(gpio_log, REWARD)
    ((suction_on, suction_off),) = openings(gpio_log, SUCTION)
    ((ttl_on, _ttl_off),) = openings(gpio_log, TTL)
    assert ttl_on < reward_on < reward_off < suction_on < suction_off
    assert 0 <= reward_on - start < 10_000_000
    assert 40_000_000 <= reward_off - reward_on < 60_000_000
    assert 0 <= suction_on - (start + 150_000_000) < 10_000_000
    delivered = session.named("REWARD_DELIVERED")[0]
    assert delivered["trial_id"] == "1"
    assert delivered["valve_on_monotonic_ns"] == session.named("REWARD_VALVE_ON")[0]["monotonic_ns"]
    assert summary["outputs_closed"] and not summary["aborted"]
    assert summary["counts"]["reward_done"] == summary["counts"]["suction_done"] == 1
    assert session.hardware.failure is None


def test_a_late_reward_is_never_delivered(tmp_path, gpio_log):
    with Session(real_config(tmp_path)) as session:
        session.hardware.schedule(
            "reward", "late", deadline_ns=time.monotonic_ns() - 50_000_000, max_late_ms=10
        )
        missed = session.wait_for("REWARD_MISSED")
    assert missed[0]["late_ns"] > 10_000_000
    assert openings(gpio_log, REWARD) == []


def test_a_command_id_opens_the_valve_only_once(tmp_path, gpio_log):
    with Session(real_config(tmp_path)) as session:
        session.hardware.schedule("reward", "same")
        session.hardware.schedule("reward", "same")
        session.wait_for("REWARD_DELIVERED")
        session.wait_for("DUPLICATE_COMMAND_IGNORED")
    assert len(openings(gpio_log, REWARD)) == 1


def test_abort_closes_an_open_valve_and_drops_pending_actions(tmp_path, gpio_log):
    config = real_config(tmp_path, reward_open_duration_ms=900.0)
    with Session(config) as session:
        session.hardware.schedule("reward", "open")
        session.hardware.schedule(
            "suction", "later", deadline_ns=time.monotonic_ns() + 60_000_000_000
        )
        session.wait_for("REWARD_VALVE_ON")
        aborted_ns = time.monotonic_ns()
        session.hardware.abort()
        failed = session.wait_for("REWARD_FAILED")[0]
        summary = session.hardware.stop()
    ((_on, off),) = openings(gpio_log, REWARD)
    assert off - aborted_ns < 200_000_000
    assert failed["water_may_have_been_delivered"] and failed["inactive_confirmed"]
    assert [event["command_id"] for event in session.named("COMMAND_CANCELLED")] == ["later"]
    assert openings(gpio_log, SUCTION) == []
    assert summary["aborted"]


def test_stop_finishes_the_open_reward_but_starts_nothing_new(tmp_path, gpio_log):
    config = real_config(tmp_path, reward_open_duration_ms=300.0)
    with Session(config) as session:
        session.hardware.schedule("reward", "open")
        session.wait_for("REWARD_VALVE_ON")
        session.hardware.schedule("suction", "x", deadline_ns=time.monotonic_ns() + 400_000_000)
        session.hardware.stop()
    ((on, off),) = openings(gpio_log, REWARD)
    assert 300_000_000 <= off - on < 340_000_000
    assert openings(gpio_log, SUCTION) == []


@pytest.mark.parametrize("ending", ["os._exit(1)", "os.kill(os.getpid(), 9)"])
def test_valve_closes_when_the_session_process_dies(tmp_path, gpio_log, ending):
    script = tmp_path / "session.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import os, sys, time
            sys.path[:0] = [{str(SOURCE)!r}, {str(FAKE_LGPIO)!r}, {str(Path(__file__).parent)!r}]
            from pathlib import Path
            from test_behavior_hardware import Session, real_config

            if __name__ == "__main__":
                config = real_config(Path({str(tmp_path)!r}), reward_open_duration_ms=1000.0)
                session = Session(config).__enter__()
                session.hardware.schedule("reward", "open")
                session.wait_for("REWARD_VALVE_ON")
                print(session.hardware.pid, time.monotonic_ns(), flush=True)
                {ending}
            """
        )
    )
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=30)
    worker_pid, died_ns = map(int, result.stdout.split())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(worker_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail("the hardware process outlived its session")
    ((_on, off),) = openings(gpio_log, REWARD)
    assert off is not None and off - died_ns < 400_000_000
    # The next session can take the hardware again.
    with Session(real_config(tmp_path)) as session:
        assert session.hardware.ready


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP])
def test_terminal_signals_leave_the_hardware_process_to_the_session(tmp_path, gpio_log, signum):
    with Session(real_config(tmp_path)) as session:
        os.kill(session.hardware.pid, signum)
        session.hardware.schedule("reward", "after")
        session.wait_for("REWARD_DELIVERED")
    assert session.hardware.failure is None


def test_session_notices_a_killed_hardware_process(tmp_path, gpio_log):
    with Session(real_config(tmp_path)) as session:
        os.kill(session.hardware.pid, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while session.hardware.failure is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "stopped unexpectedly" in session.hardware.failure
        with pytest.raises(BehaviorHardwareError):
            for index in range(3):
                session.hardware.schedule("reward", f"r{index}")
                time.sleep(0.05)


def test_a_valve_that_will_not_close_is_reported_and_stops_all_actions(
    tmp_path, gpio_log, monkeypatch
):
    monkeypatch.setenv("FAKE_LGPIO_STUCK", str(REWARD))
    with Session(real_config(tmp_path)) as session:
        session.hardware.schedule("reward", "stuck")
        failed = session.wait_for("REWARD_FAILED")[0]
        session.hardware.schedule("suction", "after")
        time.sleep(0.1)
        summary = session.hardware.stop()
    assert failed["inactive_confirmed"] is False
    assert session.hardware.failure
    assert openings(gpio_log, SUCTION) == []
    assert summary["outputs_closed"] is False


def test_only_one_process_can_own_the_valve(tmp_path, gpio_log):
    config = real_config(tmp_path)
    with Session(config):
        with pytest.raises(BehaviorHardwareError, match="already owned"):
            Session(config).__enter__()


def test_lick_inputs_arrive_as_raw_edges_and_classified_licks(tmp_path, gpio_log, monkeypatch):
    monkeypatch.setenv("FAKE_LGPIO_LICKS", "26@0.05,27@0.15")
    with Session(real_config(tmp_path)) as session:
        licks = session.wait_for("LICK", 2)
        session.wait_for("LICK_RAW_EDGE", 4)
    assert [lick["channel"] for lick in licks] == ["lick_left", "lick_right"]


def test_session_water_limit_covers_task_and_bait(tmp_path):
    config = Config()
    config = replace(config, hardware=replace(config.hardware, max_session_water_ul=12.0))
    with Session(config, simulate=True) as session:
        session.hardware.schedule("bait", "b1")
        session.hardware.schedule("reward", "r1")
        session.wait_for("REWARD_DELIVERED")
        session.hardware.schedule("bait", "b2")
        session.wait_for("BAIT_REJECTED")
        assert session.hardware.failure is None
        session.hardware.schedule("reward", "r2")
        failed = session.wait_for("REWARD_FAILED")[0]
        assert "session water limit" in failed["error"]
        assert not failed["water_may_have_been_delivered"]
        assert "session water limit" in session.hardware.failure
        summary = session.hardware.stop()
    assert summary["water"]["total_delivered_water_ul"] == 10.0


def test_simulation_needs_no_wiring_and_accepts_synthetic_licks():
    config = Config()
    config = replace(
        config,
        hardware=replace(config.hardware, reward_pin_bcm=-1, suction_pin_bcm=-1, lick_pin_bcm=-1),
    )
    with Session(config, simulate=True) as session:
        assert session.hardware.ready["simulated"]
        session.hardware.schedule("lick", "l1", deadline_ns=time.monotonic_ns() + 20_000_000)
        session.hardware.schedule("suction", "s1")
        session.wait_for("LICK_RAW_EDGE", 2)
        session.wait_for("SUCTION_OFF")
        assert len(session.named("LICK")) == 1


def test_real_outputs_refuse_synthetic_licks_and_missing_settings(tmp_path, gpio_log):
    with Session(real_config(tmp_path)) as session:
        session.hardware.schedule("lick", "l1")
        session.wait_for("LICK_FAILED")
    with pytest.raises(BehaviorHardwareError, match="no reward volume"):
        worker_setup(
            real_config(tmp_path, reward_open_duration_ms=None), session_id="s", simulate=False
        )


def test_arbiter_refuses_a_task_reward_above_the_session_limit():
    from rpi_vstim.hardware.reward import RewardController

    hardware = replace(HardwareConfig(), reward_active_level=1)
    backend = SimulatedRewardBackend()
    controller = RewardController(backend, hardware, duration_ms=1)
    arbiter = RewardArbiter(
        controller,
        task_resolution=RewardDurationResolution(1, 5.1),
        accounting=WaterAccounting(max_session_water_ul=3 * 5.1),
    )
    for _ in range(3):
        arbiter.deliver_task()
    with pytest.raises(WaterLimitError, match="session water limit"):
        arbiter.deliver_task()
    assert len(backend.transitions) == 6

    uncalibrated = RewardArbiter(
        controller,
        task_resolution=RewardDurationResolution(1),
        accounting=WaterAccounting(max_session_water_ul=10),
    )
    with pytest.raises(RewardConfigurationError, match="calibrated"):
        uncalibrated.deliver_task()


def test_suction_and_ttl_return_to_idle_when_interrupted():
    hardware = replace(HardwareConfig(), suction_active_level=1, suction_duration_ms=50.0, ttl_pin_bcm=24)
    backend = SimulatedRewardBackend()

    def interrupted(_seconds):
        raise KeyboardInterrupt

    with pytest.raises(TimedOutputError) as caught:
        SuctionController(backend, hardware, sleep=interrupted).pulse()
    assert caught.value.inactive_confirmed
    assert backend.transitions == [("vacuum", 1), ("vacuum", 0)]

    result = TtlOutput(backend, hardware).pulse()
    assert backend.transitions[-2:] == [("ttl", 1), ("ttl", 0)]
    assert result.actual_on_interval_ns >= 5_000_000


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"suction_duration_ms": 5000.0}, "must not exceed"),
        ({"reward_open_duration_ms": 5000.0}, "must not exceed"),
        ({"suction_duration_ms": 0}, "finite and positive"),
        ({"max_session_water_ul": float("nan")}, "finite and positive"),
        ({"ttl_active_level": 0}, "must differ"),
        ({"ttl_pin_bcm": 9}, "IRIG"),
        ({"ttl_pin_bcm": 19}, "unique"),
    ],
)
def test_unsafe_output_settings_are_rejected(values, message):
    config = Config()
    with pytest.raises(ConfigError, match=message):
        replace(config, hardware=replace(config.hardware, **values)).validate()
