"""The water commands of the monitor, with the same limits as the keys of a terminal."""

import json
import time

import pytest

from behavior_rig import events, level_at_end
from operator_client import OperatorClient, openings, saved
from rpi_vstim.control import ExperimentControl, RemoteKeys
from rpi_vstim.telemetry.payloads import TelemetryMessage
from rpi_vstim.telemetry.publisher import InMemoryTelemetryPublisher, SharedTelemetry

pytestmark = pytest.mark.usefixtures("default_stop_signals", "fake_display_probe")

REWARD, SUCTION = 19, 25
DROP_UL = 5.0


@pytest.fixture
def rig_session(launch, gpio, fake_kms, monkeypatch):
    """Start a session with real outputs, which a stand-in for the GPIO library records."""
    monkeypatch.setenv("FAKE_KMS_PERIOD_S", "0.0155")

    def start(protocol, *arguments, **values):
        if protocol == "reward-conditioning":
            arguments = ("--new-mouse", *arguments)
        return launch(
            protocol, *arguments, "--native-binary", str(fake_kms), water=("--experimental",),
            **values,
        )

    return start


def begin(session: OperatorClient):
    session.wait_for_state("READY")
    session.order("start")
    return session.wait_for_offer("begin_task")


def bait(session: OperatorClient, number: int):
    """Give one drop, and wait until it was delivered and the next one may be asked for."""
    session.wait_for_offer("bait_left")
    session.order("deliver_bait", channel="left")
    return session.wait_for(
        lambda status: status["protocol_state"].get("bait_drop_count") == number
        and status["capabilities"]["begin_task"]
    )


def test_manual_bait_and_begin_by_command(rig_session, launch, gpio):
    with rig_session("spout-training", bait_mode="manual") as session:
        ready = session.wait_for_state("READY")
        offered = {name for name, value in ready["capabilities"].items() if value}
        assert offered == {"start", "abort"}
        for command in ({"command": "deliver_bait", "channel": "left"}, {"command": "begin_task"}):
            assert session.refusal(**command) == "unsupported_action"
        status = begin(session)
        assert status["protocol_state"]["phase"] == "BAIT"
        offered = {name for name, value in status["capabilities"].items() if value}
        assert offered == {"stop", "abort", "bait_left", "begin_task"}
        # Only the valve this session uses, and only what this protocol can do.
        assert session.refusal("deliver_bait", channel="right") == "unsupported_action"
        assert session.refusal("test_suction") == "unsupported_action"
        assert openings(gpio, REWARD) == 0
        session.order("deliver_bait", channel="left")
        # The next drop has to wait until this one is delivered and cleared.
        assert session.refusal("deliver_bait", channel="left") == "unsupported_action"
        status = bait(session, 2)
        assert status["protocol_state"]["bait_water_ul"] == 2 * DROP_UL
        session.order("begin_task")
        assert session.refusal("deliver_bait", channel="left") == "unsupported_action"
        assert session.finish() == 0
    metadata = saved(launch, "s_metadata.json")
    assert metadata["bait_reward_count"] == 2 and metadata["training_reward_count"] == 3
    assert openings(gpio, REWARD) == openings(gpio, SUCTION) == 5
    lines = map(json.loads, (launch.root / "events.jsonl").read_text().splitlines())
    actions = [line for line in lines if line["event"] == "OPERATOR_ACTION"]
    assert [line["command"] for line in actions] == ["deliver_bait", "deliver_bait", "begin_task"]
    assert all(line["result"] == "accepted" for line in actions)


@pytest.mark.parametrize(
    ("arguments", "limit"),
    [
        # Three planned drops leave room for one more below the session's own limit.
        ((), {"max_session_water_ul": 4 * DROP_UL + 1}),
        (("--max-bait-water-ul", str(DROP_UL + 1)), None),
    ],
)
def test_bait_stops_at_the_water_limits(rig_session, gpio, arguments, limit):
    with rig_session("spout-training", *arguments, hardware=limit, bait_mode="manual") as session:
        begin(session)
        status = bait(session, 1)
        assert not status["capabilities"]["bait_left"]
        assert session.refusal("deliver_bait", channel="left") == "unsupported_action"
        time.sleep(0.2)
        assert openings(gpio, REWARD) == 1
        session.order("begin_task")
        assert session.finish() == 0
    assert openings(gpio, REWARD) == 4


def test_test_drop_and_test_suction_by_command(rig_session, launch, gpio):
    # The eight trials have two rewards, so there is room for one test drop.
    with rig_session(
        "reward-conditioning", hardware={"max_session_water_ul": 3 * DROP_UL + 1}
    ) as session:
        status = begin(session)
        assert status["protocol_state"]["phase"] == "SETUP"
        offered = {name for name, value in status["capabilities"].items() if value}
        assert offered == {"stop", "abort", "bait_left", "begin_task", "test_suction"}
        assert session.refusal("deliver_bait", channel="right") == "unsupported_action"
        session.order("test_suction")
        session.wait_for_offer("test_suction")
        assert (openings(gpio, SUCTION), openings(gpio, REWARD)) == (1, 0)
        status = bait(session, 1)
        assert openings(gpio, REWARD) == 1
        assert not status["capabilities"]["bait_left"]
        assert session.refusal("deliver_bait", channel="left") == "unsupported_action"
        # Suction needs no water, so it stays available.
        session.order("test_suction")
        session.wait_for_offer("test_suction")
        assert openings(gpio, SUCTION) == 2
        session.order("begin_task")
        assert session.refusal("test_suction") == "unsupported_action"
        status = session.wait_for(lambda now: now["protocol_state"].get("phase") != "SETUP")
        assert status["eta_s"] is not None
        assert session.finish() == 0
    assert saved(launch, "s_metadata.json")["operator_bait_water_ul"] == DROP_UL
    assert saved(launch, "s_session_qc.json")["qc_pass"]
    assert openings(gpio, REWARD) == 3


@pytest.mark.parametrize("end", ["stop", "abort"])
@pytest.mark.parametrize("protocol", ["spout-training", "reward-conditioning"])
def test_waiting_for_the_operator_can_be_ended(rig_session, launch, gpio, protocol, end):
    waits = {"bait_mode": "manual"} if protocol == "spout-training" else {}
    with rig_session(protocol, **waits) as session:
        begin(session)
        bait(session, 1)
        session.order(end)
        assert session.finish() == (0 if end == "stop" else 130)
    assert openings(gpio, REWARD) == 1
    assert level_at_end(gpio, REWARD) == level_at_end(gpio, SUCTION) == 0
    assert saved(launch, "final_status.json")["status"] == (
        "COMPLETE" if end == "stop" else "INTERRUPTED"
    )


def test_automatic_bait_offers_no_commands_and_stops_between_drops(rig_session, launch, gpio):
    with rig_session(
        "spout-training", bait_mode="auto", bait_drops=20, bait_interval_s=0.5
    ) as session:
        session.wait_for_state("READY")
        session.order("start")
        status = session.wait_for(lambda now: now["protocol_state"].get("bait_drop_count"))
        offered = {name for name, value in status["capabilities"].items() if value}
        assert offered == {"stop", "abort"}
        session.order("stop")
        assert session.finish() == 0
    assert openings(gpio, REWARD) == openings(gpio, SUCTION) <= 2
    result = type("Result", (), {"session_root": launch.root})
    assert events(result, "SESSION_STOPPED")
    assert events(result, "OPERATOR_COMMAND")[-1]["command"] == "stop"


# The parts these sessions are built from


def running_control():
    control = ExperimentControl(session_id="s", protocol="p", run=lambda c: c.finished.wait(5))
    keys = RemoteKeys(control)
    control.mark_ready()
    return control, keys


def order(control, number, command, **values):
    return control.handle_request({"request_id": str(number), "command": command, **values})


def test_an_accepted_command_withdraws_the_offer_until_the_session_has_read_it():
    control, keys = running_control()
    keys.offer(begin_task="s", deliver_bait="\n", test_suction=None)
    assert order(control, 1, "begin_task")["error"]["code"] == "invalid_state"
    order(control, 2, "start")
    first = order(control, 3, "deliver_bait", channel="left")
    assert first["ok"] and not first["status"]["capabilities"]["begin_task"]
    # A repeated request gets the same answer, without a second drop.
    assert order(control, 3, "deliver_bait", channel="left") == first
    keys.offer(begin_task="s", deliver_bait="\n")
    assert order(control, 4, "deliver_bait", channel="left")["error"]["code"] == "unsupported_action"
    assert (keys.poll(), keys.poll()) == ("\n", None)
    keys.offer(begin_task="s")
    capabilities = control.status()["capabilities"]
    assert capabilities["begin_task"] and not capabilities["bait_left"]
    order(control, 5, "abort")
    assert not control.status()["capabilities"]["begin_task"]


def test_only_sessions_that_wait_for_the_operator_list_these_capabilities():
    control = ExperimentControl(session_id="s", protocol="p", run=lambda _control: None)
    assert not {"begin_task", "test_suction"} & set(control.status()["capabilities"])
    RemoteKeys(control)
    assert control.status()["capabilities"]["begin_task"] is False


def test_shared_telemetry_numbers_all_packets_in_one_row():
    sink = InMemoryTelemetryPublisher()
    shared = SharedTelemetry(sink)
    for number in (7, 7, 1):
        shared.publish(TelemetryMessage("lifecycle", "s", "p", "RUNNING", sequence_number=number))
    shared.close()
    assert [packet["sequence_number"] for packet in sink.messages] == [0, 1, 2]
