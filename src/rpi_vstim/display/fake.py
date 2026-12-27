from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable

from rpi_vstim.core.config import DisplayConfig
from rpi_vstim.core.timestamps import monotonic_ns, utc_ns

from .frame_program import FrameProgram
from .models import DisplayInfo, DisplayResult
from .transport import DisplaySequenceFrame, LiveFlip


class FakeDisplayBackend:
    """Deterministic in-memory display for tests; it never opens a device.

    It does not wait between frames either, unless `paced` is set: then it "shows" frames
    at the configured refresh rate and reports the same flip trace as the real display.
    """

    name = "fake"

    def __init__(self, *, paced: bool = False) -> None:
        self.paced = paced
        self.config: DisplayConfig | None = None
        self.presented: list[tuple[str, int]] = []

    def open(self, config: DisplayConfig) -> DisplayInfo:
        self.config = config
        return DisplayInfo(self.name, config.connector, f"{config.width_px}x{config.height_px}@{config.refresh_hz}", config.pixel_format)

    def validate_program(self, program: FrameProgram) -> None:
        program.validate()
        if self.config is None:
            raise RuntimeError("display is not open")
        if (program.width_px, program.height_px, program.pixel_format) != (
            self.config.width_px,
            self.config.height_px,
            self.config.pixel_format,
        ):
            raise ValueError("frame program does not match display configuration")
        if not math.isclose(program.refresh_hz, self.config.refresh_hz, rel_tol=0.0, abs_tol=1e-6):
            raise ValueError("frame program refresh_hz does not match display configuration")

    def present(self, program: FrameProgram, *, sequence_id: str) -> DisplayResult:
        self.validate_program(program)
        self.presented.append((sequence_id, program.frame_count))
        first_mono = monotonic_ns()
        return DisplayResult(
            backend_name=self.name,
            connector=self.config.connector,
            mode=f"{self.config.width_px}x{self.config.height_px}@{self.config.refresh_hz}",
            pixel_format=self.config.pixel_format,
            sequence_id=sequence_id,
            requested_frame_count=program.frame_count,
            completed_frame_count=program.frame_count,
            first_page_flip_callback_monotonic_ns=first_mono,
            last_page_flip_callback_monotonic_ns=first_mono,
            first_page_flip_callback_realtime_ns=utc_ns(),
            timing_source="fake",
        )

    def present_color(self, rgb: tuple[int, int, int], *, frames: int) -> DisplayResult:
        if len(rgb) != 3 or any(not 0 <= value <= 255 for value in rgb):
            raise ValueError("rgb must contain three values from 0 to 255")
        if self.config is None:
            raise RuntimeError("display is not open")
        program = FrameProgram(self.config.width_px, self.config.height_px, self.config.refresh_hz, self.config.pixel_format, frames)
        return self.present(program, sequence_id=f"color:{rgb}")

    def present_sequence(
        self,
        frames: Iterable[DisplaySequenceFrame],
        *,
        on_flip: Callable[[LiveFlip], None] | None = None,
    ) -> dict[str, object]:
        if self.paced and self.config is None:
            raise RuntimeError("display is not open")
        count = 0
        period_ns = round(1_000_000_000 / self.config.refresh_hz) if self.paced else 0
        started_ns = time.monotonic_ns()
        vblank = 0
        flips: list[dict[str, object]] = []
        for frame in frames:
            metadata = frame.metadata
            if metadata.logical_frame_index != count:
                raise ValueError("display sequence frame indices are not contiguous")
            if metadata.producer_sequence != count:
                raise ValueError("display sequence producer sequence is not contiguous")
            if metadata.payload_size != len(frame.payload):
                raise ValueError("display sequence payload size does not match payload")
            if self.paced:
                # A frame that arrives late waits for the next refresh, as on a screen.
                elapsed = time.monotonic_ns() - started_ns
                vblank = max(vblank + 1, -(-elapsed // period_ns))
                flip_ns = started_ns + vblank * period_ns
                while (remaining_ns := flip_ns - time.monotonic_ns()) > 0:
                    time.sleep(remaining_ns / 1_000_000_000)
                now_ns = time.monotonic_ns()
                flips.append(
                    {
                        "frame_index": count,
                        "photodiode_state": metadata.photodiode_state,
                        "kernel_event_ns": flip_ns,
                        "callback_monotonic_ns": now_ns,
                        "kernel_sequence": vblank,
                    }
                )
                if on_flip is not None:
                    on_flip(LiveFlip(count, flip_ns, now_ns))
            count += 1
        if count == 0:
            raise ValueError("display sequence must contain at least one frame")
        trace: dict[str, object] = {}
        if self.paced:
            trace = {
                "kernel_timestamp_clock": "monotonic",
                "frame_index_contiguous": True,
                "restored": True,
                "aborted": False,
                "flip_events_stored": count,
                "flip_trace_truncated": False,
                "estimated_dropped_frame_count": vblank - count,
                "first_page_flip_kernel_event_ns": flips[0]["kernel_event_ns"],
                "last_page_flip_kernel_event_ns": flips[-1]["kernel_event_ns"],
                "first_page_flip_callback_monotonic_ns": flips[0]["callback_monotonic_ns"],
                "last_page_flip_callback_monotonic_ns": flips[-1]["callback_monotonic_ns"],
                "flip_events": flips,
            }
        return {
            **trace,
            "backend_name": self.name,
            "requested_frame_count": count,
            "completed_frame_count": count,
            "ownership_lifecycle": {
                "lease_acquire_count": 0,
                "modeset_count": 0,
                "restore_count": 0,
                "lease_release_count": 0,
            },
        }

    def close(self) -> None:
        self.config = None
