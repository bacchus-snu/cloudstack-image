#!/usr/bin/env bash
# usage: install-guest.sh ACTION ROOT STAGE DISPLAY [MODE PATH]...
# The one list of the files that an image or an instance carries.
#   compose       writes every file to STAGE, at its path in ROOT, and nothing to ROOT
#   install       as compose, then puts the files into ROOT
#   install-live  as install, for a ROOT that need not have zsh
# Files named by MODE PATH are the caller's, already in STAGE, and are handled like the others.
# Prints "MODE STATE PATH" for every file. STATE is how ROOT had it before: absent, same, or other (content, mode,
# owner or kind). MODE is "append" for a file of a package that gets lines added.
# ROOT is empty for the running system. A file that is the same already is not written, and the others appear whole:
# a reader sees the old file or the new one.
set -euo pipefail

ACTION=$1 ROOT=$2 STAGE=$3 DISPLAY_TEXT=$4
shift 4
case $ACTION in
  compose | install | install-live) ;;
  *)
    echo "install-guest.sh: unknown action $ACTION" >&2
    exit 2
    ;;
esac
SOURCE_DIR=$(cd "$(dirname "$0")" && pwd)
GUEST_DIR="$SOURCE_DIR/guest"
ZPROFILE=/etc/zsh/zprofile

FILES=()
write() { # PATH, content on standard input
  mkdir -p "$(dirname "$STAGE$1")"
  cat >"$STAGE$1"
}
guest() { # MODE PATH FILE_IN_GUEST_DIR
  write "$2" <"$GUEST_DIR/$3"
  FILES+=("$1" "$2")
}

# The drop-ins and the defaults file replace what these two units run with, so nothing is installed if a package
# starts them differently. Only compose takes a unit that is not there: its package may come later.
require_line() { # FILE_IN_ROOT LINE
  local found
  if [[ $ACTION == compose && ! -e $ROOT$1 ]]; then
    return
  fi
  found=$(grep '^ExecStart=' "$ROOT$1") || true
  if [[ $found != "$2" ]]; then
    echo "$1: expected '$2', found '$found'" >&2
    exit 1
  fi
}

state() { # MODE PATH
  local target=$ROOT$2
  if [[ ! -e $target && ! -L $target ]]; then
    echo absent
  elif [[ -f $target && ! -L $target ]] && cmp -s "$STAGE$2" "$target" &&
    [[ $(stat -c '%a %u:%g' "$target") == "$1 $(id -u):$(id -g)" ]]; then
    echo same
  else
    echo other
  fi
}

replace() { # NEW TARGET
  mv -fT "$1" "$2" || {
    rm -f "$1"
    exit 1
  }
}

new_name() { # TARGET
  echo "$(dirname "$1")/.$(basename "$1").snucse-new"
}

put() { # MODE PATH
  local new
  new=$(new_name "$ROOT$2")
  install -D -m "$1" "$STAGE$2" "$new" || {
    rm -f "$new"
    exit 1
  }
  replace "$new" "$ROOT$2"
}

has_zprofile_line() {
  tail -n 1 "$GUEST_DIR/zprofile" | grep -qxFf - "$ROOT$ZPROFILE"
}

append_zprofile() {
  local new
  new=$(new_name "$ROOT$ZPROFILE")
  {
    cp -a "$ROOT$ZPROFILE" "$new" &&
      { [[ -z $(tail -c 1 "$new") ]] || echo >>"$new"; } &&
      cat "$GUEST_DIR/zprofile" >>"$new"
  } || {
    rm -f "$new"
    exit 1
  }
  replace "$new" "$ROOT$ZPROFILE"
}

require_line /usr/lib/systemd/system/nvidia-dcgm-exporter.service \
  'ExecStart=/usr/bin/dcgm-exporter -f /etc/dcgm-exporter/default-counters.csv'
# shellcheck disable=SC2016 # $ARGS is systemd's to expand
require_line /usr/lib/systemd/system/prometheus-node-exporter.service \
  'ExecStart=/usr/bin/prometheus-node-exporter $ARGS'

if [[ $ACTION == install && ! -f $ROOT$ZPROFILE ]]; then
  echo "$ZPROFILE: not there" >&2
  exit 1
fi

# In this order a unit comes after the files it needs.
guest 644 /etc/snucse-cloud/metrics-policy.txt metrics-policy.txt
printf '%s\n' "$DISPLAY_TEXT" | write /etc/snucse-cloud/image
FILES+=(644 /etc/snucse-cloud/image)
guest 755 /usr/local/bin/snucse-banner snucse-banner
guest 644 /etc/profile.d/snucse-banner.sh snucse-banner.sh

# Instruction files at the system-wide paths that the tools document:
# Claude Code, Amp and Windsurf.
guest 644 /etc/claude-code/CLAUDE.md metrics-policy.txt
guest 644 /etc/ampcode/AGENTS.md metrics-policy.txt
printf -- '---\ntrigger: always_on\n---\n\n' | cat - "$GUEST_DIR/metrics-policy.txt" |
  write /etc/windsurf/rules/snucse-cloud.md
FILES+=(644 /etc/windsurf/rules/snucse-cloud.md)

guest 755 /usr/local/bin/gpu-present gpu-present
guest 755 /usr/local/bin/gpu-processes gpu-processes
guest 644 /etc/tmpfiles.d/snucse-cloud.conf tmpfiles.conf
guest 644 /etc/default/prometheus-node-exporter prometheus-node-exporter.default
guest 644 /etc/vmagent/scrape.yml scrape.yml
sh "$SOURCE_DIR/dcgm-counters.sh" "$ROOT/etc/dcgm-exporter/default-counters.csv" |
  cat "$GUEST_DIR/notice" - | write /etc/dcgm-exporter/counters.csv
FILES+=(644 /etc/dcgm-exporter/counters.csv)
for unit in nvidia-dcgm nvidia-dcgm-exporter prometheus-node-exporter; do
  guest 644 "/etc/systemd/system/$unit.service.d/snucse-cloud.conf" "$unit.conf"
done
guest 644 /etc/systemd/system/gpu-processes.service gpu-processes.service
guest 644 /etc/systemd/system/vmagent.service vmagent.service
FILES+=("$@")

for ((i = 0; i < ${#FILES[@]}; i += 2)); do
  mode=${FILES[i]} path=${FILES[i + 1]}
  before=$(state "$mode" "$path")
  if [[ $ACTION != compose && $before != same ]]; then
    put "$mode" "$path"
  fi
  printf '%s %s %s\n' "$mode" "$before" "$path"
done

if [[ -f $ROOT$ZPROFILE ]]; then
  before=same
  if ! has_zprofile_line; then
    before=absent
    if [[ $ACTION != compose ]]; then
      append_zprofile
    fi
  fi
  printf 'append %s %s\n' "$before" "$ZPROFILE"
fi
