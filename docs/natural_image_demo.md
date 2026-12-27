# Real natural-image demo

The first integrated real-Pi demonstration is intentionally a composition of
the existing natural-image planner, continuous leased KMS renderer, dual lick
monitor, camera supervisor, session output, and bounded event handoff. It is a
demo/validation runner, not the final production animal-data session runner.

The checkout contains the 2,800-image corpus at
`assets/natural_images/stringer_natimg2800_center_crop/`, which is the path
used by the Pi 5 profile. Its source, verified transformations, CC BY-NC 4.0
license, and citation requirements are documented in the
[asset README](../assets/natural_images/stringer_natimg2800_center_crop/README.md).

On the production Pi, the bundled profile writes directly to the mounted NVMe
filesystem at `/mnt/behavbox_ssd/sessions` (not to the checkout or SD card):

```text
rpi-vstim natural-images run \
  --mouse-id example_mouse \
  --output-root /mnt/behavbox_ssd/sessions \
  --licks \
  --cameras \
  --camera-preview
```

The default demo configuration is
`config/rigs/pi5_natural_image_demo.example.toml`. It selects 20 images from
the real 2,800-image corpus using the existing `natural_legacy_plain` plan and
the existing `crop` preparation policy. Use `--image-count 2800` for the full
corpus; that is a long run. No reward calibration or reward output is loaded.

Display and GPIO policy:

- HDMI-A-2 / DRM connector 42 is the leased stimulus display.
- HDMI-A-1 / DRM connector 33 remains compositor-owned for the camera monitor.
- Only BCM26 (`lick_left`) and BCM27 (`lick_right`) are acquired.
- Raw lick edges and classified licks are separate `LICK_RAW_EDGE` and `LICK`
  records. GPIO15, GPIO23, GPIO9, and every reward/vacuum/airpuff/trigger line
  remain untouched.

Both cameras record with stable topology identities at 640x480, 30 fps, H.264,
and no raw stream. With `--camera-preview`, the same `rpicam-vid` processes use
the installed native preview option:

```text
camera 0: --preview 0,0,512,384
camera 1: --preview 512,0,512,384
```

The preview is operator-only and non-scientific. It does not take KMS/DRM
ownership of HDMI-A-1. Recording takes priority over preview. The optional
rpicam ROI/crop feature is intentionally deferred; the demo does not add a
software crop, decoder, or re-encoder path.

Each session is written below the explicit output root in the config (or its
`--output-root` override) and
contains the current repository artifacts, including `plan.json`,
`asset_manifest.json`, `camera_manifest.json`, `display_results.json`,
`provenance.json`, and `final_status.json`. The authoritative integrated event
timeline is `events.jsonl`. Every event contains `schema_version`, `event`,
`session_id`, UTC ISO-8601 `utc_time`, derived `utc_ns`, source/authoritative
`monotonic_ns`, and `session_elapsed_s`. The first records include `SESSION_START`
and `CLOCK_SYNC`.

Lick timestamps are the lgpio alert timestamps. Display boundary records use
the retained DRM callback timestamp trace when available, with an explicit
fallback marker if only a planned timestamp can be derived. Camera lifecycle
records do not claim per-frame timing; detailed recording status belongs in
`camera_manifest.json`.

Ctrl-C, `kill`, or a dropped SSH connection stops the KMS sequence, restores the
stimulus display, releases both lick callbacks, reaps both camera processes,
flushes the bounded event writer, and finalizes the session as `INTERRUPTED`. A
clean second run should be possible immediately. Run under `nohup` or `tmux` if
the session should continue after SSH disconnects.

An interrupted session keeps the onsets of everything already shown. An image cut
off partway has an `IMAGE_ONSET` and a `STIMULUS_TRUNCATED` event but no
`IMAGE_OFFSET`, and its `display_results.jsonl` record has `aborted: true`. Repeated
Ctrl-C is ignored while the session is being saved.

The runner now accepts direct SSD session output. Optical photodiode timing and
the broader production-session protocol remain separate validation gates.

## Camera recording verification

At normal shutdown each rpicam MP4 receives a bounded metadata-only `ffprobe`
check with a five-second per-camera timeout. It requires a file of at least
1 KiB, a readable MP4 container and video stream, the requested codec and
dimensions, sensible frame-rate and timestamp metadata, and a positive media
duration consistent with the camera process lifetime. When display timing and
camera lifecycle timestamps are available, it also checks that camera output
was ready before the first KMS presentation, remained active through the last
presentation, and has enough media duration to cover that interval. Failed
checks fail a required-camera session; the manifest records the check method,
result, and coverage evidence. This uses lifecycle bounds and container
duration; it does not invent camera-frame timestamps.

The normal verifier does not decode or count every frame, so `recorded` means
the bounded production checks passed, not that every encoded frame was proven
perfect. For a later exhaustive frame-count probe, run:

```text
cd /home/pi/rpi_vstim_suite
PYTHONPATH=src python3 -m rpi_vstim inspect-session \
  /mnt/behavbox_ssd/sessions/<session-id> --deep-camera-qc --json
```

`inspect-session` always performs the fast checks read-only. The explicit
`--deep-camera-qc` option adds full-file `ffprobe -count_frames` scans and can
take a long time; it never rewrites the session artifacts. A long recording
is no longer marked `recorded_unverified` just because this optional scan was
not run or exceeded the old shutdown timeout.

## Production storage policy

`/mnt/behavbox_ssd/sessions` is validated before the runner creates session
artifacts or acquires KMS, cameras, or GPIO. It must be a writable mount of
`/dev/nvme0n1p1`, formatted as ext4 with UUID
`18d6cbdf-378a-4b0a-a3fb-15c23b4eeb99`, and have at least 20 GiB free. A failed
check aborts; it never falls back to `demo_sessions`, `/tmp`, the home
directory, or the SD card. Storage identity and free space are captured at
session start and end in `provenance.json` and `final_status.json`.
