# GPIO

The `hardware` TOML section selects `simulated` or `lgpio` and assigns BCM
pins. Validation rejects duplicates and preserves the exact guard:
`BCM GPIO9 is reserved for IRIG output.` Doctor never claims pins.
[gpio_input.py](../examples/gpio_input.py) requires an explicit input pin and
records edges without driving outputs.

Current Pi 5 rig: licks are GPIO26 left, 27 right, 15 center; reward/pump
lines are 19/20/21/7, airpuff 8, vacuum 25. GPIO23 and GPIO24 are
unassigned; the current audio path uses a USB adapter and no audio GPIO.
GPIO4/10 are user pins;
GPIO11 is header-only. GPIO9 belongs exclusively to NeuroKairos. The
left/right software lick path and physical
26/27 inputs were tested; center remains less validated. Reward/vacuum
software and line-level checks exist; complete fluidics, spout, water
calibration, and vacuum plumbing remain deployment-specific.

`ttl_pin_bcm` is an optional pulse output for a recorder, with `ttl_active_level`,
`ttl_initial_level`, and `ttl_pulse_ms`. Reward conditioning sends one at each image onset
with `--ttl`. No pin is assigned to it on the current rig.

No example automatically toggles reward, vacuum, airpuff, sound triggers, or
GPIO9. The [sessions that deliver water](behavior_sessions.md) need `--experimental` and a
calibrated profile.
