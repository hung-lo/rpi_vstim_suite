"""Single-key input from the operator's terminal, without waiting for Enter."""

from __future__ import annotations

import os
import select
import sys
import termios
import tty
from typing import Any, Self


class TerminalKeys:
    """Read keys while a session runs, and always restore the terminal afterwards.

    Without a terminal (a service, a pipe, a background job) `available` is false and
    `poll` returns nothing. Ctrl-C keeps working as usual.
    """

    def __init__(self, stream: Any = None) -> None:
        self._stream = sys.stdin if stream is None else stream
        self._settings: list[Any] | None = None
        self._fd = -1

    @property
    def available(self) -> bool:
        try:
            if self._stream is None or not self._stream.isatty():
                return False
            # Changing the terminal from a background job would suspend the session.
            return os.tcgetpgrp(self._stream.fileno()) == os.getpgrp()
        except (OSError, ValueError):
            return False

    def __enter__(self) -> Self:
        if self.available:
            self._fd = self._stream.fileno()
            self._settings = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._settings is not None:
            settings, self._settings = self._settings, None
            termios.tcsetattr(self._fd, termios.TCSADRAIN, settings)

    def offer(self, **_keys: str | None) -> None:
        """Only for sessions controlled by the monitor; a terminal can always be typed in."""

    def poll(self) -> str | None:
        """Return one pressed key, or None."""
        if self._settings is None:
            return None
        try:
            if select.select([self._fd], [], [], 0)[0]:
                return os.read(self._fd, 1).decode(errors="ignore") or None
        except OSError:
            return None
        return None

    def discard(self) -> None:
        """Forget keys pressed before the operator was asked for one."""
        while self.poll() is not None:
            pass
