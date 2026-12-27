"""Water sessions that the monitor launches, starts, and ends."""

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from behavior_rig import ROOT, level_at_end
from operator_client import OperatorClient, openings, saved
from rpi_vstim import behavior_cli
from rpi_vstim.cli import build_parser, main
from rpi_vstim.hardware.ownership import RewardHardwareOwnership
from rpi_vstim.protocols import behavior
from rpi_vstim.protocols.reward_conditioning import runner

pytestmark = pytest.mark.usefixtures("default_stop_signals", "fake_display_probe")

PROTOCOLS = ("spout-training", "reward-conditioning")


# The command line


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize(
    "option",
    [
        ("--control-socket", "x"), ("--control-state-file", "x"),
        ("--operator-session-metadata", "x"), ("--telemetry-port", "5005"),
    ],
)
def test_operator_options_need_operator_control(tmp_path, capsys, protocol, option):
    arguments = [protocol, "run", "--mouse-id", "m1", "--simulate", *option]
    assert main([*arguments, "--output-root", str(tmp_path / "out")]) == 2
    assert "require --operator-control" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def sidecar(tmp_path, protocol, **parameters):
    path = tmp_path / "launch.json"
    path.write_text(json.dumps({
        "schema_version": 1, "session_id": "s", "protocol_id": protocol.replace("-", "_"),
        "engine_protocol_id": protocol, "preset_id": "simulation", "subject_id": "m1",
        "profile": None, "parameters": parameters, "parameter_overrides": parameters,
    }))
    path.chmod(0o600)
    return str(path)


def test_the_launch_record_must_match_the_session(launch, tmp_path):
    record = sidecar(tmp_path, "spout-training", max_rewards=2, bait_drops=5)
    arguments = ("--operator-session-metadata", record, "--max-rewards", "2")
    with launch("spout-training", *arguments, "--bait-drops", "4") as session:
        assert session.finish() == 2
        assert session.saved_state()["state"] == "ERROR"
        assert "do not match" in session.saved_state()["error_summary"]
    assert not launch.root.exists()
    with launch("spout-training", *arguments, "--bait-drops", "5") as session:
        session.wait_for_state("READY")
        session.order("start")
        assert session.finish() == 0
    configuration = saved(launch, "provenance.json")["monitor_session_configuration"]
    assert configuration["parameters"] == {"max_rewards": 2, "bait_drops": 5}


# From READY to the end


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_session_waits_for_the_start_and_runs_to_its_end(launch, protocol):
    with launch(protocol, "--start-immediately" if protocol == PROTOCOLS[1] else "--no-bait",
                "--json") as session:
        ready = session.wait_for_state("READY")
        assert ready["capabilities"]["start"] and ready["capabilities"]["abort"]
        assert not ready["capabilities"]["stop"]
        assert not launch.root.exists() and not launch.mice.exists()
        time.sleep(0.3)
        assert session.status()["state"] == "READY"
        assert session.order("start")["state"] == "RUNNING"
        assert session.finish() == 0
        final = session.saved_state()
    assert (final["state"], final["reason"]) == ("COMPLETE", "natural_completion")
    assert final["session_output_path"] == str(launch.root)
    assert saved(launch, "final_status.json")["status"] == "COMPLETE"
    assert saved(launch, "s_session_qc.json")["qc_pass"]
    assert "stopped_early_by_operator" not in saved(launch, "s_metadata.json")
    assert saved(launch, "operator_control.json")["start"]["request_id"] == "request-0"


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_stop_finishes_the_drop_and_keeps_the_session(
    launch, gpio, fake_kms, monkeypatch, protocol
):
    monkeypatch.setenv("FAKE_KMS_PERIOD_S", "0.0155")
    conditioning = protocol == "reward-conditioning"
    arguments = ("--new-mouse", "--start-immediately") if conditioning else ("--no-bait",)
    with launch(
        protocol, *arguments, "--native-binary", str(fake_kms), water=("--experimental",),
        # A long enough gray: the small test images are sent to the display well ahead.
        **({"iti_min_s": 1.2, "iti_max_s": 1.2} if conditioning
           else {"max_rewards": 50, "interval_max_s": 0.7}),
    ) as session:
        session.wait_for_state("READY")
        assert not launch.mice.exists() and gpio.read_text() == ""
        session.order("start")
        session.wait_for(lambda _status: openings(gpio, 19))
        assert session.order("stop")["state"] == "FINISHING"
        assert session.refusal("abort") == "invalid_state"
        assert session.finish() == 0
        final = session.saved_state()
    assert (final["state"], final["reason"]) == ("COMPLETE", "operator_stop")
    # Every drop was cleared by suction before the end.
    assert openings(gpio, 19) == 1 and openings(gpio, 25) >= 1
    assert level_at_end(gpio, 19) == level_at_end(gpio, 25) == 0
    assert saved(launch, "s_metadata.json")["stopped_early_by_operator"] is True
    quality = saved(launch, "s_session_qc.json")
    assert not quality["qc_pass"]
    assert "the session ran to its end" in quality["qc_fail_reasons"]
    if conditioning:
        state = json.loads(next(launch.mice.rglob("*state*.json")).read_text())
        assert state["completed_session_count"] == 0


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_abort_closes_the_valves_and_saves_what_there_is(
    launch, gpio, fake_kms, monkeypatch, protocol
):
    monkeypatch.setenv("FAKE_KMS_PERIOD_S", "0.0155")
    arguments = ("--no-bait",) if protocol == PROTOCOLS[0] else ("--new-mouse", "--start-immediately")
    with launch(
        protocol, *arguments, "--native-binary", str(fake_kms), water=("--experimental",)
    ) as session:
        session.wait_for_state("READY")
        session.order("start")
        session.wait_for(lambda _status: openings(gpio, 19))
        asked = time.monotonic()
        session.order("abort")
        assert session.finish() == 130
        assert time.monotonic() - asked < 10
        assert session.saved_state()["state"] == "ABORTED"
    assert level_at_end(gpio, 19) == level_at_end(gpio, 25) == 0
    assert saved(launch, "final_status.json")["status"] == "INTERRUPTED"
    assert (launch.root / "s_event_log.csv").exists()


# Preparation


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_abort_during_preparation_leaves_nothing_behind(launch, gpio, monkeypatch, protocol):
    released = threading.Event()
    real = behavior.prepare_session_output_root

    def slow(path):
        assert released.wait(20)
        return real(path)

    monkeypatch.setattr(behavior, "prepare_session_output_root", slow)
    arguments = () if protocol == PROTOCOLS[0] else ("--new-mouse", "--start-immediately")
    with launch(protocol, *arguments, water=("--experimental",)) as session:
        session.wait_for_state("PREPARING")
        assert session.refusal("start") == "invalid_state"
        assert session.order("abort")["state"] == "ABORTED"
        released.set()
        assert session.finish() == 130
        assert session.saved_state()["reason"] == "operator_abort_before_start"
    assert not launch.root.exists() and not launch.mice.exists()
    assert gpio.read_text() == ""


def test_abort_ends_the_loading_of_the_pictures(launch, monkeypatch):
    loaded = []

    def slow(_self, name):
        loaded.append(name)
        time.sleep(0.3)
        return type("Metadata", (), {"sha256": ""})

    monkeypatch.setattr(runner.AssetResolver, "metadata", slow)
    with launch("reward-conditioning", "--start-immediately") as session:
        session.wait_for(lambda _status: loaded)
        session.order("abort")
        assert session.finish() == 130
    assert len(loaded) <= 2


@pytest.mark.parametrize("problem", ["busy valve", "used session", "no calibration"])
def test_what_would_stop_the_start_is_reported_before_ready(launch, gpio, problem):
    hardware = {"reward_target_ul": None} if problem == "no calibration" else None
    if problem == "used session":
        launch.root.mkdir(parents=True)
    ownership = RewardHardwareOwnership(launch.lock)
    if problem == "busy valve":
        ownership.__enter__()
    try:
        with launch("spout-training", water=("--experimental",), hardware=hardware) as session:
            assert session.finish() == 2
            state = session.saved_state()
    finally:
        if problem == "busy valve":
            ownership.__exit__(None, None, None)
    assert state["state"] == "ERROR" and state["ready_at_utc"] is None
    assert state["error_summary"]
    assert gpio.read_text() == ""


# Status packets


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_status_packets_are_regular_and_never_look_like_a_drop_or_trial(launch, protocol):
    wait = {"bait_mode": "manual"} if protocol == PROTOCOLS[0] else {}
    with launch(protocol, **wait) as session:
        session.wait_for_state("READY")
        time.sleep(1.2)
        session.order("start")
        session.wait_for_offer("begin_task")
        time.sleep(1.5)
        session.order("begin_task")
        assert session.finish() == 0
        times = [at for at, _packet in session.packets]
        packets = [packet for _at, packet in session.packets]
    assert max(after - before for before, after in zip(times, times[1:], strict=False)) < 2.0
    assert [packet["sequence_number"] for packet in packets] == list(range(len(packets)))
    finished = [packet for packet in packets if packet["type"] == "trial_complete"]
    others = [packet for packet in packets if packet["type"] != "trial_complete"]
    assert [packet["trial_id"] for packet in finished] == [
        str(number + 1) for number in range(3 if protocol == PROTOCOLS[0] else 8)
    ]
    assert all(packet.get("trial_id") is None for packet in others)
    seen = [packet["lifecycle"] for packet in others]
    waiting = "BAIT" if protocol == PROTOCOLS[0] else "SETUP"
    assert seen.count("READY") >= 2 and seen.count(waiting) >= 2
    assert seen.index("READY") < seen.index(waiting)
    # Only the end has a status, so nothing before it can be taken for the end.
    for packet in others:
        status = (packet.get("protocol_state") or {}).get("status")
        assert status in (None, "COMPLETE")
        assert status is None or packet["lifecycle"] not in {"READY", waiting}
    assert others[-1]["lifecycle"] == "COMPLETE"
    assert others[-1]["protocol_state"]["status"] == "COMPLETE"


def test_a_failed_preparation_is_reported(launch):
    with launch("spout-training", max_rewards=1000) as session:
        assert session.finish() == 2
        last = session.packets[-1][1]
    assert last["lifecycle"] == "ERROR"
    assert last["protocol_state"]["status"] == "FAILED"


# As the monitor's own process


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("end", ["stop", "abort"])
def test_the_command_runs_without_a_terminal(tmp_path, protocol, end):
    def run(arguments):
        return subprocess.run(
            [sys.executable, "-m", "rpi_vstim", *arguments], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, start_new_session=True, check=False, timeout=60,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        ).returncode

    waits = ("--bait-mode", "manual") if protocol == PROTOCOLS[0] else ()
    with OperatorClient(
        run, protocol, "run", "--mouse-id", "m1", "--simulate", *waits,
        "--output-root", str(tmp_path / "out"),
    ) as session:
        session.wait_for_state("READY")
        session.order("start")
        session.wait_for_offer("begin_task")
        session.order(end)
        assert session.finish() == (0 if end == "stop" else 130)
    status = json.loads((tmp_path / "out" / "s" / "final_status.json").read_text())
    assert status["status"] == ("COMPLETE" if end == "stop" else "INTERRUPTED")


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_the_monitor_entries_fit_the_command_line(protocol):
    entry = json.loads((ROOT / "config/monitor" / f"{protocol.replace('-', '_')}.json").read_text())
    assert (entry["protocol_id"], entry["engine_protocol_id"]) == (
        protocol.replace("-", "_"), protocol,
    )
    recorded = behavior_cli._SUPERVISOR_PARAMETERS[protocol]
    for preset in entry["presets"]:
        arguments = [*preset["arguments"], "--mouse-id", "m1"]
        for parameter in entry["parameters"]:
            arguments += [parameter["cli_flag"], str(parameter["default"])]
        args = build_parser().parse_args(arguments)
        assert args.command == protocol and args.operator_control
        assert args.simulate != args.experimental
        for parameter in entry["parameters"]:
            assert getattr(args, recorded[parameter["name"]]) == parameter["default"]
        # Today's monitor has no command to leave a phase that waits for the operator.
        if protocol == "spout-training":
            assert args.bait_mode in ("auto", "none")
        else:
            assert args.start_immediately
