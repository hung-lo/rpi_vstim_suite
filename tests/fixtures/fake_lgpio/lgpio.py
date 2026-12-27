"""Stand-in for the Pi's `lgpio` module, for tests that start the real hardware process.

Every output change is appended to FAKE_LGPIO_LOG as `<monotonic ns> <pin> <level>`.
FAKE_LGPIO_LICKS="26@0.5,27@0.8" touches and releases input pins that many seconds after
their alerts are registered. FAKE_LGPIO_STUCK="19" makes writes that switch a pin off fail.
"""

import os
import threading
import time

BOTH_EDGES = 3

_levels: dict[int, int] = {}


def _log(pin: int, level: int) -> None:
    with open(os.environ["FAKE_LGPIO_LOG"], "a", encoding="utf-8") as handle:
        handle.write(f"{time.monotonic_ns()} {pin} {level}\n")


def gpiochip_open(chip):
    return 7


def gpiochip_close(handle):
    return 0


def gpio_claim_output(handle, flags, pin, level):
    _levels[pin] = level
    _log(pin, level)
    return 0


def gpio_write(handle, pin, level):
    if level == 0 and str(pin) in os.environ.get("FAKE_LGPIO_STUCK", "").split(","):
        return -1
    _levels[pin] = level
    _log(pin, level)
    return 0


def gpio_read(handle, pin):
    return _levels.get(pin, 0)


def gpio_free(handle, pin):
    return 0


def gpio_claim_alert(handle, pin, edges, flags):
    return 0


class callback:
    def __init__(self, handle, pin, edges, function):
        self._timers = []
        for touch in filter(None, os.environ.get("FAKE_LGPIO_LICKS", "").split(",")):
            touched_pin, _, delay = touch.partition("@")
            if int(touched_pin) != pin:
                continue
            for level, offset in ((1, 0.0), (0, 0.03)):
                timer = threading.Timer(
                    float(delay) + offset,
                    lambda level=level: function(0, pin, level, time.monotonic_ns()),
                )
                timer.daemon = True
                timer.start()
                self._timers.append(timer)

    def cancel(self):
        for timer in self._timers:
            timer.cancel()
