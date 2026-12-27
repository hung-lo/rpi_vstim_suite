#!/usr/bin/env bash
# Save what audit_pi5.sh reads from the Pi in a dated file. Read-only on the Pi.
# Usage: scripts/collect_hardware_report.sh [user@host] [output-file]
#
# The default file name matches docs/hardware/*_local.*, which Git ignores: the report holds
# host names and addresses, so look through it before you publish it.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
target="${1:-pi@10.42.84.10}"
output="${2:-docs/hardware/pi5_report_$(date +%Y-%m-%d_%H%M%S)_local.txt}"
[ ! -e "$output" ] || { echo "error: $output exists" >&2; exit 1; }

partial="$output.partial"
trap 'rm -f "$partial"' EXIT
scripts/audit_pi5.sh "$target" >"$partial"
mv "$partial" "$output"
echo "$output"
