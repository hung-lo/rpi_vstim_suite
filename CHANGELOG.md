# Changelog

## Unreleased

- Interrupted natural-image sessions keep the onset times of everything already
  shown, and `kill` or a dropped SSH connection now finalizes the session like
  Ctrl-C. A failed display or audio device keeps the trace as well.
- Ctrl-C no longer marks good camera recordings as failed, and verbose camera
  output can no longer block a recording.
- CI installs Pillow and uses a fixed set of lint rules.
- Added Phase 00 repository/package skeleton and source inventory.
- Added SSD-independent display-role configuration, strict DRM mode selection,
  read-only display-probe plumbing, storage-path inspection, and stable camera
  identity resolution. Production storage and hardware page-flip acceptance
  remain deferred.
- Added the direct-libdrm standalone KMS probe, bounded native test-pattern
  page flips, timing summaries, photodiode patch plumbing, and explicit native
  KMS CLI commands. Hardware modeset acceptance remains blocked by the active
  labwc DRM owner.
