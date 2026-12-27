#!/usr/bin/env bash
# Copy the committed code to the Pi 5 as a new release, and install it there.
# Usage: scripts/deploy_pi5.sh [--dry-run] [--allow-dirty] [--skip-tests] [user@host]
#
# Only committed files are sent. Nothing on the Pi is deleted or overwritten: each commit
# gets its own folder, and the release in use changes only after the new one passed its checks.
set -euo pipefail

target="pi@10.42.84.10"
dry_run=false
allow_dirty=false
skip_tests=false
for argument in "$@"; do
    case "$argument" in
        --dry-run) dry_run=true ;;
        --allow-dirty) allow_dirty=true ;;
        --skip-tests) skip_tests=true ;;
        -*) echo "usage: $0 [--dry-run] [--allow-dirty] [--skip-tests] [user@host]" >&2; exit 2 ;;
        *) target="$argument" ;;
    esac
done

cd "$(dirname "${BASH_SOURCE[0]}")/.."
commit="$(git rev-parse HEAD)"

if [ -n "$(git status --porcelain)" ] && ! $allow_dirty; then
    echo "error: there are uncommitted changes, which would not be deployed." >&2
    echo "Commit them, or use --allow-dirty to deploy commit ${commit:0:12} without them." >&2
    exit 1
fi

on_pi() {
    # Unknown or changed host keys are refused: connect once by hand to accept a new Pi.
    ssh -F /dev/null -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=yes \
        "$target" "$@"
}

echo "checking $target"
on_pi 'set -e
grep -q "Raspberry Pi 5" /proc/device-tree/model || { echo "error: this is not a Pi 5" >&2; exit 1; }
if pgrep -x kms_probe >/dev/null; then
    echo "error: a display session is running" >&2
    exit 1
fi
for tool in python3 make cc pkg-config; do
    command -v "$tool" >/dev/null || { echo "error: $tool is missing; see bootstrap_pi5.sh" >&2; exit 1; }
done' || { echo "error: $target is not reachable or not ready; nothing was changed" >&2; exit 1; }

if ! $skip_tests; then
    "${PYTHON:-python3}" -m pytest -q
fi

if $dry_run; then
    echo "dry run: commit $commit would be installed on $target"
    exit 0
fi

echo "copying commit $commit"
git archive --format=tar "$commit" | on_pi "set -e
root=\"\${RPI_VSTIM_RELEASE_ROOT:-\$HOME/rpi_vstim_releases}/releases\"
mkdir -p \"\$root\"
incoming=\"\$(mktemp -d \"\$root/.incoming-XXXXXX\")\"
tar -xf - -C \"\$incoming\"
echo $commit >\"\$incoming/.source-commit\"
chmod 755 \"\$incoming\"
if [ -e \"\$root/$commit\" ]; then
    # The same commit was copied before; keep that copy.
    rm -rf \"\$incoming\"
else
    mv \"\$incoming\" \"\$root/$commit\"
fi"
on_pi "\"\${RPI_VSTIM_RELEASE_ROOT:-\$HOME/rpi_vstim_releases}/releases/$commit/scripts/install_release.sh\" $commit"
