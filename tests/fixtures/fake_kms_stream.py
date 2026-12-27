"""Stand-in for `kms_probe --stream` that paces flips and reports a flip trace.

Like the native process, it treats end of input as a normal end. A stop signal ends it
without a trace, which is what an older native build does, unless FAKE_KMS_FAIL_AT asks
it to fail on a frame the way a current build does. FAKE_KMS_STOP_AT=<frame>:<signal>
sends its parent a stop signal once that many frames are shown. FAKE_KMS_HIDE_FLIP=<frame>
leaves one frame out of the live reports, as when their reader has fallen behind.
"""

import json
import os
import signal
import struct
import sys
import time

HEADER = struct.Struct("<8sII")
FRAME_HEADER = struct.Struct("<QQBQ7x")
LIVE_FLIP = struct.Struct("=QQQ")


def main() -> int:
    signal.signal(signal.SIGINT, lambda *_: os._exit(1))
    fail_at = int(os.environ.get("FAKE_KMS_FAIL_AT", "-1"))
    stop_at, stop_signal = map(int, os.environ.get("FAKE_KMS_STOP_AT", "-1:0").split(":"))
    arguments = dict(zip(sys.argv[1:], sys.argv[2:], strict=False))
    flip_fd = int(arguments.get("--flip-fd", "-1"))
    hidden_flip = int(os.environ.get("FAKE_KMS_HIDE_FLIP", "-1"))
    period_s = float(os.environ.get("FAKE_KMS_PERIOD_S", "0.005"))
    source = sys.stdin.buffer
    source.read(HEADER.size)
    flips = []
    failed = False
    while len(header := source.read(FRAME_HEADER.size)) == FRAME_HEADER.size:
        frame_index, _sequence, photodiode, size = FRAME_HEADER.unpack(header)
        source.read(size)
        if frame_index == fail_at:
            failed = True
            break
        time.sleep(period_s)
        now = time.monotonic_ns()
        if flip_fd >= 0 and frame_index != hidden_flip:
            os.write(flip_fd, LIVE_FLIP.pack(frame_index, now, now))
        flips.append(
            {
                "frame_index": frame_index,
                "photodiode_state": "on" if photodiode else "off",
                "kernel_sequence": frame_index + 1,
                "kernel_event_ns": now,
                "callback_monotonic_ns": now,
                "callback_realtime_ns": time.time_ns(),
            }
        )
        if len(flips) == stop_at:
            os.kill(os.getppid(), stop_signal)
    if header and not failed:
        print("stream ended inside a frame header", file=sys.stderr)
        return 1
    payload = {
        "connector": arguments["--connector"],
        "selected_mode": f"{arguments['--width']}x{arguments['--height']}@60",
        "pixel_format": arguments["--format"],
        "kernel_timestamp_clock": "monotonic",
        "requested_frame_count": len(flips),
        "completed_frame_count": len(flips),
        "first_page_flip_kernel_event_ns": flips[0]["kernel_event_ns"] if flips else 0,
        "last_page_flip_kernel_event_ns": flips[-1]["kernel_event_ns"] if flips else 0,
        "first_page_flip_callback_monotonic_ns": flips[0]["callback_monotonic_ns"] if flips else 0,
        "last_page_flip_callback_monotonic_ns": flips[-1]["callback_monotonic_ns"] if flips else 0,
        "frame_index_contiguous": True,
        "flip_events_stored": len(flips),
        "flip_trace_truncated": False,
        "aborted": failed,
        "restored": True,
        "process_group": os.getpgrp(),
        "flip_events": flips,
        # Larger than a pipe buffer, like a real trace.
        "padding": "x" * 200_000,
    }
    print(json.dumps(payload))
    if failed:
        print("continuous KMS page flip failed", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
