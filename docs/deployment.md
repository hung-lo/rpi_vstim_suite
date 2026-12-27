# Deployment

One Pi 5 runs an experiment, with its screen, two local cameras, and valves. SSH is used to
install and inspect it, not to control cameras or move video. Sessions are written to the
SSD at `/mnt/behavbox_ssd/sessions` (see [storage](storage.md)); the wiring is in
[current Pi 5 rig](pi5_rig.md).

There are two ways to install the code on the Pi. Use one of them for a rig.

## A Git checkout

This is how the current rig was set up: a clone in `/home/pi/rpi_vstim_suite`, as in
[getting started](getting_started.md). To update it:

```bash
git pull
make -C native/kms_display
rpi-vstim doctor --config config/rigs/pi5_natural_image_demo.example.toml
```

Note the commit (`git rev-parse HEAD`) before you update, so that you can go back to it.

## Versioned releases

These scripts keep each version in a folder of its own, so that going back takes one
command. They have been tested against a pretend Pi, **not on the real one yet**. They do
not touch an existing checkout, sessions, mouse files, or settings.

```text
~/rpi_vstim_releases/releases/<commit>/   one complete copy of the code each
~/rpi_vstim_releases/current              link to the version in use
```

1. On a new Pi, run `scripts/bootstrap_pi5.sh`. It reports what is missing and prints the
   install command, but installs nothing.
2. On your computer, commit your changes and run `scripts/deploy_pi5.sh --dry-run`, then
   `scripts/deploy_pi5.sh`. It runs the tests, copies the commit, and installs it. The new
   version is used only after it built and passed a simulated session on the Pi.
3. On the Pi, start sessions with `~/rpi_vstim_releases/current/.venv/bin/rpi-vstim`.

Keep rig profiles outside the release folders, for example in `~/.config/rpi_vstim/`. Paths
in a profile are relative to the profile, so write absolute paths there.

[Rollback](rollback.md) explains how to go back.

## Other scripts

- `scripts/audit_pi5.sh` reads the state of the Pi; `scripts/collect_hardware_report.sh`
  saves that in a dated file that Git ignores.
- `scripts/sync_monitor_assets.sh <user@monitor:/path>` copies the natural images to the
  separate monitor Pi, which shows them by file name.
