# Changelog

## Unreleased

- `spout-training run` and `reward-conditioning run` accept `--operator-control`, so the
  monitor can prepare, start, stop, and abort them without a terminal. Manual bait, test drops,
  test suction, and the start of training or of the first baseline are control commands, with the
  same water limits as the keys. The two commands `begin_task` and `test_suction` are new, and the
  monitor does not know them yet. Tested in simulation and with stand-ins for the valves
  and display, not on a Pi. See `docs/operator_control_protocol_adapter.md`.
- Added entries for both protocols for the monitor's protocol list (`config/monitor`).
- Every session now checks when it starts and ends whether its UTC times still match the
  system clock, which also times the IRIG signal, and whether the clock was synchronized
  and the IRIG sender was running. See `clock_status.json` and `docs/timing.md`.
- A dropped SSH connection can no longer spoil a session while it is being saved: messages
  that cannot be shown are skipped.
- `retinotopy_frame_plan.csv` has the UTC time of every bar position (`first_kms_utc_ns`).
- `rpi-vstim doctor` looks for the IRIG sender under its real name, `irig-sender`, and
  shows whether the system clock is synchronized.
- Added real sessions for spout training and reward conditioning (`rpi-vstim
  spout-training run`, `rpi-vstim reward-conditioning run` and `inspect`), with timed drops,
  suction, licks, cameras, and the output files and mouse files of the older rigs. They have
  not been run on a Pi yet. See `docs/behavior_sessions.md`.
- Real water needs `--experimental`, a calibrated drop volume, and the new
  `max_session_water_ul` limit, which covers rewards and bait together.
- Added suction and a TTL pulse output (`suction_duration_ms`, `ttl_*` settings).
- `kms_probe` can report flips while it runs (`--flip-fd`). **Build it again on the Pi**
  (`make -C native/kms_display`) before a session that delivers water.
- Added deployment and rollback scripts that keep each version in its own folder, and
  scripts that check a new Pi, save a hardware report, and copy images to the monitor.
- Added `rpi-vstim config import-legacy`, and tools that convert and check the images.
- `run_spout_training.py` and `run_stringer_reward_conditioning.py` now start real sessions;
  add `--simulate` to try them.
- Interrupted natural-image sessions keep the onset times of everything already
  shown, and `kill` or a dropped SSH connection now finalizes the session like
  Ctrl-C. A failed display or audio device keeps the trace as well.
- Ctrl-C no longer marks good camera recordings as failed, and verbose camera
  output can no longer block a recording.
- Drifting gratings and retinotopy sessions stop the same way: the stimuli already
  shown keep their KMS times, and one cut short is marked `STIMULUS_TRUNCATED`.
- Drifting gratings and retinotopy sessions that record cameras can finish as
  `COMPLETE`. They were always marked `FAILED`, even with good recordings.
- `kill` or a dropped SSH connection aborts an operator-controlled session cleanly.
- CI installs Pillow and NumPy, so the visual-mapping tests run there, and uses a
  fixed set of lint rules.
- Added Phase 00 repository/package skeleton and source inventory.
- Added SSD-independent display-role configuration, strict DRM mode selection,
  read-only display-probe plumbing, storage-path inspection, and stable camera
  identity resolution. Production storage and hardware page-flip acceptance
  remain deferred.
- Added the direct-libdrm standalone KMS probe, bounded native test-pattern
  page flips, timing summaries, photodiode patch plumbing, and explicit native
  KMS CLI commands. Hardware modeset acceptance remains blocked by the active
  labwc DRM owner.
