#!/usr/bin/env bash
# Install a release that deploy_pi5.sh copied to this Pi, test it, then start using it.
# The release in use before stays installed, and stays in use if anything here fails.
set -euo pipefail

scripts="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$scripts/release_common.sh"

[ $# -eq 1 ] || fail "usage: $0 <commit>"
commit="$1"
require_commit "$commit"
release="$release_root/releases/$commit"
[ -d "$release" ] || fail "$release does not exist; use scripts/deploy_pi5.sh to copy it"
refuse_during_session

cd "$release"
python3 -c 'import sys; sys.exit(sys.version_info[:2] != (3, 13))' || fail "Python 3.13 is needed"
[ -d .venv ] || python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install --quiet --no-build-isolation --no-deps -e .
make -C native/kms_display all

# A short session without hardware: no screen, no valve, and nothing in the real data folder.
smoke="$(mktemp -d)"
trap 'rm -rf "$smoke"' EXIT
.venv/bin/rpi-vstim spout-training run --simulate --bait-mode none --max-rewards 1 \
    --mouse-id smoke --session-id smoke --output-root "$smoke" >/dev/null ||
    fail "the simulated session failed; the release in use was not changed"
check_release "$commit"

before="$(current_commit)"
switch_to "$commit"
if [ -n "$before" ] && [ "$before" != "$commit" ]; then
    echo "to go back: $release_root/current/scripts/rollback_release.sh $before"
fi
