#!/usr/bin/env bash
# Check that a new Pi 5 has what this project needs. Run it on the Pi.
# It creates ~/.config/rpi_vstim and the release folder, and installs nothing: it prints the
# command for missing packages, so that you decide about changes to the system.
set -euo pipefail

packages=()
problems=0

need_command() {
    command -v "$1" >/dev/null 2>&1 || packages+=("$2")
}

need_module() {
    python3 -c "import $1" >/dev/null 2>&1 || packages+=("$2")
}

problem() {
    echo "problem: $*"
    problems=$((problems + 1))
}

grep -q "Raspberry Pi 5" /proc/device-tree/model 2>/dev/null || problem "this is not a Raspberry Pi 5"
python3 -c 'import sys; sys.exit(sys.version_info[:2] != (3, 13))' 2>/dev/null ||
    problem "Python 3.13 is needed (Debian 13 / Raspberry Pi OS Trixie)"

need_command cc build-essential
need_command make build-essential
need_command pkg-config pkg-config
need_command ffprobe ffmpeg
need_command rpicam-vid rpicam-apps
need_module ensurepip python3-venv
need_module setuptools python3-setuptools
need_module lgpio python3-lgpio
need_module PIL python3-pil
need_module numpy python3-numpy
if command -v pkg-config >/dev/null 2>&1; then
    pkg-config --exists libdrm || packages+=(libdrm-dev)
fi

for group in gpio video; do
    id -nG | tr ' ' '\n' | grep -qx "$group" || problem "user $(id -un) is not in group '$group'"
done
findmnt /mnt/behavbox_ssd >/dev/null 2>&1 ||
    problem "/mnt/behavbox_ssd is not mounted; see docs/storage.md"

mkdir -p "$HOME/.config/rpi_vstim" "${RPI_VSTIM_RELEASE_ROOT:-$HOME/rpi_vstim_releases}/releases"

if [ ${#packages[@]} -gt 0 ]; then
    missing="$(printf '%s\n' "${packages[@]}" | sort -u | tr '\n' ' ')"
    echo "missing packages; to install them:"
    echo "  sudo apt install ${missing% }"
    exit 1
fi
[ "$problems" -eq 0 ] || exit 1
echo "this Pi is ready"
