#!/bin/sh
# Usage: dcgm-counters.sh DEFAULT_COUNTERS
# Prints the exporter's default counter list with the SM profiling fields
# enabled. Fails unless exactly those two lines change.
set -eu
out=$(mktemp)
trap 'rm -f "$out"' EXIT
awk '/^# DCGM_FI_PROF_SM_(ACTIVE|OCCUPANCY),/ { sub(/^# /, ""); split($0, field, ","); n[field[1]]++ }
  { print }
  END { exit !(n["DCGM_FI_PROF_SM_ACTIVE"] == 1 && n["DCGM_FI_PROF_SM_OCCUPANCY"] == 1) }' "$1" >"$out" || {
  echo "$1 does not list both SM fields as comments" >&2
  exit 1
}
changed=$(diff "$1" "$out" | grep -c '^>') || true
if [ "$changed" != 2 ]; then
  echo "enabling the SM fields would change $changed lines of $1" >&2
  exit 1
fi
cat "$out"
