#!/usr/bin/env bash
# Copy the natural images to the separate monitor Pi, which shows them by file name.
# Usage: scripts/sync_monitor_assets.sh [--dry-run] <user@monitor:/path/to/images>
#
# The address has no default, because it is a machine setting. Files are added or updated,
# never deleted. Do not run it during a session: it uses the network and the disk.
set -euo pipefail

options=(--archive --checksum --itemize-changes)
if [ "${1:-}" = "--dry-run" ]; then
    options+=(--dry-run)
    shift
fi
if [ $# -ne 1 ] || [[ "$1" != *:* && "$1" != /* ]]; then
    echo "usage: $0 [--dry-run] <user@monitor:/path/to/images>" >&2
    exit 2
fi

cd "$(dirname "${BASH_SOURCE[0]}")/../assets/natural_images/stringer_natimg2800_center_crop"
exec rsync "${options[@]}" --include='*.png' --include='MANIFEST.sha256' --include='*.md' \
    --exclude='*' ./ "${1%/}/"
