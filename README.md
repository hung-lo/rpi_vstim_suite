# rpi_vstim_suite

An internal lab prototype for Raspberry Pi 5 visual stimulation and behavioral
experiments. It combines direct KMS presentation, local cameras, GPIO inputs
and outputs, event/timing logs, NVMe session storage, and reusable protocol
code. An optional persistent USB-audio backend and engineering pilot are also
included.

**Status: v0.1 internal lab prototype / research software.** This is not production
certification, and not every protocol or behavioral apparatus is validated.

## Use it with rpi_rig_monitor

This repository is made to be used together with
**[rpi_rig_monitor](https://github.com/hung-lo/rpi_rig_monitor)**:

- `rpi_vstim_suite` (this repository) runs the experiments on the Pi: display, cameras,
  water, timing, and data files.
- `rpi_rig_monitor` is the web page for it. From another computer on the lab network, people
  use it to start, stop, and watch those experiments, without a terminal on the Pi.

Install both on the rig's Pi, and follow the monitor's README to connect them. Natural images,
spout training, and reward conditioning can be started from the page; its protocol list needs
an entry for each, and [`config/monitor`](config/monitor) has those of the two water protocols.
So far, the two water protocols have only been started from the page in simulation. Everything
else is started from the command line, which also works without the monitor.

## Supported platform

Raspberry Pi 5 with Debian 13/Trixie and Python `>=3.13,<3.14` is the validated
hardware target. Simulation and development are available on other machines
with a supported Python runtime; those machines do not provide Pi hardware
capabilities.

## Validation status

| Area | Status |
|---|---|
| Pi 5 KMS visual presentation and natural-image demo | Validated; use recorded kernel/KMS timestamps for analysis |
| Dual local camera recording, preview, shutdown, fast QC | Validated on the Pi 5 |
| Session event logging and direct NVMe recording | Validated, including integrated sessions with zero event drops/errors |
| Python 3.13 runtime | Validated on the Pi 5; project target is `<3.14` |
| Lick inputs | BCM26/27 electrically tested; BCM15 center input is not connected/validated |
| Reward and vacuum GPIO path | Line checks performed; session control with timed drops, suction, and a water limit is software tested; fluidics and calibration remain apparatus work |
| Chrony and external NeuroKairos IRIG-H | Validated as optional system services; VStim does not control them |
| Optical IRIG recovery | Validated separately; downstream acquisition-device timing remains pending |
| USB audio by itself | Standalone playback characterized; pilot software and a six-trial smoke are available |
| USB audio pilot protocol | Persistent USB playback with preloaded stimuli and session timing/events |
| USB audio with the full VStim stack | **Validated** in a ~2-minute Pi 5 coexistence run; [session record](docs/hardware/pi5_av_coexistence_2026-10-16.md) |

Still pending are final animal-facing water calibration, audio SPL calibration
at the mouse position, physical acoustic-onset calibration, and a comparison of
the event log with a photodiode and IRIG recorded together.
Drifting gratings, retinotopy, spout training, and reward conditioning run on the
current display software, but have not been validated on the Pi yet. See [the Pi 5 deployment notes](docs/pi5_rig.md) and
[hardware records](docs/hardware/).

## Current Pi 5 rig

```text
Pi 5
├── HDMI/KMS stimulus screen and operator display
├── CSI camera 1 and CSI camera 2
├── NVMe session storage
├── GPIO behavioral I/O
├── USB audio adapter → 3.5 mm analog output → speaker
└── BCM GPIO9 → external NeuroKairos IRIG-H (reserved; VStim never acquires it)
```

The current rig is not Box151. BCM GPIO23 and GPIO24 are currently unassigned;
they are not audio triggers. NeuroKairos is an optional external service.

## Quick start

On the Pi, install system dependencies separately from Python packages. The
camera workflow uses Raspberry Pi `rpicam-*` tools and `ffprobe`; GPIO uses the
system `lgpio` binding; native KMS needs a C compiler and libdrm development
files. USB audio additionally needs PortAudio (Debian package `libportaudio2`)
and the optional Python `sounddevice` extra. See
[getting started](docs/getting_started.md); no full OS upgrade is part of setup.

```bash
git clone https://github.com/hung-lo/rpi_vstim_suite.git
cd rpi_vstim_suite
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
python -m pip install --no-build-isolation -e .
# Only needed for USB audio:
python -m pip install --no-build-isolation -e '.[audio]'
```

Check the machine and validate the current rig profile before a session:

```bash
rpi-vstim doctor --config config/rigs/pi5_default.toml
rpi-vstim config validate config/rigs/pi5_natural_image_demo.example.toml
```

### Natural-image run

This example uses the current Pi 5 profile, which enables the validated
stimulus display, left/right lick inputs, two cameras, preview, and fail-closed
NVMe storage. Replace the example mouse identifier and review the profile
before starting hardware:

```bash
rpi-vstim natural-images run \
  --mouse-id example_mouse \
  --config config/rigs/pi5_natural_image_demo.example.toml \
  --licks --cameras --camera-preview
```

Direct CLI runs still begin acquisition immediately. For launch through a local
supervisor, add `--operator-control`; the engine validates the plan/assets and
camera identities, then waits in READY before creating a session or starting
cameras. START begins the normal run. STOP finishes cleanly at a frame boundary;
ABORT finalizes the session as aborted. The engine owns all hardware and keeps
running if the monitor disconnects. See the
[operator-control adapter guide](docs/operator_control_protocol_adapter.md).

### Portable single-screen Pi 5

For a Pi 5 with one HDMI monitor and no cameras or behavior hardware, use the
display-only profile below. It runs real KMS presentation, saves to the local
microSD-backed home directory, and does not require `--cameras`, `--licks`, or
audio options. It is an uncalibrated display test, not an animal-facing visual
angle or retinotopy setup. See the [portable Pi 5 guide](docs/pi5_portable_single_screen.md)
for installation, display ownership, timing, and physical validation steps.

First check what the Pi can see:

```bash
rpi-vstim hardware display-list --json
```

With one connected HDMI monitor, VStim selects it automatically:

```bash
rpi-vstim natural-images run \
  --mouse-id screen-test \
  --config config/rigs/pi5_single_screen_display_only.example.toml \
  --output-root ~/rpi_vstim_test_data \
  --image-count 5
```

With multiple monitors, a manual terminal run offers a numbered menu. For a
repeatable or noninteractive run, select the connector explicitly:

```bash
rpi-vstim natural-images run \
  --mouse-id screen-test \
  --config config/rigs/pi5_single_screen_display_only.example.toml \
  --stimulus-connector HDMI-A-2 \
  --output-root ~/rpi_vstim_test_data \
  --image-count 5
```

The profile requests leased KMS. If the desktop owns the only display, VStim
will report the ownership conflict and will not stop the desktop. Direct KMS
is available only by explicitly adding `--display-ownership direct` after the
desktop has released the display. Do not treat fake-display tests as proof
that a particular monitor works with physical KMS.

### Audio-only pilot

Run the safe fake six-trial plan first:

```bash
rpi-vstim audio-pilot --simulate --smoke \
  --config config/rigs/pi5_audio_pilot.example.toml \
  --output-root /tmp/rpi-vstim-audio-sessions
```

The optional physical smoke plays beep, buzz, and white noise twice each. Each
preloaded WAV is 3 seconds and playback uses one persistent stream:

```bash
rpi-vstim audio-pilot \
  --smoke \
  --config config/rigs/pi5_audio_pilot.example.toml \
  --output-root /mnt/behavbox_ssd/sessions
```

The current adapter is the C-Media / Unitek Y-247A USB Audio Device feeding a
3.5 mm analog speaker. This standalone test does not validate audio alongside
the visual/camera stack. Callback timestamps are software timing, not
measured acoustic onset.
The digital WAVs have matched RMS, not matched perceived loudness or SPL;
animal-facing gains require SPL measurement at the mouse position. Details:
[audio pilot](docs/audio_pilot.md) and
[pilot WAVs](assets/audio/pilot/README.md).

### Visual + audio coexistence run

The opt-in integration mode runs the natural-image KMS sequence, both cameras,
session logging, and scheduled USB audio together. This exact two-minute
configuration was validated on the Pi 5; it plans eight sounds beginning at
10 seconds. It is a short coexistence check, not audio endurance validation or
an animal-calibrated task:

```bash
rpi-vstim natural-images run \
  --mouse-id <identifier> \
  --config config/rigs/pi5_natural_image_demo.example.toml \
  --image-count 84 --seed 0 --cameras --audio-coexistence \
  --audio-config config/rigs/pi5_audio_pilot.example.toml \
  --output-root /mnt/behavbox_ssd/sessions
```

See the [coexistence validation record](docs/hardware/pi5_av_coexistence_2026-10-16.md)
for the actual session results and limits.

### Simulation

This creates a simulated session without Pi display, camera, GPIO, audio, or
production storage:

```bash
rpi-vstim run drifting-gratings --simulate \
  --output-root /tmp/rpi-vstim-sim
```

The drifting-grating plan is software groundwork only; simulation success is
not hardware validation.

To exercise the real Natural Images operator-control socket without hardware,
use `--operator-control --simulate` with
[`natural_images.operator_simulation.toml`](config/rigs/natural_images.operator_simulation.toml)
and an explicit temporary `--output-root`. The workflow is documented in the
[operator-control guide](docs/operator_control_protocol_adapter.md).

## Configuration and data

Use TOML profiles. `pi5_default.toml` is a hardware-neutral Pi 5 starting
profile; `simulation.toml` uses fake services; the `pi5_*` example profiles
contain deployment-specific display, camera, GPIO, and storage settings. The
natural-image profile writes directly to
`/mnt/behavbox_ssd/sessions/<session-id>` and fails closed if the expected NVMe
mount is absent. Generic profiles do not require that SSD. See
[configuration](docs/configuration.md) and [storage](docs/storage.md).

Sessions are self-contained directories. Depending on enabled services they
can include `events.jsonl`, final status, resolved config and provenance,
stimulus plan and image manifest, camera manifests and MP4s, and the retained
display/KMS trace. Audio sessions also include copied pilot WAVs,
`audio_manifest.json`, and `audio_summary.json`. Optional artifacts are absent
when their service is not used. Fast camera QC checks bounded container
metadata; it does not decode every frame. `rpi-vstim inspect-session PATH
--deep-camera-qc` requests the slower frame-count/decode checks.

The canonical natural-image corpus path is
`assets/natural_images/stringer_natimg2800_center_crop/`. Its source, verified
image transformations, CC BY-NC 4.0 license, and citation requirements are
documented in the [asset README](assets/natural_images/stringer_natimg2800_center_crop/README.md).
User-supplied corpora can be selected through configuration.

## Timing, cameras, and GPIO

`CLOCK_MONOTONIC` is authoritative for within-session ordering; `CLOCK_SYNC`
maps it to UTC. KMS/kernel vblank or page-flip timestamps record actual display
presentation where available. Occasional extended refresh intervals can
occur, so analyze recorded timestamps rather than assuming every refresh met
the nominal period. Camera MP4 PTS is retained; per-frame hardware camera
timestamps are not claimed. See [timing](docs/timing.md).

Two local CSI cameras can record MP4 directly to the session, with operator
preview and coordinated shutdown. GPIO is profile-configured. Read-only
diagnostics do not claim pins; the GPIO input example requires an explicit pin.
GPIO9 is reserved for NeuroKairos IRIG. GPIO23/24 are unassigned on the current
rig. No reward, vacuum, or airpuff output is activated by the examples; real water needs
`--experimental` and a calibrated profile. See
[camera workflow](docs/cameras.md) and [GPIO policy](docs/gpio.md).

## Protocols

| Protocol | Current state |
|---|---|
| Natural images | Real Pi 5 demo runner and integrated validation are available |
| Audio pilot | Persistent USB playback, audio-only pilot, and opt-in same-session natural-image/audio coexistence are implemented; the coexistence path passed a ~2-minute Pi 5 run |
| Drifting gratings | Unified frame rendering, validated cache, preview, seeded plan, and standard session path implemented; software tested; Pi physical validation pending |
| Spout training | Timed drops with suction, bait, lick criterion, and a water limit; software tested; not run on the Pi yet |
| Reward conditioning | Images that predict water, with acquisition and reversal; reads the mouse files of the older rigs; software tested; not run on the Pi yet |
| Retinotopy | Unified moving-bar rendering, validated cache, direction previews, analysis frame plan, and standard session path implemented; software tested; Pi physical validation pending |

Start with [writing a protocol](docs/writing_protocols.md). The intended split
is reusable session/hardware services beneath protocol-specific planning and
trial logic. NeuroKairos is external: VStim does not start or stop its sender,
and never acquires GPIO9. IRIG can support offline timing alignment when it is
physically recorded by the relevant camera or acquisition system.

Protocol references: [drifting gratings](docs/drifting_gratings.md),
[retinotopy](docs/retinotopy.md), and [sessions that deliver water](docs/behavior_sessions.md). The exact frozen migration basis is recorded
in [the migration audit](docs/visual_mapping_migration_audit.md). The root
`run_drifting_gratings.py` and `run_retinotopy.py` remain compatibility
wrappers; use `rpi-vstim drifting-gratings` and `rpi-vstim retinotopy` for the
supported interface.

### Visual-mapping simulation

The small fake-display profile supports previews, cache checks, and a session
run without Pi display, camera, GPIO, audio, or production storage:

```bash
rpi-vstim drifting-gratings preview \
  --config config/rigs/visual_mapping_simulation.toml \
  --protocol-config config/protocols/drifting_gratings.smoke.toml \
  --output /tmp/drifting-gratings.png

rpi-vstim drifting-gratings build-cache \
  --config config/rigs/visual_mapping_simulation.toml \
  --protocol-config config/protocols/drifting_gratings.smoke.toml

rpi-vstim drifting-gratings run --simulate \
  --config config/rigs/visual_mapping_simulation.toml \
  --protocol-config config/protocols/drifting_gratings.smoke.toml \
  --output-root /tmp/rpi-vstim-sim
```

Retinotopy uses the same `preview`, `build-cache`, and `run` progression. A run
requires a prebuilt cache matching the selected rig and protocol configuration.
Fake-display completion is software testing, not Pi physical validation.

## Building additional protocols or task repositories

Protocols can be added to this repository, or a specialized task such as
Go/NoGo can live in a separate repository based on the same engine concepts.
Either way, reuse the tested KMS, camera, event, storage, and audio services
instead of creating parallel timing-critical implementations.

```text
                         rpi_rig_monitor
                                |
                  common operator-control contract
                         /                 \
                        /                   \
          rpi_vstim_suite              specialized task repo
          visual protocols                  Go/NoGo
```

[`rpi_rig_monitor`](https://github.com/hung-lo/rpi_rig_monitor) can control any task that
follows the [operator-control contract](docs/operator_control_protocol_adapter.md), as natural
images, spout training, and reward conditioning do. The task does not have to be merged into
this repository. See [contribution guidance](CONTRIBUTING.md).

## Licensing

Except where otherwise noted, original `rpi_vstim_suite` source code is
licensed under [BSD-3-Clause](LICENSE). The included Stringer natural-image
stimuli are derived from the Janelia Figshare dataset
[10.25378/janelia.6845348](https://doi.org/10.25378/janelia.6845348) and are
licensed separately under [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/).
The NonCommercial restriction applies to those image assets. See the [asset
README](assets/natural_images/stringer_natimg2800_center_crop/README.md) and
[third-party notices](THIRD_PARTY_NOTICES.md) for attribution, transformations,
and citation details.

## Internal lab setup

Use Python `>=3.13,<3.14`, install system-level Pi dependencies for the
services you use, select a reviewed rig profile, and run `doctor` before a
hardware session. Historical validation records remain in
[docs/hardware](docs/hardware/); current rig wiring and unresolved apparatus
tasks are summarized in [docs/pi5_rig.md](docs/pi5_rig.md).
