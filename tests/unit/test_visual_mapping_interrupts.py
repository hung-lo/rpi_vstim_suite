"""Gratings and retinotopy sessions that stop early must keep what was shown."""

# ruff: noqa: E402 - the project imports below need the optional packages checked first.
import csv
import json
import signal
import time
from dataclasses import replace

import pytest

pytest.importorskip("numpy", reason="visual protocol rendering requires the [visual] extra")

from rpi_vstim.camera.supervisor import CameraWorkerStatus
from rpi_vstim.core.camera import CameraState
from rpi_vstim.core.config import CameraDeviceConfig, Config
from rpi_vstim.protocols.drifting_gratings import DriftingGratingSettings
from rpi_vstim.protocols.drifting_gratings.cache import build_cache as build_grating_cache
from rpi_vstim.protocols.retinotopy import RetinotopySettings
from rpi_vstim.protocols.retinotopy.cache import build_cache as build_retinotopy_cache
from rpi_vstim.protocols.visual_mapping import runner
from rpi_vstim.protocols.visual_mapping.runner import run_visual_mapping

pytestmark = pytest.mark.usefixtures("default_stop_signals", "fake_display_probe")


def display_config(tmp_path):
    config = Config()
    return replace(
        config,
        paths=replace(config.paths, output_root=tmp_path / "sessions", cache_root=tmp_path / "cache"),
        display=replace(
            config.display,
            backend="kms",
            ownership="lease",
            stimulus_connector="HDMI-A-2",
            preview_connector="HDMI-A-1",
            # As on a real display, one frame fills the pipe to the display program.
            width_px=256,
            height_px=128,
            refresh_hz=60.0,
            physical_width_cm=16.0,
            physical_height_cm=8.0,
            eye_distance_cm=16.0,
        ),
        photodiode=replace(config.photodiode, enabled=True, size_px=4),
        cameras=replace(
            config.cameras,
            devices=tuple(
                CameraDeviceConfig(name, name, True, "rpicam", name, "imx708")
                for name in ("body", "eye")
            ),
        ),
    )


def run(tmp_path, fake_kms, protocol, *, final_gray_s=0.1, **options):
    config = display_config(tmp_path)
    if protocol == "retinotopy":
        settings = RetinotopySettings(
            sweep_duration_s=0.5,
            inter_sweep_gray_s=0.5,
            initial_gray_s=10 / 60,
            final_gray_s=final_gray_s,
            enabled_directions=("left_to_right", "top_to_bottom"),
            repeats_per_direction=1,
            refresh_hz=60.0,
        )
        build_retinotopy_cache(config, settings, tmp_path / "cache").close()
    else:
        settings = DriftingGratingSettings(
            orientations_deg=(0.0, 90.0),
            trials_per_orientation=1,
            stim_duration_s=0.5,
            iti_base_s=0.5,
            iti_jitter_max_s=0.0,
            initial_gray_s=10 / 60,
            final_gray_s=final_gray_s,
            refresh_hz=60.0,
        )
        build_grating_cache(config, settings, tmp_path / "cache").close()
    return run_visual_mapping(
        config,
        protocol_name=protocol,
        settings=settings,
        session_id="session",
        seed=settings.sequence_seed,
        cache_root=tmp_path / "cache",
        native_binary=fake_kms,
        **options,
    )


def read_events(result):
    lines = (result.session_root / "events.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def read_json(result, name):
    return json.loads((result.session_root / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("protocol", ["drifting-gratings", "retinotopy"])
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_stop_signal_keeps_the_stimuli_already_shown(
    tmp_path, fake_kms, monkeypatch, protocol, signum
):
    # Frame 85 is inside the second stimulus.
    monkeypatch.setenv("FAKE_KMS_STOP_AT", f"85:{int(signum)}")
    # The final gray outlasts the test, so the signal always lands during the sequence.
    result = run(tmp_path, fake_kms, protocol, final_gray_s=30.0)
    assert result.status == "INTERRUPTED"
    records = read_events(result)
    interrupted = next(item for item in records if item["event"] == "SESSION_INTERRUPTED")
    assert interrupted["reason"] == signum.name
    shown = result.display_payload["completed_frame_count"]
    starts = [item for item in records if item["event"] == "STIMULUS_PRESENTATION_START"]
    assert starts
    assert all(item["planned_onset_frame"] < shown for item in starts)
    assert all(item["actual_first_kms_monotonic_ns"] for item in starts)
    assert read_json(result, "final_status.json")["status"] == "INTERRUPTED"
    # An interrupted session still says whether its UTC times match the IRIG clock.
    assert [item["event"] for item in records][-2:] == ["CLOCK_CHECK", "SESSION_END"]
    assert abs(read_json(result, "clock_status.json")["end"]["utc_error_ns"]) < 1_000_000
    trace = read_json(result, "kms_timing_trace.json")
    assert trace["aborted"] is True
    assert trace["completed_frame_count"] == shown
    assert read_json(result, "visual_mapping_summary.json")["display_completed_frame_count"] == shown


# Gray for 10 frames, then 30-frame stimuli separated by 30 gray frames.
@pytest.mark.parametrize(
    ("fail_at", "starts", "ends", "truncated"), [(5, 0, 0, 0), (25, 1, 0, 1), (65, 1, 1, 0)]
)
@pytest.mark.parametrize("protocol", ["drifting-gratings", "retinotopy"])
def test_display_failure_records_only_what_was_shown(
    tmp_path, fake_kms, monkeypatch, protocol, fail_at, starts, ends, truncated
):
    monkeypatch.setenv("FAKE_KMS_FAIL_AT", str(fail_at))
    result = run(tmp_path, fake_kms, protocol)
    assert result.status == "FAILED"
    records = read_events(result)
    names = [record["event"] for record in records]
    assert names.count("STIMULUS_PRESENTATION_START") == starts
    assert names.count("STIMULUS_PRESENTATION_END") == ends
    cut_off = [item for item in records if item["event"] == "STIMULUS_TRUNCATED"]
    assert [item["presented_frame_count"] for item in cut_off] == [15] * truncated
    if protocol == "retinotopy":
        with (result.session_root / "retinotopy_frame_plan.csv").open(encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        for row in rows:
            was_shown = int(row["first_nominal_display_refresh_index"]) < fail_at
            assert bool(row["first_kms_callback_monotonic_ns"]) == was_shown
            assert bool(row["first_kms_utc_ns"]) == was_shown
        # The table and the event log give the same time for the start of a sweep.
        onsets = [item["utc_ns"] for item in records if item["event"] == "STIMULUS_PRESENTATION_START"]
        first = [row["first_kms_utc_ns"] for row in rows if row["source_frame_index"] == "0"]
        assert [int(value) for value in first if value] == onsets


@pytest.mark.parametrize(
    ("camera_state", "status"),
    [(CameraState.COMPLETED, "COMPLETE"), (CameraState.FAILED, "FAILED")],
)
def test_session_status_follows_the_cameras(tmp_path, fake_kms, monkeypatch, camera_state, status):
    class Cameras:
        def __init__(self, _specs, **_options):
            self.statuses = tuple(
                CameraWorkerStatus(name, name, name, "rpicam", True, state=CameraState.RECORDING)
                for name in ("body", "eye")
            )
            self.stopping = False

        def start(self, _session_root):
            return None

        def poll(self):
            if self.stopping:
                # A camera told to stop looks like one that quit during the recording.
                for item in self.statuses:
                    item.state = CameraState.FAILED
            return self.statuses

        def manifest(self):
            return [item.as_dict() for item in self.statuses]

        def stop(self, **_options):
            for item in self.statuses:
                item.state = camera_state
            self.stopping = True
            time.sleep(0.6)  # Longer than the interval of the camera watchdog.
            return self.statuses

    monkeypatch.setattr(runner, "_resolve_cameras", lambda *_args: ((), []))
    result = run(
        tmp_path, fake_kms, "drifting-gratings", use_cameras=True, camera_supervisor_factory=Cameras
    )
    assert result.status == status
