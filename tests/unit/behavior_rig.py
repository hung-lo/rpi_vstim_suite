"""A rig profile and readers shared by the tests of sessions that deliver water."""

import csv
import fcntl
import json
import os
import pty
import subprocess
import sys
import termios
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from rpi_vstim.core.config import Config

ROOT = Path(__file__).parents[2]
FAKE_LGPIO = ROOT / "tests" / "fixtures" / "fake_lgpio"
CALIBRATION = ROOT / "calibrations" / "reward" / "example_single_continuous_open.json"


def rig(tmp_path, **hardware):
    """A complete real-output profile with a small screen and the synthetic calibration."""
    config = Config()
    values = {
        "backend": "lgpio",
        "reward_active_level": 1,
        "suction_active_level": 1,
        "reward_target_ul": 5.0,
        "reward_calibration_profile": CALIBRATION,
        "suction_duration_ms": 20.0,
        "max_session_water_ul": 100.0,
        **hardware,
    }
    return replace(
        config,
        display=replace(
            config.display,
            backend="kms",
            ownership="lease",
            stimulus_connector="HDMI-A-2",
            width_px=64,
            height_px=32,
            calibration_id="test",
        ),
        hardware=replace(config.hardware, **values),
        paths=replace(
            config.paths,
            output_root=tmp_path / "sessions",
            reward_hardware_lock_path=tmp_path / "reward.lock",
        ),
    )


def rows(result, suffix):
    root = result.session_root
    with (root / f"{root.name}_{suffix}").open(newline="") as handle:
        return list(csv.DictReader(handle))


def events(result, name):
    lines = (result.session_root / "events.jsonl").read_text().splitlines()
    return [event for event in map(json.loads, lines) if event["event"] == name]


def level_at_end(log, pin):
    levels = [int(level) for _at, row_pin, level in map(str.split, log.read_text().splitlines())
              if int(row_pin) == pin]
    return levels[-1] if levels else 0


_PROGRAM = """
import termios
from rpi_vstim.cli import main
if __name__ == "__main__":
    # Not every bit: macOS itself sets a harmless one when a terminal is switched back.
    keys = termios.ECHO | termios.ICANON | termios.ISIG
    before = termios.tcgetattr(0)[3] & keys
    status = main()
    print("terminal restored:", termios.tcgetattr(0)[3] & keys == before)
    raise SystemExit(status)
"""


@contextmanager
def operator_terminal(tmp_path, *arguments):
    """Run a command in a terminal of its own; yields how to press keys and await output."""
    program = tmp_path / "program.py"
    program.write_text(_PROGRAM)
    controller, terminal = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, str(program), *arguments, "--output-root", str(tmp_path / "out")],
        stdin=terminal, stdout=terminal, stderr=terminal, start_new_session=True,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
    )
    output = b""

    def read_until(text):
        nonlocal output
        deadline = time.monotonic() + 30
        while text not in output:
            assert time.monotonic() < deadline, output
            output += os.read(controller, 4096)

    try:
        yield lambda keys: os.write(controller, keys), read_until
        process.wait(timeout=10)
    finally:
        process.kill()
        process.wait()
        os.close(controller)
        os.close(terminal)
