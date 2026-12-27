import shlex
import signal
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from behavior_rig import FAKE_LGPIO, rig
from operator_client import OperatorClient
from PIL import Image

FAKE_KMS_STREAM = Path(__file__).parents[1] / "fixtures" / "fake_kms_stream.py"
FAST_SPOUT = {
    "max_rewards": 3,
    "interval_min_s": 0.6,
    "interval_max_s": 0.6,
    "suction_delay_s": 0.3,
    "start_delay_s": 0.1,
    "bait_mode": "none",
}
FAST_CONDITIONING = {
    "iti_min_s": 0.4,
    "iti_max_s": 0.4,
    "image_s": 0.2,
    "reward_delay_s": 0.1,
    "suction_delay_s": 0.3,
    "pre_gray_s": 0.2,
    "post_gray_s": 0.2,
}


@pytest.fixture
def default_stop_signals():
    """Undo ignored signals, which background shell jobs and `nohup` pass to children."""
    handlers = {
        signal.SIGINT: signal.default_int_handler,
        signal.SIGTERM: signal.SIG_DFL,
        signal.SIGHUP: signal.SIG_DFL,
    }
    previous = {signum: signal.signal(signum, handler) for signum, handler in handlers.items()}
    yield
    for signum, handler in previous.items():
        signal.signal(signum, handler)


@pytest.fixture
def fake_kms(tmp_path):
    """Path of a stand-in for the native display program."""
    binary = tmp_path / "fake_kms"
    binary.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_KMS_STREAM))} "$@"\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)
    return binary


@pytest.fixture
def fake_display_probe(monkeypatch):
    """Report the configured display mode as connected."""
    monkeypatch.setattr(
        "rpi_vstim.display.kms.probe_config",
        lambda config: {
            "stimulus": {
                "connector": config.stimulus_connector,
                "mode": f"{config.width_px}x{config.height_px}",
                "refresh_hz": config.refresh_hz,
            }
        },
    )


@pytest.fixture
def gpio(tmp_path, monkeypatch):
    """Log of the output lines switched through a stand-in for the GPIO library."""
    log = tmp_path / "gpio.log"
    log.touch()
    monkeypatch.setenv("FAKE_LGPIO_LOG", str(log))
    monkeypatch.syspath_prepend(str(FAKE_LGPIO))
    return log


@pytest.fixture
def launch(tmp_path, monkeypatch):
    """Start a fast session of either protocol; settings go to its [protocol] table."""
    from rpi_vstim import behavior_cli
    from rpi_vstim.cli import main
    from rpi_vstim.protocols.reward_conditioning import runner

    assets = tmp_path / "images"
    assets.mkdir()
    for index in range(16):
        Image.new("L", (8, 8), index * 10).save(assets / f"image_{index:04d}.png")
    make = runner.make_trials

    def shortened(*args, **kwargs):
        trials = make(*args, **kwargs)
        # Always two rewards, and an omission, whatever the seed.
        chosen = next(
            trials[start : start + 8]
            for start, trial in enumerate(trials)
            if trial["reward_omission_scheduled"]
            and sum(t["reward_scheduled"] for t in trials[start : start + 8]) == 2
        )
        for index, trial in enumerate(chosen):
            trial.update(trial_index=index, trial_number=index + 1)
        return chosen

    monkeypatch.setattr(runner, "make_trials", shortened)
    monkeypatch.setattr(runner, "FULL_TRIALS", 8)
    monkeypatch.setattr(runner, "_CLEAN_GRAY_S", 0.1)

    def start(protocol, *arguments, water=("--simulate",), hardware=None, **settings):
        config = rig(tmp_path, **{"max_session_water_ul": 1000.0, **(hardware or {})})
        fast = FAST_SPOUT if protocol == "spout-training" else FAST_CONDITIONING
        config = replace(
            config,
            paths=replace(config.paths, asset_root=assets),
            protocol=replace(config.protocol, name=protocol, parameters={**fast, **settings}),
        )
        monkeypatch.setattr(behavior_cli, "load_config", lambda _path: config)
        return OperatorClient(main, protocol, "run", "--mouse-id", "m1", *water, *arguments)

    start.root = tmp_path / "sessions" / "s"
    start.mice = tmp_path / "vstim_reward_assignments"
    start.lock = tmp_path / "reward.lock"
    return start
