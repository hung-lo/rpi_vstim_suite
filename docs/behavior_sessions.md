# Sessions that deliver water

Two protocols open the reward valve: spout training and reward conditioning. Both run
on the current software but have **not been run on a Pi with water or an animal yet**.
Try them in the order simulation, simulated valves, dry valves, water without an animal.

```bash
# No hardware: neither screen nor valves. Runs on any computer.
rpi-vstim spout-training run --mouse-id test --simulate --simulate-licks \
  --bait-mode none --output-root /tmp/vstim-sessions

# Real screen, simulated valves and licks.
rpi-vstim spout-training run --mouse-id test --simulate-gpio --bait-mode none \
  --output-root /tmp/vstim-sessions

# Real water.
rpi-vstim spout-training run --mouse-id M1 --experimental --config config/rigs/<rig>_local.toml
```

After an update, build the display program again on the Pi: `make -C native/kms_display`.
These sessions need its `--flip-fd` option, which reports each frame as it appears.

## Before real water

Copy `config/rigs/pi5_reward.example.toml` to `config/rigs/<rig>_local.toml`, which Git
ignores, and fill in the settings marked REQUIRED. A session refuses to start without them:

| Setting in `[hardware]` | Meaning |
|---|---|
| `reward_active_level`, `suction_active_level` | the level that opens each valve |
| `reward_target_ul`, `reward_calibration_profile` | volume of a drop, from a [calibration](reward_calibration.md) |
| `suction_duration_ms` | how long the vacuum opens after a drop |
| `max_session_water_ul` | total water of one session, bait included |

A session also refuses to start when its plan needs more than `max_session_water_ul`, and
the valve process checks the limit again before every drop.

## How water is kept safe

A separate process owns the valves and lick inputs. It carries out timed commands, and
closes the valves when a command says so, when the session stops or crashes, and when it is
terminated. A command that would come too late is reported and not carried out. A failed
valve, camera, or display, or a missed drop, ends the session; everything recorded until
then is saved. Ctrl-C, `kill`, and a closed SSH connection do the same.

If the Pi itself loses power or freezes, software cannot close a valve. Use a valve that is
closed without power.

## Spout training

Gray screen, one drop every 8 to 12 s, suction 2.5 s after each drop. A drop counts as
retrieved when the mouse licks between the two. Training ends when 80% of the last 20
drops were retrieved, or after 60 drops.

Before training, `--bait-mode manual` (the default) waits for keys: Enter gives a drop,
S starts training, Q aborts. `auto` gives two drops, and `none` starts at once. Bait does
not count for the criterion. `rpi-vstim spout-training run --help` lists the options.

## Reward conditioning

Fourteen images with fixed roles for each mouse, 500 trials in 10 blocks, 198 rewards and 22
omissions. The image is shown for 1.5 s; water comes 1.0 s and suction 3.5 s after the image
appeared. There are five minutes of gray before and after.

```bash
rpi-vstim reward-conditioning run --mouse-id M1 --experimental --cameras \
  --config config/rigs/<rig>_local.toml
rpi-vstim reward-conditioning inspect --config config/rigs/<rig>_local.toml
```

The gray screen stays until you press Enter, so that you can start a two-photon recording
first. Until then, R gives a test drop, V opens the vacuum, and Q aborts.

Each mouse stays in its phase until you change it with `--contingency-phase reversal`. Going
back also needs `--allow-phase-rollback`. A session counts for the mouse only if all
trials were completed, its quality checks passed, and it used real water. It still counts when
only a camera recording failed. After an interrupted session, check the phase you want next:
the mouse stays in the phase of its last counted session.

### Mouse files

The assignment and phase of each mouse are in `vstim_reward_assignments`, beside the
sessions folder of the rig profile (`/mnt/behavbox_ssd/vstim_reward_assignments`), or in
`--cohort-dir`. The format and the random draws are those of the older rigs. To continue
with a mouse, **copy the whole folder** from the older rig (`/mnt/hd/vstim_reward_assignments`)
before its first session here. From then on, use only one of the two rigs for it.

A mouse without files is refused, unless `--new-mouse` says that it never did this task. The
state before each update is kept in `backups/`.

## From the monitor

With `--operator-control`, `rpi_rig_monitor` starts and ends both protocols without a
terminal. The [adapter guide](operator_control_protocol_adapter.md#spout-training-and-reward-conditioning-launch)
describes the commands.

To add them to the monitor's page, copy the objects in `config/monitor/spout_training.json` and
`config/monitor/reward_conditioning.json` into the `protocols` list of
`/etc/rpi-rig-monitor/protocols.json`. Replace `rig-01_local.toml` with the profile of your rig,
and remove `--cameras` if it has none.

These entries never wait for the operator after START: they use automatic bait and
`--start-immediately`. The monitor does not know the commands `begin_task` and `test_suction`
yet. Until it does, a session with manual bait, or conditioning without
`--start-immediately`, could only be stopped from its page.

## Files of a session

The names and columns follow the older rigs, so existing analysis can read them.

| File (after `<session>_`) | Contents |
|---|---|
| `event_log.csv`, `lick_events.csv` | all events, and classified licks |
| `reward_summary.csv` | spout training: one row per drop |
| `trial_summary.csv` | conditioning: one row per trial, with lick counts |
| `behavior_summary.csv`, `.json` | conditioning: licking before the reward time, by cue |
| `planned_*.csv`, `plan_summary.csv`, `image_assignment.csv` | what was planned |
| `session_qc.json`, `metadata.json` | quality checks, settings, and water totals |

`events.jsonl` also has every raw lick edge, and `kms_timing_trace.json` the time of every
frame. Differences from the older rigs:

- `stim_request` is the time at which the display hardware reported the image, not the time
  at which software asked for it. Reward and suction are timed from it. The recorded
  [photodiode](timing.md#aligning-with-other-recordings) gives the time of the light itself.
- One drop is one valve opening, so there are no `pulse` events.
- Columns about the older two-part image playback are empty.
