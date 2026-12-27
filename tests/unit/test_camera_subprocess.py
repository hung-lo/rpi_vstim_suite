import os
import signal
import sys
import time
from pathlib import Path
from threading import Timer

import pytest

from rpi_vstim.camera.supervisor import CameraCaptureSpec, CameraStartupError, LocalCameraSupervisor
from rpi_vstim.core.camera import CameraState


FIXTURE = Path(__file__).parents[1] / "fixtures" / "fake_camera_process.py"


def process_spec(tmp_path, mode: str, *, required: bool = True, startup_timeout_s: float = 0.2):
    output = tmp_path / "session" / "camera" / "face" / "capture.bin"
    return CameraCaptureSpec(
        "face",
        "face",
        "serial-face",
        required,
        "test",
        (
            sys.executable,
            str(FIXTURE),
            "--output",
            str(output),
            "--mode",
            mode,
            "--interval",
            "0.005",
        ),
        output_extension="bin",
        startup_timeout_s=startup_timeout_s,
        stop_timeout_s=0.1,
    )


def test_real_subprocess_camera_grows_and_stops(tmp_path):
    supervisor = LocalCameraSupervisor((process_spec(tmp_path, "normal"),))
    supervisor.start(tmp_path / "session")
    status = supervisor.stop()[0]
    assert status.state == CameraState.COMPLETED
    assert status.verification_state == "recorded"
    assert Path(tmp_path / "session" / "camera" / "face" / "stderr.log").exists() is False


def test_real_subprocess_camera_start_failure_is_explicit(tmp_path):
    supervisor = LocalCameraSupervisor((process_spec(tmp_path, "fail"),))
    with pytest.raises(CameraStartupError):
        supervisor.start(tmp_path / "session")
    assert (tmp_path / "session" / "camera_manifest.json").exists()


def test_real_subprocess_camera_no_growth_hits_startup_deadline(tmp_path):
    supervisor = LocalCameraSupervisor((process_spec(tmp_path, "no-growth", startup_timeout_s=0.03),))
    with pytest.raises(CameraStartupError):
        supervisor.start(tmp_path / "session")
    assert supervisor.manifest()[0]["state"] == "FAILED"


def test_real_subprocess_camera_growth_then_stall_is_failed_and_reaped(tmp_path):
    supervisor = LocalCameraSupervisor(
        (CameraCaptureSpec(**{**process_spec(tmp_path, "stall").__dict__, "stall_timeout_s": 0.03}),)
    )
    supervisor.start(tmp_path / "session")
    import time

    time.sleep(0.05)
    assert supervisor.poll()[0].state == CameraState.FAILED
    status = supervisor.stop()[0]
    assert status.verification_state == "output_nonempty_failed"


def test_real_subprocess_camera_ignore_terminate_requires_force_kill(tmp_path):
    supervisor = LocalCameraSupervisor((process_spec(tmp_path, "ignore-terminate"),))
    supervisor.start(tmp_path / "session")
    status = supervisor.stop()[0]
    assert status.state == CameraState.FAILED
    assert status.exit_reason == "forced_kill_after_stop_timeout"


def script_spec(tmp_path, source: str, **overrides):
    output = tmp_path / "session" / "camera" / "face" / "capture.bin"
    values = {"startup_timeout_s": 5.0, "stop_timeout_s": 2.0, **overrides}
    return CameraCaptureSpec(
        "face", "face", "serial-face", True, "test",
        (sys.executable, "-c", source, str(output)), output_extension="bin", **values,
    )


def test_camera_runs_outside_the_terminal_process_group(tmp_path):
    supervisor = LocalCameraSupervisor((process_spec(tmp_path, "normal"),))
    supervisor.start(tmp_path / "session")
    try:
        assert os.getpgid(supervisor._workers["face"].process.pid) != os.getpgrp()
    finally:
        supervisor.stop()


def test_verbose_camera_output_does_not_block_recording(tmp_path):
    source = (
        "import sys\n"
        "with open(sys.argv[1], 'ab', buffering=0) as output:\n"
        "    output.write(b'first')\n"
        "    for index in range(4000):\n"
        "        sys.stderr.write(f'{index:05d} ' + 'x' * 200 + '\\n')\n"
        "    sys.stderr.flush()\n"
        "    output.write(b'finished')\n"
        "import time\n"
        "time.sleep(60)\n"
    )
    spec = script_spec(tmp_path, source, max_diagnostic_bytes=4096)
    supervisor = LocalCameraSupervisor((spec,))
    supervisor.start(tmp_path / "session")
    output = tmp_path / "session" / "camera" / "face" / "capture.bin"
    deadline = time.monotonic() + 10
    while not output.read_bytes().endswith(b"finished") and time.monotonic() < deadline:
        time.sleep(0.02)
    supervisor.stop()
    assert output.read_bytes().endswith(b"finished")
    diagnostic = output.with_name("stderr.log").read_bytes()
    assert len(diagnostic) == 4096
    assert b"03999 " in diagnostic


@pytest.mark.usefixtures("default_stop_signals")
def test_interrupt_during_startup_leaves_no_camera_running(tmp_path):
    spec = process_spec(tmp_path, "no-growth", startup_timeout_s=30.0)
    supervisor = LocalCameraSupervisor((spec,))
    timer = Timer(0.5, os.kill, (os.getpid(), signal.SIGINT))
    timer.start()
    with pytest.raises(KeyboardInterrupt):
        supervisor.start(tmp_path / "session")
    timer.join()
    assert supervisor._workers["face"].process.poll() is not None
