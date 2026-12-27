"""Messages to the operator."""

from __future__ import annotations

import sys
from collections.abc import Callable
from contextlib import suppress


def operator_messages(say: Callable[[str], None] | None = None) -> Callable[[str], None]:
    """`say`, or printing to stderr, that never fails.

    After a dropped SSH connection the terminal is gone, and that is just when a session
    must be saved.
    """

    def safe(text: str) -> None:
        with suppress(OSError, ValueError):
            if say is not None:
                say(text)
            else:
                print(text, file=sys.stderr, flush=True)

    return safe
