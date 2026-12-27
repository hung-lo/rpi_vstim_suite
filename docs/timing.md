# Timing model

`CLOCK_MONOTONIC` is authoritative for within-session ordering. `CLOCK_SYNC`
samples monotonic and realtime clocks and maps to UTC. Avoid ordering events
by formatted wall-clock text.

On validated KMS, kernel vblank/page-flip timestamps represent actual
presentation where available. Callback receipt is separate and is not
display time. Full trace is retained for long sessions. The Pi is not hard
real time: occasional extended or skipped refreshes occur. Reconstruct
presentation from recorded timestamps, not nominal 60 Hz.

Camera MP4 PTS is available. Per-frame camera hardware timestamps are not
claimed.

## Aligning with other recordings

Recordings are aligned through UTC, so no separate sync pulses are needed.
[NeuroKairos](https://github.com/SjulsonLab/neurokairos) sends an IRIG-H time code from
BCM GPIO9 of the same Pi, timed by the Pi's system clock. The recording device (Intan,
two-photon) records it, and decoding gives the UTC time of every sample. The `utc_ns`
fields of a session come from the same system clock. VStim does not control the sender.

The recording device also records the photodiode on the stimulus screen. Its signal is the
true time of the light; `utc_ns` of the matching event is the time at which the display
hardware reported the frame, a little earlier. Use the event log to know which stimulus an
edge belongs to, and the photodiode for its exact time.

- The patch is white during every image, grating, and sweep, and black during gray, so
  each stimulus gives one rising and one falling edge.
- It is 50 pixels wide in the bottom right corner unless the `[photodiode]` table of the
  rig profile says otherwise (`corner`, `size_px`). The sensor must sit on it.
- A complete time code takes one minute and starts on the minute. Record at least two
  minutes, so that one is always complete.

### Clock check

A session reads the system clock once and counts on with the monotonic clock. Slow
corrections of the system clock change both alike, but a jump would separate `utc_ns` from
the IRIG time. Each session therefore compares the clocks when it starts and ends, and
asks chrony and the `irig-sender` service for their state. The result is in
`clock_status.json` and in the `CLOCK_CHECK` event:

- `utc_error_ns`: UTC of the session minus the system clock. Normally far below 1 ms.
- `synchronized`, `running`: the state of chrony and of the sender; empty if unknown.
- `warnings`: also shown in the terminal and by `rpi-vstim inspect-session`.

A warning never stops a session or changes its status.
