# Shared by install_release.sh and rollback_release.sh; not meant to be run by itself.
#
# Releases live beside, never inside, a Git checkout that the rig may be using:
#   $RPI_VSTIM_RELEASE_ROOT/releases/<commit>/   one complete copy of the code each
#   $RPI_VSTIM_RELEASE_ROOT/current              link to the release in use
#   $RPI_VSTIM_RELEASE_ROOT/previous             commit that was in use before
# Sessions, mouse files, calibrations, and ~/.config/rpi_vstim are never touched.

release_root="${RPI_VSTIM_RELEASE_ROOT:-$HOME/rpi_vstim_releases}"

fail() {
    echo "error: $*" >&2
    exit 1
}

require_commit() {
    [[ "$1" =~ ^[0-9a-f]{40}$ ]] || fail "expected a full 40-character commit, got '$1'"
}

current_commit() {
    if [ -L "$release_root/current" ]; then
        basename "$(readlink "$release_root/current")"
    fi
}

# A session must not have its code replaced, or its timing disturbed by a build.
refuse_during_session() {
    if pgrep -x kms_probe >/dev/null 2>&1; then
        fail "a display session is running; try again when it has ended"
    fi
}

check_release() {
    local command="$release_root/releases/$1/.venv/bin/rpi-vstim"
    [ -x "$command" ] || fail "release $1 is not installed"
    "$command" doctor >/dev/null || fail "release $1 failed 'rpi-vstim doctor'"
}

switch_to() {
    local before
    before="$(current_commit)"
    ln -sfn "releases/$1" "$release_root/current.new"
    # Renaming replaces the old link in one step, so `current` always exists.
    python3 -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' \
        "$release_root/current.new" "$release_root/current"
    if [ -n "$before" ] && [ "$before" != "$1" ]; then
        echo "$before" >"$release_root/previous"
    fi
    echo "in use: $release_root/current -> releases/$1"
}
