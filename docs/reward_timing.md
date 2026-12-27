# Reward timing

Each mouse has a permanent assignment of 14 images and an explicit acquisition or
reversal phase. A session has ten 50-trial blocks (8:3:1): 220 eligible cues, of which 198
are rewarded and 22 are omissions. [Sessions that deliver water](behavior_sessions.md)
explains how to run it. The legacy Box151 calibration is reference only and is not a Pi 5
default.

Water and suction are scheduled from the time of the image's first frame, as reported by the
display hardware. The valve process runs apart from the display and opens the valve at that
deadline, or not at all if it is more than `max_reward_lateness_ms` late (50 ms by default).
These are software times. The recorded photodiode gives the physical onset of the light; the
onset of water still needs a measurement at the spout.

## Unified delivery semantics

The legacy `vstim_natural_img_reward` implementation treated one behavioral
reward as six valve pulses, with an off gap between pulses. The unified Pi 5
semantics intentionally differ: one reward is exactly one continuous active
interval on `reward_left` / BCM GPIO19. The duration is either an explicit
`reward_open_duration_ms` bench value or a resolved duration from a rig-specific
calibration profile. Legacy pulse durations must not be multiplied by six;
the fluid path must be recalibrated for continuous opening.

The production event sequence is `reward_command`, `reward_valve_on`,
`reward_valve_off`, and `reward_complete`. The latter records the measured
software ON interval and monotonic timestamps. The generic backend `pulse()`
method remains only an electrical-line test helper; reward delivery does not
call it and does not emit a pulse train.

The historical calibration workflow was the repeated-duration,
mass-before/after, CSV, and curve-plot approach in the
[SjulsonLab calibration.py reference](https://github.com/SjulsonLab/RPi4_behavior_boxes/blob/go_nogo/calibration.py).
The authoritative Pi 5 implementation is `rpi_vstim.tools.calibrate_reward`,
which uses the production `lgpio` backend, continuous openings, versioned JSON
profiles, CSV, and PNG output.
