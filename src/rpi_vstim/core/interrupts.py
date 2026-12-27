"""Turn stop signals into one KeyboardInterrupt so a session can save its data."""

from __future__ import annotations

import os
import signal
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from threading import current_thread, main_thread

# Ctrl-C, a plain `kill`, and a dropped SSH connection or closed terminal.
_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class SessionInterrupted(KeyboardInterrupt):
    """A stop signal arrived while a session was running."""

    def __init__(self, signal_name: str) -> None:
        super().__init__(signal_name)
        self.signal_name = signal_name


@dataclass
class _SignalState:
    stopping: bool = False


_active: _SignalState | None = None


@contextmanager
def session_signals() -> Iterator[None]:
    """Raise the first stop signal as SessionInterrupted and ignore repeats.

    A second Ctrl-C must not cut off the cleanup that saves the session, and every
    cleanup step has its own deadline. A signal the caller already ignores, such as
    SIGHUP under `nohup`, stays ignored. Python only allows signal handlers in the
    main thread, so this does nothing elsewhere.
    """
    global _active
    if current_thread() is not main_thread():
        yield
        return
    state = _SignalState()

    def handle(signum: int, _frame: object) -> None:
        if state.stopping:
            with suppress(OSError):
                os.write(2, b"Already stopping; saving session data.\n")
            return
        state.stopping = True
        raise SessionInterrupted(signal.Signals(signum).name)

    outer, _active = _active, state
    previous = {}
    try:
        for signum in _STOP_SIGNALS:
            if signal.getsignal(signum) not in (signal.SIG_IGN, None):
                previous[signum] = signal.signal(signum, handle)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        _active = outer


def defer_session_signals() -> None:
    """Let session finalization finish even if a stop signal arrives during it."""
    if _active is not None:
        _active.stopping = True
