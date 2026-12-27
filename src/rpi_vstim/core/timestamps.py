from __future__ import annotations

import time


def monotonic_ns() -> int:
    return time.monotonic_ns()


def utc_ns() -> int:
    return time.time_ns()


def clock_pair() -> tuple[int, int]:
    """Read the system and monotonic clocks at practically the same moment, in that order.

    The process can be interrupted between two readings, so the closest of a few counts.
    """
    readings = []
    for _ in range(5):
        before = time.monotonic_ns()
        utc = time.time_ns()
        after = time.monotonic_ns()
        readings.append((after - before, utc, (before + after) // 2))
    _, utc, monotonic = min(readings)
    return utc, monotonic

