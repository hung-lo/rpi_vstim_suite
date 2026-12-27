"""Interrupted and failed display streams must keep the trace of what was shown."""

import json
import os
import signal
import time
from dataclasses import replace
from threading import Timer

import pytest
from PIL import Image

from rpi_vstim.core import clock_check
from rpi_vstim.core.config import Config, DisplayConfig
from rpi_vstim.core.natural_image_demo import run_natural_image_demo
from rpi_vstim.display import native_probe
from rpi_vstim.display.native_probe import NativeKmsError, run_native_sequence
from rpi_vstim.display.transport import DisplaySequenceFrame, DisplaySequenceMetadata

pytestmark = pytest.mark.usefixtures("default_stop_signals")

# As on a real display, one frame fills the pipe, so only a frame or two is ever in flight.
WIDTH, HEIGHT = 256, 128
FRAME = bytes(WIDTH * HEIGHT * 2)
DISPLAY = DisplayConfig(width_px=WIDTH, height_px=HEIGHT, refresh_hz=60.0)


def make_frames(count, *, delay_s=0.0, fail_at=None):
    for index in range(count):
        if index == fail_at:
            raise RuntimeError("asset disappeared")
        time.sleep(delay_s)
        yield DisplaySequenceFrame(
            DisplaySequenceMetadata(index, "gray", "gray", "gray", "off", len(FRAME), index), FRAME
        )


def send_signal_after(seconds, signum=signal.SIGINT):
    timer = Timer(seconds, os.kill, (os.getpid(), signum))
    timer.start()
    return timer


# The slow producer leaves the writer waiting on an empty queue when the signal lands.
@pytest.mark.parametrize("delay_s", [0.0, 0.05])
def test_interrupt_keeps_the_trace_of_shown_frames(fake_kms, monkeypatch, delay_s):
    monkeypatch.setenv("FAKE_KMS_STOP_AT", f"20:{int(signal.SIGINT)}")
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt) as caught:
        run_native_sequence(DISPLAY, make_frames(2_000, delay_s=delay_s), binary=fake_kms)
    assert time.monotonic() - started < 8.0
    payload = caught.value.display_payload
    assert payload["aborted"] is True
    assert payload["completed_frame_count"] > 0
    assert payload["completed_frame_count"] == payload["producer_frame_count"]
    assert [item["frame_index"] for item in payload["flip_events"]] == list(
        range(payload["completed_frame_count"])
    )
    assert payload["process_group"] != os.getpgrp()


def test_hung_native_process_is_killed_after_an_interrupt(tmp_path, monkeypatch):
    binary = tmp_path / "hung_kms"
    binary.write_text("#!/bin/sh\ntrap '' INT\nwhile :; do sleep 0.1; done\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setattr(
        native_probe,
        "_STREAM_STOP_STEPS",
        ((None, 0.2), (signal.SIGINT, 0.2), (signal.SIGKILL, 2.0)),
    )
    timer = send_signal_after(0.5)
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt) as caught:
        run_native_sequence(DISPLAY, make_frames(2_000), binary=binary)
    timer.join()
    assert time.monotonic() - started < 6.0
    assert caught.value.display_payload is None


def test_producer_failure_keeps_the_trace(fake_kms):
    with pytest.raises(NativeKmsError, match="asset disappeared") as caught:
        run_native_sequence(DISPLAY, make_frames(100, fail_at=20), binary=fake_kms)
    assert caught.value.display_payload["completed_frame_count"] == 20
    assert caught.value.display_payload["aborted"] is True


def test_native_failure_keeps_the_trace(fake_kms, monkeypatch):
    monkeypatch.setenv("FAKE_KMS_FAIL_AT", "20")
    with pytest.raises(NativeKmsError) as caught:
        run_native_sequence(DISPLAY, make_frames(2_000), binary=fake_kms)
    assert caught.value.display_payload["completed_frame_count"] == 20
    assert caught.value.display_payload["aborted"] is True


def demo_config(tmp_path):
    asset_root = tmp_path / "assets"
    asset_root.mkdir()
    for index in range(4):
        Image.new("RGB", (WIDTH, HEIGHT), (30 * index, 100, 180)).save(
            asset_root / f"natimg_center_{index:04d}.png"
        )
    config = Config()
    return replace(
        config,
        paths=replace(config.paths, asset_root=asset_root, output_root=tmp_path / "sessions"),
        display=replace(
            config.display,
            backend="kms",
            ownership="lease",
            stimulus_connector="HDMI-A-2",
            width_px=WIDTH,
            height_px=HEIGHT,
            refresh_hz=60.0,
            preview_connector="HDMI-A-1",
        ),
        photodiode=replace(config.photodiode, size_px=1),
        protocol=replace(
            config.protocol,
            name="natural-images",
            parameters={
                "image_count": 4,
                "image_duration_s": 0.5,
                "iti_frames": (30,),
                "initial_gray_frames": 10,
                # Longer than the test, so a signal always lands during the stimulus.
                "final_gray_frames": 2_000,
            },
        ),
    )


def read_events(result):
    lines = (result.session_root / "events.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_stop_signal_finalizes_the_session_with_onsets(
    tmp_path, fake_kms, fake_display_probe, monkeypatch, signum
):
    # Frame 25 is inside the first image.
    monkeypatch.setenv("FAKE_KMS_STOP_AT", f"25:{int(signum)}")
    result = run_natural_image_demo(
        demo_config(tmp_path), mouse_id="m", session_id="stopped", native_binary=fake_kms
    )
    assert result.status == "INTERRUPTED"
    records = read_events(result)
    names = [record["event"] for record in records]
    assert names.count("IMAGE_ONSET") >= 1
    assert names.count("GRAY_ONSET") >= 1
    assert "SESSION_END" in names
    interrupted = next(item for item in records if item["event"] == "SESSION_INTERRUPTED")
    assert interrupted["reason"] == signum.name
    # Only frames the display reported may have an onset.
    shown = result.display_payload["completed_frame_count"]
    onsets = [item for item in records if item["event"] in {"IMAGE_ONSET", "GRAY_ONSET"}]
    assert all(item["logical_frame_index"] < shown for item in onsets)
    assert {item["timing_source"] for item in onsets} == {"drm_kernel_vblank_monotonic"}
    final = json.loads((result.session_root / "final_status.json").read_text(encoding="utf-8"))
    assert final["status"] == "INTERRUPTED"
    display = json.loads(
        (result.session_root / "display_results.jsonl").read_text(encoding="utf-8")
    )
    assert display["aborted"] is True
    assert display["completed_frame_count"] == shown


def test_a_warning_after_a_dropped_connection_does_not_stop_saving(
    tmp_path, fake_kms, fake_display_probe, monkeypatch
):
    class LostTerminal:
        def write(self, _text):
            raise OSError(5, "Input/output error")

        flush = write

    running = iter([True, False])
    monkeypatch.setattr(clock_check, "chrony_state", lambda: {"synchronized": True})
    monkeypatch.setattr(
        clock_check,
        "irig_state",
        lambda: {"running": next(running), "running_since_monotonic_ns": 1},
    )
    monkeypatch.setattr("sys.stderr", LostTerminal())
    monkeypatch.setenv("FAKE_KMS_STOP_AT", f"25:{int(signal.SIGHUP)}")
    result = run_natural_image_demo(
        demo_config(tmp_path), mouse_id="m", session_id="dropped", native_binary=fake_kms
    )
    assert result.status == "INTERRUPTED"
    *_, check, end = read_events(result)
    assert (check["event"], end["event"]) == ("CLOCK_CHECK", "SESSION_END")
    assert "no time code" in check["warnings"][0]
    final = json.loads((result.session_root / "final_status.json").read_text(encoding="utf-8"))
    assert final["status"] == "INTERRUPTED"


@pytest.mark.parametrize(
    ("fail_at", "onsets", "offsets", "truncated"), [(25, 1, 0, 1), (65, 1, 1, 0)]
)
def test_display_failure_records_only_what_was_shown(
    tmp_path, fake_kms, fake_display_probe, monkeypatch, fail_at, onsets, offsets, truncated
):
    # Gray for 10 frames, then 30-frame images separated by 30 gray frames: frame 25 is
    # inside the first image, and frame 65 is inside the gray that follows it.
    monkeypatch.setenv("FAKE_KMS_FAIL_AT", str(fail_at))
    result = run_natural_image_demo(
        demo_config(tmp_path), mouse_id="m", session_id="failed", native_binary=fake_kms
    )
    assert result.status == "FAILED"
    names = [record["event"] for record in read_events(result)]
    assert names.count("IMAGE_ONSET") == onsets
    assert names.count("IMAGE_OFFSET") == offsets
    assert names.count("STIMULUS_TRUNCATED") == truncated
