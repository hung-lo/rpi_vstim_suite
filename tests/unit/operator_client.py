"""Launch a session the way rpi_rig_monitor does, and act as its page."""

from __future__ import annotations

import itertools
import json
import socket
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self


class OperatorClient:
    """One launched session: `launch` runs the command with the given arguments.

    It is used as a context manager, and aborts what is still running at the end.
    """

    def __init__(self, launch: Callable[[list[str]], int], *arguments: str) -> None:
        self.exit_code: int | None = None
        self.packets: list[tuple[float, dict[str, Any]]] = []
        self._launch = launch
        self._numbers = itertools.count()
        # Not pytest's folder: its path can be longer than a socket path may be.
        self._folder = tempfile.TemporaryDirectory(prefix="vs-")
        folder = Path(self._folder.name)
        self.socket_path = folder / "c.sock"
        self.state_path = folder / "state.json"
        self._telemetry = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._telemetry.bind(("127.0.0.1", 0))
        self._telemetry.settimeout(0.1)
        self._arguments = [
            *arguments,
            "--operator-control",
            "--control-socket", str(self.socket_path),
            "--session-id", "s",
            "--telemetry-port", str(self._telemetry.getsockname()[1]),
            "--control-state-file", str(self.state_path),
        ]
        self._ended = threading.Event()
        self._session = threading.Thread(target=self._run, daemon=True)
        self._receiver = threading.Thread(target=self._receive, daemon=True)

    def _run(self) -> None:
        self.exit_code = self._launch(self._arguments)

    def _receive(self) -> None:
        while not self._ended.is_set():
            try:
                packet = self._telemetry.recv(65536)
            except TimeoutError:
                continue
            self.packets.append((time.monotonic(), json.loads(packet)))

    def __enter__(self) -> Self:
        self._receiver.start()
        self._session.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        try:
            if self._session.is_alive():
                self.send("abort")
                self._session.join(20)
        except OSError:
            pass
        finally:
            self._ended.set()
            self._receiver.join()
            self._telemetry.close()
            self._folder.cleanup()

    def send(self, command: str, **values: Any) -> dict[str, Any]:
        request = {"schema_version": 1, "command": command, **values}
        if command != "status":
            request["request_id"] = f"request-{next(self._numbers)}"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(self.socket_path))
            client.sendall(json.dumps(request).encode() + b"\n")
            response = b""
            while b"\n" not in response:
                response += client.recv(65536)
        return json.loads(response)

    def order(self, command: str, **values: Any) -> dict[str, Any]:
        """Send a command that must be accepted."""
        response = self.send(command, **values)
        assert response["ok"], response
        return response["status"]

    def refusal(self, command: str, **values: Any) -> str:
        """Send a command that must be refused; returns the reason's code."""
        response = self.send(command, **values)
        assert not response["ok"], response
        return response["error"]["code"]

    def status(self) -> dict[str, Any]:
        return self.send("status")["status"]

    def wait_for(
        self, condition: Callable[[dict[str, Any]], Any], timeout_s: float = 20.0
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        status = None
        while time.monotonic() < deadline:
            try:
                status = self.status()
            except (FileNotFoundError, ConnectionError):
                assert self._session.is_alive() or self._session.ident is None, (
                    f"the session ended with {self.exit_code}; last status {status}"
                )
            else:
                if condition(status):
                    return status
            time.sleep(0.01)
        raise AssertionError(f"waited too long; last status {status}")

    def wait_for_state(self, state: str) -> dict[str, Any]:
        return self.wait_for(lambda status: status["state"] == state)

    def wait_for_offer(self, capability: str) -> dict[str, Any]:
        return self.wait_for(lambda status: status["capabilities"].get(capability))

    def finish(self, timeout_s: float = 30.0) -> int | None:
        """Wait for the command to end; returns its exit code."""
        self._session.join(timeout_s)
        assert not self._session.is_alive(), self.status()
        time.sleep(0.05)
        return self.exit_code

    def saved_state(self) -> dict[str, Any]:
        return json.loads(self.state_path.read_text())


def saved(launch, name):
    return json.loads((launch.root / name).read_text())


def openings(log, pin):
    """How often an output line was switched on."""
    levels = [int(level) for _at, row_pin, level in map(str.split, log.read_text().splitlines())
              if int(row_pin) == pin]
    return sum(now and not before for before, now in zip([0, *levels], levels, strict=False))
