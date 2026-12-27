import os
import signal
from threading import Thread

import pytest

from rpi_vstim.core.interrupts import SessionInterrupted, defer_session_signals, session_signals

pytestmark = pytest.mark.usefixtures("default_stop_signals")

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


@pytest.mark.parametrize("signum", STOP_SIGNALS)
def test_first_stop_signal_interrupts_and_handlers_are_restored(signum):
    before = [signal.getsignal(item) for item in STOP_SIGNALS]
    with pytest.raises(KeyboardInterrupt) as caught, session_signals():
        os.kill(os.getpid(), signum)
    assert isinstance(caught.value, SessionInterrupted)
    assert caught.value.signal_name == signum.name
    assert [signal.getsignal(item) for item in STOP_SIGNALS] == before


def test_repeated_signals_do_not_interrupt_cleanup(capfd):
    cleaned_up = False
    with session_signals():
        try:
            os.kill(os.getpid(), signal.SIGINT)
        except KeyboardInterrupt:
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGTERM)
            cleaned_up = True
    assert cleaned_up
    assert capfd.readouterr().err.count("Already stopping") == 2


def test_deferred_signals_let_finalization_finish():
    with session_signals():
        defer_session_signals()
        os.kill(os.getpid(), signal.SIGTERM)


def test_ignored_hangup_stays_ignored():
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with session_signals():
            os.kill(os.getpid(), signal.SIGHUP)
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_session_signals_does_nothing_outside_the_main_thread():
    errors = []

    def run():
        try:
            with session_signals():
                defer_session_signals()
        except Exception as exc:  # noqa: BLE001 - reported to the test thread.
            errors.append(exc)

    thread = Thread(target=run)
    thread.start()
    thread.join()
    assert errors == []
