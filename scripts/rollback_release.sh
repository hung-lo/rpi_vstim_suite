#!/usr/bin/env bash
# Go back to a release that is still installed on this Pi. Data and settings are not touched.
# Usage: rollback_release.sh [commit]    (default: the release in use before this one)
set -euo pipefail

scripts="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$scripts/release_common.sh"

[ $# -le 1 ] || fail "usage: $0 [commit]"
if [ $# -eq 1 ]; then
    commit="$1"
elif [ -f "$release_root/previous" ]; then
    commit="$(cat "$release_root/previous")"
else
    fail "no earlier release is recorded in $release_root"
fi
require_commit "$commit"
[ "$commit" != "$(current_commit)" ] || fail "release $commit is already in use"
refuse_during_session
check_release "$commit"
switch_to "$commit"
