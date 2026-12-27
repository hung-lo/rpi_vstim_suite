"""Flips must be reported while the stream runs, because rewards are timed from them."""

import json
import time

import pytest

from rpi_vstim.core.config import DisplayConfig
from rpi_vstim.display.fake import FakeDisplayBackend
from rpi_vstim.display.kms import KmsDisplayBackend
from rpi_vstim.display.native_probe import NativeKmsError, run_native_sequence
from rpi_vstim.display.transport import DisplaySequenceFrame, DisplaySequenceMetadata

WIDTH, HEIGHT = 256, 128
FRAME = bytes(WIDTH * HEIGHT * 2)
DISPLAY = DisplayConfig(width_px=WIDTH, height_px=HEIGHT, refresh_hz=60.0)


def make_frames(count, on_yield=lambda index: None):
    for index in range(count):
        on_yield(index)
        yield DisplaySequenceFrame(
            DisplaySequenceMetadata(index, "gray", "gray", "gray", "off", len(FRAME), index), FRAME
        )


def test_native_flips_arrive_in_order_during_the_stream(fake_kms):
    flips = []
    seen_before_last_frame = []

    def on_yield(index):
        if index == 199:
            seen_before_last_frame.append(len(flips))

    payload = run_native_sequence(
        DISPLAY, make_frames(200, on_yield), binary=fake_kms, on_flip=flips.append
    )
    assert [flip.frame_index for flip in flips] == list(range(200))
    assert seen_before_last_frame[0] > 100
    assert [flip.monotonic_ns for flip in flips] == [
        item["kernel_event_ns"] for item in payload["flip_events"]
    ]


def test_an_error_in_the_flip_handler_ends_the_stream(fake_kms):
    def on_flip(flip):
        if flip.frame_index == 20:
            raise RuntimeError("reward could not be scheduled")

    with pytest.raises(NativeKmsError, match="reward could not be scheduled") as caught:
        run_native_sequence(DISPLAY, make_frames(2_000), binary=fake_kms, on_flip=on_flip)
    assert 20 < caught.value.display_payload["completed_frame_count"] < 200


def test_a_display_program_without_live_flips_is_refused(tmp_path):
    binary = tmp_path / "old_kms_probe"
    binary.write_text(
        "#!/bin/sh\n"
        'for argument in "$@"; do\n'
        '  if [ "$argument" = --flip-fd ]; then echo "unrecognized option" >&2; exit 2; fi\n'
        "done\ncat > /dev/null\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    flips = []
    with pytest.raises(NativeKmsError):
        run_native_sequence(DISPLAY, make_frames(200), binary=binary, on_flip=flips.append)
    assert flips == []


def test_kms_backend_passes_flips_on(fake_kms, fake_display_probe):
    config = DisplayConfig(
        backend="kms",
        ownership="direct",
        stimulus_connector="HDMI-A-2",
        width_px=WIDTH,
        height_px=HEIGHT,
        refresh_hz=60.0,
    )
    display = KmsDisplayBackend(native_binary=fake_kms)
    display.open(config)
    flips = []
    display.present_sequence(make_frames(10), on_flip=flips.append)
    assert len(flips) == 10


def test_paced_fake_display_runs_in_real_time_and_reports_the_same_trace():
    display = FakeDisplayBackend(paced=True)
    display.open(DISPLAY)
    flips = []
    started = time.monotonic()
    payload = display.present_sequence(make_frames(30), on_flip=flips.append)
    assert 0.45 < time.monotonic() - started < 1.0
    intervals = [b.monotonic_ns - a.monotonic_ns for a, b in zip(flips, flips[1:])]
    assert all(interval % round(1e9 / 60) == 0 for interval in intervals)
    assert payload["completed_frame_count"] == len(payload["flip_events"]) == 30
    json.dumps(payload)
