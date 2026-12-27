# Going back to an earlier version

Going back changes only the code. Sessions, mouse files, calibrations, and settings stay.

**Versioned releases:** on the Pi, run

```bash
~/rpi_vstim_releases/current/scripts/rollback_release.sh
```

It returns to the version used before, or to the commit you name. It refuses during a
session, and when the earlier version fails `rpi-vstim doctor`.

**Git checkout:** in the checkout on the Pi, switch to the commit you noted before the
update, and build the display program of that version:

```bash
git switch --detach <commit>
make -C native/kms_display
```

Keep the older Pi 4 setups usable until the Pi 5 has passed display acceptance, water
delivery without an animal, one real session without reward, and at least three reward
sessions without unexplained problems.
