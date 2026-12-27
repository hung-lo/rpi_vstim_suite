import shlex
import signal
import sys
from pathlib import Path

import pytest
from behavior_rig import FAKE_LGPIO

FAKE_KMS_STREAM = Path(__file__).parents[1] / "fixtures" / "fake_kms_stream.py"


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
