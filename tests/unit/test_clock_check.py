"""The comparison of a session's UTC times with the clock that also times the IRIG signal."""

import json
from pathlib import Path

import pytest

from rpi_vstim.core import clock_check
from rpi_vstim.core.clock_check import ClockCheck, chrony_state, irig_state
from rpi_vstim.core.timestamps import clock_pair
from rpi_vstim.core.unified_events import SessionClock

TRACKING = """\
Reference ID    : C0A80001 (192.168.0.1)
Stratum         : 2
Ref time (UTC)  : Fri Oct 16 21:19:09 2026
System time     : 0.000005660 seconds {direction} of NTP time
Last offset     : -0.000001204 seconds
Root dispersion : 0.000312000 seconds
Leap status     : {leap}
"""


def answers(leap="Normal", direction="fast", active="active", load="loaded", since_us=1):
    """Stand-in for `chronyc` and `systemctl`."""

    def command(program, *_args):
        if program == "chronyc":
            return TRACKING.format(leap=leap, direction=direction)
        assert program == "systemctl"
        return (
            f"LoadState={load}\nActiveState={active}\n"
            f"ActiveEnterTimestampMonotonic={since_us}\n"
        )

    return command


@pytest.fixture
def checker(tmp_path, monkeypatch):
    def make(command, *, simulated=False, utc_shift_ns=0):
        monkeypatch.setattr(
            clock_check, "chrony_state", lambda: chrony_state(command)
        )
        monkeypatch.setattr(clock_check, "irig_state", lambda: irig_state(command))
        utc_ns, monotonic_ns = clock_pair()
        said = []
        clock = SessionClock("s", utc_ns + utc_shift_ns, monotonic_ns)
        return ClockCheck(clock, tmp_path, simulated=simulated, say=said.append), said

    return make


def finish(check):
    events = []
    check.finish(lambda name, **fields: events.append({"event": name, **fields}))
    (event,) = events
    return event


def test_the_two_clocks_are_read_together():
    first, second = clock_pair(), clock_pair()
    assert abs((second[0] - first[0]) - (second[1] - first[1])) < 1_000_000


def test_a_good_session_has_no_warnings(checker, tmp_path):
    check, said = checker(answers())
    check.start()
    assert (check.label("irig"), check.label("chrony")) == ("running", "synchronized")
    # Saved at the start, so that a session which crashes has it.
    assert set(json.loads((tmp_path / "clock_status.json").read_text())) >= {"start", "warnings"}
    event = finish(check)
    assert event["event"] == "CLOCK_CHECK"
    assert abs(event["utc_error_ns"]) < 1_000_000
    assert event["clock_synchronized"] is event["irig_running"] is True
    status = json.loads((tmp_path / "clock_status.json").read_text())
    assert status["end"]["chrony"] == {
        "synchronized": True,
        "stratum": 2,
        "system_clock_ahead_s": 0.00000566,
        "root_dispersion_s": 0.000312,
    }
    assert status["warnings"] == said == []


def test_a_clock_jump_is_reported(checker):
    check, said = checker(answers())
    check.start()
    check.clock = SessionClock(
        "s", check.clock.reference_utc_ns - 250_000_000, check.clock.reference_monotonic_ns
    )
    event = finish(check)
    assert event["utc_error_ns"] == pytest.approx(-250_000_000, abs=1_000_000)
    assert len(said) == 1 and "jumped" in said[0] and "-250." in said[0]
    assert event["warnings"] == check.warnings


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (answers(leap="Not synchronised"), "not synchronized"),
        (answers(active="failed"), "no time code"),
        (answers(active="inactive", load="not-found"), "no time code"),
        (answers(since_us=10**15), "restarted during the session"),
    ],
)
def test_each_problem_is_said_once(checker, command, expected):
    check, said = checker(command)
    check.start()
    finish(check)
    assert len(said) == 1 and expected in said[0]


def test_missing_programs_are_unknown_not_fine(checker):
    check, said = checker(lambda *_args: "")
    check.start()
    assert (check.label("irig"), check.label("chrony")) == ("unknown", "unknown")
    event = finish(check)
    assert event["clock_synchronized"] is event["irig_running"] is None
    assert len(said) == 2


def test_a_simulation_asks_nothing_and_stays_quiet(checker, tmp_path):
    def forbidden(*_args):
        raise AssertionError("a simulation must not look at the real services")

    check, said = checker(forbidden, simulated=True)
    check.start()
    assert check.label("irig") == "simulated"
    assert finish(check)["irig_running"] is None
    assert said == []
    assert json.loads((tmp_path / "clock_status.json").read_text())["simulated"] is True


def test_a_slow_clock_has_a_negative_offset():
    assert chrony_state(answers(direction="slow"))["system_clock_ahead_s"] == -0.00000566


def test_a_status_file_that_cannot_be_saved_does_not_stop_the_session(checker, tmp_path):
    check, said = checker(answers())
    check.path = tmp_path / "missing" / "file" / "clock_status.json"
    (tmp_path / "missing").write_text("not a folder")
    check.start()
    finish(check)
    assert all("was not saved" in text for text in said) and said


def test_a_lost_terminal_or_event_log_does_not_stop_the_session(checker, tmp_path):
    def lost(*_args, **_fields):
        raise OSError(5, "Input/output error")

    check, _said = checker(answers(active="failed"))
    check = ClockCheck(check.clock, tmp_path, simulated=False, say=lost)
    check.start()
    check.finish(lost)
    status = json.loads((tmp_path / "clock_status.json").read_text())
    assert "no time code" in status["warnings"][0]


@pytest.mark.skipif(not Path("/run/systemd/system").is_dir(), reason="needs systemd")
def test_the_real_service_manager_is_understood(monkeypatch):
    monkeypatch.setattr(clock_check, "IRIG_SERVICE", "no-such-service")
    state = irig_state()
    assert (state["installed"], state["running"]) == (False, False)
    monkeypatch.setattr(clock_check, "IRIG_SERVICE", "systemd-journald")
    state = irig_state()
    assert (state["installed"], state["running"]) == (True, True)
    assert 0 < state["running_since_monotonic_ns"] < clock_pair()[1]
