"""The keys of a session's terminal, pressed by control commands instead."""

from __future__ import annotations

from collections import deque
from typing import Self

from .controller import ExperimentControl

# The sessions that use this can only open the valve wired as `reward_left`.
_CAPABILITIES = {
    "deliver_bait": "bait_left",
    "begin_task": "begin_task",
    "test_suction": "test_suction",
}


class RemoteKeys:
    """Stand-in for `TerminalKeys` in a session that the monitor controls.

    A session offers the commands it can carry out at that moment, each with the key that
    stands for it, so it runs the same code and the same water checks as in a terminal.
    Only what is offered is advertised. An accepted command withdraws the whole offer until
    the session has read it and offers again, so no drop can be requested twice by accident.
    """

    def __init__(self, control: ExperimentControl) -> None:
        self._control = control
        self._offered: dict[str, str] = {}
        self._pressed: deque[str] = deque()
        control.bind_semantic_actions(
            {name: self._presser(name) for name in _CAPABILITIES}
        )
        self._advertise({})

    def _presser(self, command: str):
        def press(_channel: str | None, _request_id: str) -> None:
            # The control calls this with its lock held.
            if command not in self._offered:
                raise RuntimeError(f"{command} is not available now")
            self._pressed.append(self._offered[command])
            self._advertise({})

        return press

    def _advertise(self, offered: dict[str, str]) -> None:
        self._offered = offered
        self._control.set_capabilities(
            **{capability: name in offered for name, capability in _CAPABILITIES.items()}
        )

    def offer(self, **keys: str | None) -> None:
        """Accept these commands from now on, and no others; None leaves one out."""
        offered = {name: key for name, key in keys.items() if key is not None}
        with self._control.lock:
            if not self._pressed and offered != self._offered:
                self._advertise(offered)

    def poll(self) -> str | None:
        return self._pressed.popleft() if self._pressed else None

    def discard(self) -> None:
        self._pressed.clear()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.offer()
