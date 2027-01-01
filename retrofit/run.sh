#!/usr/bin/env bash
# usage: run.sh FILE SHA256 check [DISPLAY] -- SSH_ARGUMENT...
#        run.sh FILE SHA256 apply DISPLAY -- SSH_ARGUMENT...
# Runs the file that make.py made on one instance: one connection, no second try. SHA256 is what make.py printed, and
# the arguments for ssh end with the destination. Exits with the file's status (see its head), or with ssh's 255.
set -euo pipefail

usage() {
  sed -n '2,5s/^# //p' "$0" >&2
  exit 12
}

(($# >= 5)) || usage
file=$1 sum=$2
shift 2
remote=
while (($#)) && [[ $1 != -- ]]; do
  # quoted for the shell of the instance's user
  remote+=" '${1//\'/\'\\\'\'}'"
  shift
done
(($# >= 2)) || usage
shift
printf '%s  %s\n' "$sum" "$file" | sha256sum -c --quiet || exit 13
deliver=$(grep -v '^#' "$(dirname "$0")/deliver.sh" | tr '\n' ' ')
exec ssh -T -o ConnectionAttempts=1 "$@" "sh -c '$deliver' retrofit $sum$remote" <"$file"
