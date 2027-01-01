#!/usr/bin/env bash
# Brings an instance made from an older GPU image to the usage collection that a new image carries.
# usage, as root:  FILE check [DISPLAY]  |  FILE apply DISPLAY
#   check  changes nothing and prints what apply would do, or why it would refuse.
#   apply  does it, or changes nothing, or stops, undoes what it can and says in its last line where it stopped.
# DISPLAY is the image's display text, which the login notice shows.
# Exit status, none of them one of sudo's or ssh's:
#   0   apply: done or nothing to do; check: nothing to do
#   3   check: apply would make changes
#   10  refused: nothing was changed
#   11  apply stopped after it had begun to change something
#   12  wrong use: arguments, not root, or read from standard input
#   13  (from the command that delivers this file) it did not arrive whole
# Made by retrofit/make.py, which also prints how to run it: the file in the repository is its template.
set -Eeuo pipefail

# Constants of the shipped file. Only make.render(), called by the tests, gives them other values.
ROOT=
PATH=/usr/sbin:/usr/bin:/sbin:/bin
RUNTIME_PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/sbin:/usr/local/bin:/snap/bin
IDENTITY='@IDENTITY@'
METRICS_URL='@METRICS_URL@'
# "sha256  path" of the files that the older builds of the image wrote
OLD_FILES='@OLD_FILES@'

# In it: record; files (sha256 and path of all we wrote); and, while a run is not finished, pending (services to
# restart), saved and before/ (what the files were), installing (packages that were absent), directories (what the
# packages' scripts may take along).
STATE=/etc/snucse-cloud/retrofit
TOKEN_STEP=/usr/local/lib/snucse-cloud/metrics-token
TOKEN_UNIT=snucse-metrics-token
VMAGENT_SETTINGS=/etc/default/vmagent
NODE_DEFAULTS=/etc/default/prometheus-node-exporter
# what the node exporter's start reads beside its unit; the image's list decides the contents
EXPORTER_FILES=("$NODE_DEFAULTS" /etc/tmpfiles.d/snucse-cloud.conf
  /etc/systemd/system/prometheus-node-exporter.service.d/snucse-cloud.conf)
PACKAGES=(prometheus-node-exporter python3-pynvml)
# whose triggers their files set off
OUR_TRIGGERS=(man-db)
ENABLED=(nvidia-dcgm nvidia-dcgm-exporter prometheus-node-exporter gpu-processes vmagent "$TOKEN_UNIT")
# in the order of restarts: what vmagent scrapes comes before vmagent. nvidia-dcgm is not one of them.
SERVICES=(prometheus-node-exporter nvidia-dcgm-exporter gpu-processes vmagent)
# where a unit file or a drop-in comes before the packages' own
UNIT_DIRECTORIES=(/etc/systemd/system.control /run/systemd/system.control /run/systemd/transient
  /etc/systemd/system /run/systemd/system /usr/local/lib/systemd/system)
PROMETHEUS_DIRECTORIES=(/var/lib/prometheus /var/log/prometheus)
WORK_PARENT=/var/tmp
# MiB that must be free: for package lists and a cache of our own, and for the packages (17 MiB) and our files
WORK_SPACE=600
SPACE=200

WORK=
PHASE=   # what finish has to do: empty (nothing), changing (undo it), else say where it stopped: removing, services
TOUCHED= # set once the instance is not as it was
STEP=
DISPLAY_TEXT=
MISSING=()  # packages to install
LISTED=()   # MODE STATE PATH of every file, from the installer
CHANGED=()  # paths whose content or mode changes
TO_ENABLE=()
PENDING=()  # services to restart
REASONS=()  # why nothing may be changed
GPU_WORK=    # the processes on a GPU that this run leaves running
WORK_RECORDED=
SAVED=()    # paths that put_back can put back
CREATED=()  # of these, the paths that did not exist
MADE=()     # directories that did not exist, the outer before the inner
ENABLED_NOW=()
INSTALLING=() # packages that this run is to answer for, or that a run which was cut off left half installed
STILL=()      # of these, the ones that could not be removed
TRIGGERED=()  # packages whose pending triggers are all that is wrong with the package system
OWED=()       # restarts that were owed before this run
EARLIER=()    # paths that a run which was cut off had saved
RELOADED=     # when systemd last read its units anew because of this run
RELOADED_AT=0 # the same in hundredths of a second since the boot, as processes' starts are counted
WARNINGS=()   # containers that run through such a reload
CLOSING=      # the last line
EDITED=       # vmagent's settings are neither the older boot hook's nor the boot step's
CURRENT=
INCOMPLETE=
FAILED= # the command that ended the run, where no message of ours says why

# The session that carries the output may be gone: that must not stop a change half-way. Descriptor 8 is that output,
# as a signal can lead here from the middle of a command whose own output goes to a file.
say() { { printf '%s\n' "$*" >&8; } 2>/dev/null || :; }

record() {
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >>"$ROOT$STATE/record"
  say "$*"
}

has() { # WORD WORD...
  local word=$1 other
  shift
  for other; do
    [[ $other != "$word" ]] || return 0
  done
  return 1
}

refuse() { has "$1" ${REASONS[@]+"${REASONS[@]}"} || REASONS+=("$1"); }
refused() { ((${#REASONS[@]} > 0)); }

package_state() { # PACKAGE: empty when it is absent, in every form
  local status
  # shellcheck disable=SC2016 # dpkg-query's format
  status=$(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null) || :
  [[ $status == not-installed ]] || echo "$status"
}

installed() { [[ $(package_state "$1") == installed ]]; } # on hold or not

there() { [[ -e $ROOT$1 || -L $ROOT$1 ]]; }

first_line() { # TEXT
  local line=
  read -r line <<<"$1" || :
  echo "$line"
}

unpack() { # DIRECTORY: the files that this one carries below its last function
  mkdir -p "$1/guest"
  awk -v directory="$1" '
    /^#@ / { file = directory "/" substr($0, 4); next }
    /^#[|]/ { print substr($0, 3) >file }
  ' "$SELF"
}

this_is_our_image() {
  [[ -f $ROOT/usr/local/bin/vmagent && -x $ROOT/usr/local/bin/vmagent ]] ||
    refuse "not an instance of our GPU images: no /usr/local/bin/vmagent"
  grep -qs '^vmagent:' "$ROOT/etc/passwd" || refuse "not an instance of our GPU images: no user vmagent"
  installed datacenter-gpu-manager-exporter ||
    refuse "not an instance of our GPU images: no package datacenter-gpu-manager-exporter"
}

in_our_namespaces() { # PROCESS: it shares the process and the control group namespace of the instance's first process
  local kind ours theirs
  for kind in pid cgroup; do
    ours=$(readlink "$ROOT/proc/1/ns/$kind" 2>/dev/null) || return 1
    theirs=$(readlink "$ROOT/proc/$1/ns/$kind" 2>/dev/null) || return 1
    [[ -n $ours && $ours == "$theirs" ]] || return 1
  done
}

# A reload of systemd can take the GPU from the processes of a container: their access is a rule that the
# container's maker added and systemd does not know. Work in the instance's own namespaces has no such rule and
# goes on; the exporter's restart and the collector only read the cards. GPU_WORK names that work.
gpu_work_is_in_the_open() {
  local answer work process contained=
  GPU_WORK=
  sh "$WORK/source/guest/gpu-present" "$ROOT/sys/bus/pci/devices" || return 0
  if ! answer=$(timeout -k 10 60 nvidia-smi -q -x 2>&1); then
    refuse "nvidia-smi fails: $(first_line "$answer"). If the driver was upgraded, the instance needs a reboot first"
  elif [[ $answer != *"<gpu "* || $answer == *"<processes>N/A"* ]]; then
    refuse "cannot tell whether GPU work runs: nvidia-smi lists no GPU or no processes"
  else
    # one tag to a line; <accounted_processes> has pids as well, of work that has ended
    work=$(awk '
      /<processes>/ { running = 1 }
      /<\/processes>/ { running = 0 }
      running && /<pid>/ { gsub(/[^0-9]/, ""); print }
    ' <<<"${answer//></>$'\n'<}" | sort -nu)
    for process in $work; do
      # one that ended since the answer is no work
      [[ -e $ROOT/proc/$process ]] || continue
      if in_our_namespaces "$process"; then
        GPU_WORK+="$process "
      else
        contained+="$process "
      fi
    done
    [[ -z $contained ]] ||
      refuse "GPU work runs in a container or in namespaces of its own, processes: $contained"
  fi
}

print_work() {
  [[ -z $GPU_WORK ]] || say "note     GPU work runs and is left running, processes: $GPU_WORK"
}

record_work() { # once for each set of processes
  [[ -z $GPU_WORK || $GPU_WORK == "$WORK_RECORDED" ]] || record "GPU work runs and is left running, processes: $GPU_WORK"
  WORK_RECORDED=$GPU_WORK
}

runtime() { PATH=$RUNTIME_PATH type -P "$1"; } # PROGRAM: where a container runtime's client is

service_runs() { # SERVICE, or is about to, or cannot be told
  case $(systemctl is-active "$1.service" 2>/dev/null) in
    inactive | failed | unknown) return 1 ;;
  esac
}

ask_runtime() { # NAME COMMAND...: refuses unless it answers that nothing runs
  local name=$1 answer
  shift
  if ! answer=$(timeout -k 10 30 "$@" 2>&1); then
    refuse "cannot tell whether containers run: $name does not answer: $(first_line "$answer")"
  elif [[ -n $answer ]]; then
    refuse "containers of $name run: $(tr '\n' ' ' <<<"$answer")"
  fi
}

# Every container of docker, containerd, podman and CRI-O, a user's own included, has one of these beside it.
container_processes() { # prints NAME PID START, one per line; START in hundredths of a second since the boot
  local directory name line
  local -a fields
  for directory in "$ROOT"/proc/[0-9]*; do
    { read -r name <"$directory/comm"; } 2>/dev/null || continue
    case $name in
      containerd-shim* | conmon* | runc | crun | lxc-start | systemd-nspawn)
        line=
        { read -r line <"$directory/stat"; } 2>/dev/null || :
        # the name in parentheses can hold anything; the start is the 20th field after it
        read -ra fields <<<"${line##*) }"
        echo "$name ${directory##*/} ${fields[19]:-0}"
        ;;
    esac
  done
}

no_containers_run() {
  local name process client spaces space
  while read -r name process _; do
    refuse "containers run: $name, process $process"
  done < <(container_processes)
  # A client is asked only where its daemon runs: asking can start one, or make podman set up its storage.
  if service_runs docker; then
    client=$(runtime docker) || client=
    ask_runtime docker "${client:-docker}" --host unix:///var/run/docker.sock ps --format '{{.Names}} {{.ID}}'
  fi
  if service_runs containerd; then
    client=$(runtime ctr) || client=ctr
    if ! spaces=$(timeout -k 10 30 "$client" namespaces list --quiet 2>&1); then
      refuse "cannot tell whether containers run: containerd does not answer: $(first_line "$spaces")"
    else
      for space in $spaces; do
        ask_runtime "containerd ($space)" "$client" --namespace "$space" tasks list --quiet
      done
    fi
  fi
  if service_runs crio; then
    client=$(runtime crictl) || client=crictl
    ask_runtime CRI-O "$client" --runtime-endpoint unix:///var/run/crio/crio.sock ps --quiet
  fi
  if client=$(runtime podman) && [[ -d $ROOT/var/lib/containers/storage ]]; then
    ask_runtime podman "$client" ps --format '{{.Names}} {{.ID}}'
  fi
}

systemd_was_reloaded() {
  local up
  RELOADED=$(date -u +%H:%M:%SZ)
  read -r up _ <"$ROOT/proc/uptime"
  RELOADED_AT=$((10#${up/./}))
}

reload_systemd() {
  systemctl daemon-reload
  systemd_was_reloaded
}

# A container can start between the last look and a reload. Nobody can take the reload back, so it is told.
warn_of_containers() {
  local name process start warning
  [[ -n $RELOADED ]] || return 0
  while read -r -u 3 name process start; do
    if ((start <= RELOADED_AT)) && [[ ${WARNINGS[*]-} != *", process $process;"* ]]; then
      warning="WARNING container: $name, process $process; systemd was reloaded at $RELOADED while it ran, so processes"
      warning+=" started in it from now on may have no access to the GPU until the container is restarted"
      WARNINGS+=("$warning")
      record "$warning"
    fi
  done 3< <(container_processes)
}

package_system_is_unlocked() {
  local found
  # apt and dpkg take fcntl locks, which flock(1) does not see; asking for the holder takes no lock itself
  if ! found=$(python3 -I -c '
import fcntl, os, struct, sys
for path in sys.argv[1:]:
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        continue
    ask = struct.pack("hhqqi4x", fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
    if struct.unpack("hhqqi4x", fcntl.fcntl(fd, fcntl.F_GETLK, ask))[0] != fcntl.F_UNLCK:
        print(path)
' "$ROOT"/var/lib/dpkg/lock{-frontend,} "$ROOT/var/lib/apt/lists/lock" "$ROOT/var/cache/apt/archives/lock" \
    "$ROOT/run/unattended-upgrades.lock" 2>&1) || [[ -n $found ]]; then
    refuse "the package system is in use, locked: $found"
  fi
}

half_done() { # prints STATE PACKAGE for every package that is not simply there or gone, as dpkg's database has it
  # shellcheck disable=SC2016 # dpkg-query's format
  dpkg-query -W -f='${db:Status-Status} ${db:Status-Eflag} ${Package}\n' 2>/dev/null | awk '
    $2 != "ok" { print "broken", $3; next }
    $1 != "installed" && $1 != "config-files" && $1 != "not-installed" { print $1, $3 }
  '
}

# Whether triggers wait to be processed and no package is half done in another way, without regard to those that this
# script is to answer for. Sets TRIGGERED.
only_triggers_wait() {
  local state package
  TRIGGERED=()
  while read -r -u 3 state package; do
    ! has "$package" ${INSTALLING[@]+"${INSTALLING[@]}"} || continue
    case $state in
      triggers-pending | triggers-awaited) TRIGGERED+=("$package") ;;
      *)
        TRIGGERED=()
        return 1
        ;;
    esac
  done 3< <(half_done)
  ((${#TRIGGERED[@]}))
}

# Somebody else's trigger can start the service manager anew or fail: it is for whoever set it off.
foreign_triggers_wait() {
  local package
  only_triggers_wait || return 1
  for package in "${TRIGGERED[@]}"; do
    has "$package" "${OUR_TRIGGERS[@]}" || return 0
  done
  return 1
}

triggers_hint() {
  echo "triggers of ${TRIGGERED[*]} wait to be processed; to clear them, run: sudo dpkg --triggers-only --pending"
}

package_system_is_whole() {
  local found
  if only_triggers_wait; then
    refuse "$(triggers_hint)"
  elif ! found=$(dpkg --audit 2>&1) || [[ -n $found ]]; then
    refuse "the package system is broken, dpkg --audit says: ${found:-nothing, but fails}"
  fi
  if ! found=$(find "$ROOT/var/lib/dpkg/updates" -type f 2>&1) || [[ -n $found ]]; then
    refuse "dpkg was interrupted: $found"
  fi
}

# What is known to make the two packages' installation fail, or to let it take over something of the owner's.
packages_can_be_installed() {
  local package path account group uid gid version
  for package in "${MISSING[@]}"; do
    path=$(package_state "$package")
    [[ -z $path ]] || refuse "the package $package is there, but not installed: $path"
  done

  version=$(dpkg-query -W -f='${Version}' python3-minimal 2>/dev/null | sed -n 's/^\([0-9]*\.[0-9]*\).*/\1/p') || :
  path=$(dpkg --verify "python$version-minimal" 2>/dev/null) || :
  if [[ -z $version || $(readlink "$ROOT/usr/bin/python3") != "python$version" ]] ||
    grep -q " /usr/bin/python$version\$" <<<"$path"; then
    refuse "/usr/bin/python3 is not the distribution's"
  fi

  enough_space "$WORK_PARENT" "$WORK_SPACE"
  for path in / /usr /etc /var; do
    enough_space "$path" "$SPACE"
  done

  has prometheus-node-exporter "${MISSING[@]}" || return 0
  # the package's script uses an account of this name, and fails on one that adduser does not take for a system one
  account=$(getent passwd prometheus) || account=
  group=$(getent group prometheus) || group=
  uid=$(cut -d: -f3 <<<"$account") gid=$(cut -d: -f3 <<<"$group")
  if [[ -n $account && -z $group ]] || { [[ -n $account ]] && ((uid < 100 || uid > 999)); } ||
    { [[ -n $group ]] && ((gid < 100 || gid > 999)); }; then
    refuse "the user or group prometheus is not a system account with a group of its name: ${account:-$group}"
  fi
  for path in "${PROMETHEUS_DIRECTORIES[@]}"; do
    if there "$path" && [[ -z $account || ! -d $ROOT$path || $(stat -c %u "$ROOT$path") != "$uid" ]]; then
      refuse "$path: exists and is not the user prometheus's"
    fi
  done
  # the package's removal deletes these
  for path in "$ROOT"/var/lib/prometheus/node-exporter "$ROOT"/var/log/prometheus/prometheus-node-exporter.log*; do
    [[ ! -e $path ]] || refuse "${path#"$ROOT"}: exists without the package"
  done
  if ! path=$(ss -Hltn 'sport = :9100' 2>&1) || [[ -n $path ]]; then
    refuse "port 9100, the node exporter's, is in use: $path"
  fi
  # dpkg would overwrite it
  ! there "$NODE_DEFAULTS.dpkg-dist" || refuse "$NODE_DEFAULTS.dpkg-dist: exists without the package"
}

enough_space() { # PATH MIB
  local free
  free=$(df -Pk "$ROOT$1" | awk 'NR == 2 { print int($4 / 1024) }') || free=
  if [[ -z $free ]] || ((free < $2)); then
    refuse "$1 has ${free:-an unknown number of} MiB free, and $2 are needed"
  fi
}

# Ours are recognised as files are: here the one drop-in per unit, and the units that no package ships.
owner_changed_no_unit() {
  local service directory name path
  local -a names
  for service in "${ENABLED[@]}"; do
    # drop-ins for all services and for all whose names begin alike count as well
    names=(service.d "$service.service.d")
    [[ $service != nvidia-dcgm ]] || names+=(dcgm.service.d)
    name=$service
    while [[ $name == *-* ]]; do
      name=${name%-*}
      names+=("$name-.service.d")
    done
    for directory in "${UNIT_DIRECTORIES[@]}"; do
      path=$directory/$service.service
      if there "$path" &&
        ! { [[ $directory == /etc/systemd/system ]] && has "$service" gpu-processes vmagent "$TOKEN_UNIT"; }; then
        refuse "$path: comes before the unit that the collection uses"
      fi
      for name in "${names[@]}"; do
        for path in "$ROOT$directory/$name"/*.conf; do
          path=${path#"$ROOT"}
          if there "$path" && [[ $path != "/etc/systemd/system/$service.service.d/snucse-cloud.conf" ]]; then
            refuse "$path: a drop-in, not ours, for $service"
          fi
        done
      done
    done
  done
}

# Whether the file, which has other content than the one to install, may be replaced: an older build or this script
# wrote exactly what is there.
ours() { # PATH
  local sum
  [[ -f $ROOT$1 && ! -L $ROOT$1 ]] || return 1
  ! cmp -s "$WORK/stage$1" "$ROOT$1" || return 0
  sum=$(sha256sum <"$ROOT$1") && sum="${sum%% *}  $1" || return 1
  grep -qxF -e "$sum" <<<"$OLD_FILES" && return 0
  grep -qxFs -e "$sum" "$ROOT$STATE/files"
}

linked_parent() { # PATH: prints the first directory above it that is a link or no directory
  local directory=
  local -a parts
  local part
  IFS=/ read -ra parts <<<"$(dirname "${1#/}")"
  for part in "${parts[@]}"; do
    directory+=/$part
    if [[ -L $ROOT$directory || (-e $ROOT$directory && ! -d $ROOT$directory) ]]; then
      echo "$directory"
      return
    fi
  done
}

restart_later() { has "$1" ${PENDING[@]+"${PENDING[@]}"} || PENDING+=("$1"); }

service_of() { # PATH: what reads the file only when it starts
  case $1 in
    "$NODE_DEFAULTS" | /etc/tmpfiles.d/* | */prometheus-node-exporter.service.d/*) echo prometheus-node-exporter ;;
    /etc/dcgm-exporter/counters.csv | */nvidia-dcgm-exporter.service.d/*) echo nvidia-dcgm-exporter ;;
    */gpu-processes | */gpu-processes.service) echo gpu-processes ;;
    "$VMAGENT_SETTINGS" | /etc/vmagent/scrape.yml | */vmagent.service) echo vmagent ;;
  esac
}

# The older hook wrote one line, once; the boot step writes the same line, or the notice and the line with the token.
settings_are_edited() {
  local id text
  [[ -f $ROOT$VMAGENT_SETTINGS ]] || return 1
  id=$(cat "$ROOT/var/lib/cloud/data/instance-id" 2>/dev/null) || id=
  text=$(<"$ROOT$VMAGENT_SETTINGS")
  [[ $text != "VMAGENT_ARGS=\"-remoteWrite.url=$METRICS_URL -remoteWrite.label=instance_id=$id\"" ]] &&
    [[ $text != "$(<"$WORK/source/guest/notice")
VMAGENT_ARGS=\"-remoteWrite.url=$METRICS_URL -remoteWrite.bearerTokenFile=/etc/vmagent/remote-write-token\"" ]]
}

installer() { # ACTION
  bash "$WORK/source/install-guest.sh" "$1" "$ROOT" "$WORK/stage" "$DISPLAY_TEXT" \
    755 "$TOKEN_STEP" 644 "/etc/systemd/system/$TOKEN_UNIT.service"
}

# Compares the instance with the target and changes nothing.
plan() {
  local mode state path service link package
  MISSING=() LISTED=() CHANGED=() TO_ENABLE=() PENDING=() EDITED=
  for package in "${PACKAGES[@]}"; do
    installed "$package" || MISSING+=("$package")
  done

  owner_changed_no_unit
  link=$(linked_parent "$STATE/record")
  [[ -z $link ]] || refuse "$STATE: $link is not a plain directory"
  rm -rf "$WORK/stage"
  install -D -m 755 "$WORK/source/metrics-token" "$WORK/stage$TOKEN_STEP"
  install -D -m 644 "$WORK/source/$TOKEN_UNIT.service" "$WORK/stage/etc/systemd/system/$TOKEN_UNIT.service"
  if ! installer compose >"$WORK/listed" 2>"$WORK/error"; then
    refuse "the files cannot be made for this instance: $(<"$WORK/error")"
    return
  fi
  # on a descriptor of its own, which no program started in the loop reads
  while read -r -u 3 mode state path; do
    LISTED+=("$mode" "$state" "$path")
    link=$(linked_parent "$path")
    if [[ -n $link ]]; then
      refuse "$path: $link is not a plain directory"
    elif [[ $mode == append ]]; then
      [[ ! -L $ROOT$path ]] || refuse "$path: a link, not edited"
    elif [[ $state == other ]] && ! ours "$path"; then
      refuse "$path: exists with other content that is not ours"
    fi
    if [[ $state != same ]]; then
      CHANGED+=("$path")
      service=$(service_of "$path")
      [[ -z $service ]] || restart_later "$service"
    fi
  done 3<"$WORK/listed"
  if has python3-pynvml ${MISSING[@]+"${MISSING[@]}"}; then
    restart_later gpu-processes
  fi

  for service in "${ENABLED[@]}"; do
    state=$(systemctl is-enabled "$service.service" 2>/dev/null) || :
    case $state in
      enabled) ;;
      masked*) refuse "$service.service is masked" ;;
      *)
        TO_ENABLE+=("$service")
        if has "$service" "${SERVICES[@]}"; then
          restart_later "$service"
        fi
        ;;
    esac
  done
  # restarts that a run which was cut off still owes
  if [[ -f $ROOT$STATE/pending ]]; then
    while read -r service; do
      if has "$service" "${SERVICES[@]}"; then
        restart_later "$service"
      fi
    done <"$ROOT$STATE/pending"
  fi
  if settings_are_edited; then
    EDITED=1
  fi
}

nothing_to_do() {
  [[ -z $EDITED && ! -e $ROOT$STATE/installing ]] && ((${#MISSING[@]} + ${#CHANGED[@]} + ${#TO_ENABLE[@]} + ${#PENDING[@]} == 0))
}

# With package lists and a cache of our own. It keeps the run's lock: if this script is killed, apt may work on.
apt() { # CONFIGURATION ARGUMENT...
  local configuration=$1
  shift
  apt-get -c "$WORK/$configuration" -y --no-install-recommends --no-upgrade --no-remove "$@" 8>&-
}

# For what must leave no trace: no lock, no log and no hook of the owner's.
try_apt() { apt private.conf -o Debug::NoLocking=true "$@"; }

# 0: apt would install exactly the missing packages. 1: it cannot tell. Anything beyond them is a reason to refuse.
simulate() {
  local action package version rest
  try_apt -s install "${MISSING[@]}" >"$WORK/simulation" 2>&1 || return 1
  while read -r action package version rest; do
    case $action in
      Inst)
        if ! has "$package" "${MISSING[@]}" || [[ $version != '('* ]]; then
          refuse "apt would also install or upgrade $package $version"
        elif [[ $rest != Ubuntu:* ]]; then
          refuse "apt would take $package from another archive than Ubuntu's: $rest"
        fi
        ;;
      Remv | Purg) refuse "apt would remove $package" ;;
    esac
  done <"$WORK/simulation"
}

# The package starts the exporter while it is installed, and only these two lines make that start read our settings.
starts_with_our_settings() { # PACKAGE_FILE
  local unit line
  unit=$(dpkg-deb --fsys-tarfile "$1" | tar -xO ./usr/lib/systemd/system/prometheus-node-exporter.service) || return 1
  # shellcheck disable=SC2016 # $ARGS is systemd's to expand
  for line in "EnvironmentFile=$NODE_DEFAULTS" 'ExecStart=/usr/bin/prometheus-node-exporter $ARGS'; do
    [[ $(grep "^${line%%=*}=" <<<"$unit") == "$line" ]] || return 1
  done
}

# Gets the packages, without the instance's package system noticing, and looks at what they would put where.
fetch_packages() {
  local file path
  mkdir -p "$WORK/apt/lists/partial" "$WORK/apt/cache/archives/partial" "$WORK/apt/log" "$WORK/apt/crash"
  cat >"$WORK/apt.conf" <<EOF
Dir::State::lists "$WORK/apt/lists/";
Dir::Cache "$WORK/apt/cache/";
Acquire::Languages "none";
Acquire::IndexTargets::deb::CNF::DefaultEnabled "false";
Acquire::IndexTargets::deb::DEP-11::DefaultEnabled "false";
Acquire::IndexTargets::deb::Contents-deb::DefaultEnabled "false";
Acquire::IndexTargets::deb-src::Sources::DefaultEnabled "false";
APT::Install-Suggests "false";
DPkg::Lock::Timeout "0";
DPkg::Options { "--force-confdef"; "--force-confold"; };
EOF
  # apt runs the install hooks for a simulation and a download as well
  cat "$WORK/apt.conf" - >"$WORK/private.conf" <<EOF
#clear APT::Update;
#clear APT::Install;
#clear AptCli;
#clear DPkg::Pre-Invoke;
#clear DPkg::Post-Invoke;
#clear DPkg::Pre-Install-Pkgs;
Dir::Log "$WORK/apt/log/";
Dir::Log::Terminal "term.log";
Dir::Log::History "history.log";
Dir::Log::Planner "eipp.log.xz";
Dir::Apport "$WORK/apt/crash/";
EOF
  # another archive of the owner's may fail; whether ours answered shows in the simulation
  try_apt update >"$WORK/update.log" 2>&1 || :
  if ! simulate; then
    refuse "apt cannot install ${MISSING[*]}: $(tail -n 5 "$WORK/update.log" "$WORK/simulation")"
    return
  fi
  ! refused || return 0
  if ! try_apt --download-only install "${MISSING[@]}" >"$WORK/apt.log" 2>&1; then
    refuse "${MISSING[*]} cannot be downloaded: $(tail -n 5 "$WORK/apt.log")"
    return
  fi
  for file in "$WORK"/apt/cache/archives/*.deb; do
    while read -r path; do
      path=${path#.}
      if [[ $path != */ && $path != "$NODE_DEFAULTS" ]] && there "$path"; then
        refuse "$path: exists, and a package to install has a file of this name"
      fi
    done < <(dpkg-deb --fsys-tarfile "$file" | tar -t)
    if [[ ${file##*/} == prometheus-node-exporter_* ]] && ! starts_with_our_settings "$file"; then
      refuse "the package prometheus-node-exporter would not start with our settings"
    fi
  done
}

# Every reason to leave an instance alone that has something to change.
guards() {
  gpu_work_is_in_the_open
  no_containers_run
  package_system_is_unlocked
  package_system_is_whole
  if ((${#MISSING[@]})); then
    packages_can_be_installed
    if ! refused; then
      fetch_packages
    fi
  fi
}

print_plan() {
  local i word
  for word in ${MISSING[@]+"${MISSING[@]}"}; do
    say "package  install $word"
  done
  for ((i = 0; i < ${#LISTED[@]}; i += 3)); do
    case ${LISTED[i]}:${LISTED[i + 1]} in
      *:same) ;;
      append:*) say "line     add to ${LISTED[i + 2]}" ;;
      *:absent) say "file     create ${LISTED[i + 2]}" ;;
      *) say "file     replace ${LISTED[i + 2]}" ;;
    esac
  done
  if [[ -e $ROOT$STATE/installing ]]; then
    say "record   forget the packages that a run which was cut off was installing"
  fi
  if [[ -n $EDITED ]]; then
    say "file     replace $VMAGENT_SETTINGS, which somebody edited; a copy is kept under $STATE"
  fi
  for word in ${TO_ENABLE[@]+"${TO_ENABLE[@]}"}; do
    say "service  enable $word"
  done
  for word in "${SERVICES[@]}"; do
    if has "$word" ${PENDING[@]+"${PENDING[@]}"}; then
      say "service  restart $word"
    fi
  done
}

print_reasons() {
  local reason
  for reason in "${REASONS[@]}"; do
    say "refused  $reason"
  done
}

write_list() { # NAME LINE...: a list in the state directory, which is there only while it has lines
  local name=$ROOT$STATE/$1
  shift
  if (($#)); then
    printf '%s\n' "$@" >"$name.new"
    mv -f "$name.new" "$name"
  else
    rm -f "$name"
  fi
}

write_pending() { write_list pending ${PENDING[@]+"${PENDING[@]}"}; }

write_saved() {
  local path
  local -a lines=()
  for path in ${SAVED[@]+"${SAVED[@]}"}; do
    if has "$path" ${CREATED[@]+"${CREATED[@]}"}; then
      lines+=("created $path")
    else
      lines+=("kept $path")
    fi
  done
  for path in ${MADE[@]+"${MADE[@]}"}; do
    lines+=("made $path")
  done
  write_list saved ${lines[@]+"${lines[@]}"}
}

read_saved() {
  local kind path
  [[ -f $ROOT$STATE/saved ]] || return 0
  while read -r kind path; do
    case $kind in
      made) MADE+=("$path") ;;
      created) SAVED+=("$path") CREATED+=("$path") ;;
      kept) SAVED+=("$path") ;;
    esac
  done <"$ROOT$STATE/saved"
}

note_directories() { # PATH...: those above them that are not there
  local path directory
  local -a missing
  for path; do
    missing=()
    directory=$(dirname "$path")
    while ! there "$directory"; do
      has "$directory" ${MADE[@]+"${MADE[@]}"} || missing=("$directory" ${missing[@]+"${missing[@]}"})
      directory=$(dirname "$directory")
    done
    MADE+=(${missing[@]+"${missing[@]}"})
  done
}

save() { # PATH...: as they are now, unless a run that was cut off has saved them
  local path
  for path; do
    ! has "$path" ${SAVED[@]+"${SAVED[@]}"} || continue
    if [[ -e $ROOT$path ]]; then
      [[ -d $ROOT$STATE/before ]] || mkdir -m 700 "$ROOT$STATE/before"
      mkdir -p "$(dirname "$ROOT$STATE/before$path")"
      cp -a "$ROOT$path" "$ROOT$STATE/before$path"
    else
      CREATED+=("$path")
    fi
    SAVED+=("$path")
  done
  write_saved
}

forget() { # PATH...: they stay as they are now
  local path
  local -a left=()
  for path in ${SAVED[@]+"${SAVED[@]}"}; do
    if has "$path" "$@"; then
      rm -f "$ROOT$STATE/before$path"
    else
      left+=("$path")
    fi
  done
  SAVED=(${left[@]+"${left[@]}"})
  write_saved
  ((${#SAVED[@]})) || rm -rf "$ROOT$STATE/before"
}

saved_of() { # SERVICE: its saved files, one per line
  local path
  for path in ${SAVED[@]+"${SAVED[@]}"}; do
    [[ $(service_of "$path") != "$1" ]] || echo "$path"
  done
}

place() { # SOURCE PATH: with the source's mode and owner
  local new
  new=$(dirname "$ROOT$2")/.$(basename "$2").snucse-new
  mkdir -p "$(dirname "$ROOT$2")"
  if ! { cp -a "$1" "$new" && mv -fT "$new" "$ROOT$2"; }; then
    rm -f "$new"
    return 1
  fi
}

put_back() { # PATH...: as it was saved; 0 if every one is
  local path old failed=0
  for path; do
    old=$ROOT$STATE/before$path
    if has "$path" ${CREATED[@]+"${CREATED[@]}"}; then
      rm -f "$ROOT$path" || failed=1
    elif ! cmp -s "$old" "$ROOT$path" || [[ $(stat -c '%a %u:%g' "$old") != $(stat -c '%a %u:%g' "$ROOT$path") ]]; then
      place "$old" "$path" || {
        say "could not put back $path"
        failed=1
      }
    fi
  done
  return "$failed"
}

# What put_back needs, and what a later run needs to know these files as ours, before the first one is written.
prepare_files() {
  local path sum
  note_directories ${CHANGED[@]+"${CHANGED[@]}"} /run/prometheus-node-exporter/x
  save ${CHANGED[@]+"${CHANGED[@]}"}
  for path in ${CHANGED[@]+"${CHANGED[@]}"}; do
    if [[ -e $WORK/stage$path ]]; then
      sum=$(sha256sum <"$WORK/stage$path")
      grep -qxFs -e "${sum%% *}  $path" "$ROOT$STATE/files" ||
        printf '%s  %s\n' "${sum%% *}" "$path" >>"$ROOT$STATE/files"
    fi
  done
}

# The sums of files that are not there any more would make a later run take the owner's file of that content for ours.
# shellcheck disable=SC2317,SC2329 # undo calls it
prune_sums() {
  local sum path
  local -a lines=()
  [[ -f $ROOT$STATE/files ]] || return 0
  while read -r -u 3 sum path; do
    if [[ -f $ROOT$path && $(sha256sum <"$ROOT$path") == "$sum "* ]]; then
      lines+=("$sum  $path")
    fi
  done 3<"$ROOT$STATE/files"
  write_list files ${lines[@]+"${lines[@]}"}
}

stop_exporter() {
  systemctl stop prometheus-node-exporter.service
  systemctl disable prometheus-node-exporter.service
  systemd_was_reloaded
} >/dev/null 2>&1

purge() { # PACKAGE...: waits for whoever holds dpkg's lock
  local try
  for try in 1 2 3 4 5 6; do
    DEBIAN_FRONTEND=noninteractive dpkg --force-remove-reinstreq --purge "$@" >"$WORK/purge.log" 2>&1 8>&- && return 0
    grep -q 'was locked by' "$WORK/purge.log" || return 1
    ((try == 6)) || sleep 10
  done
  return 1
}

removal_script_failed() { # PACKAGE, in the words of dpkg before and since 1.23
  grep -qE "\\b$1(:[a-z0-9]+)? package (prerm|postrm|pre-removal|post-removal)( maintainer)? script subprocess (returned error|failed|was killed|was interrupted)" \
    "$WORK/purge.log"
}

left_packages() { # of those this script is to answer for, one per line
  local package
  for package in ${INSTALLING[@]+"${INSTALLING[@]}"}; do
    [[ -z $(package_state "$package") ]] || echo "$package"
  done
}

traces() { # what only the removal scripts of packages that are not there would have taken away, one per line
  local path
  local -a paths=()
  [[ -n $(package_state prometheus-node-exporter) ]] ||
    paths+=("$ROOT"/etc/systemd/system/*.wants/prometheus-node-exporter.service
      "$ROOT"/etc/rc?.d/[SK]??prometheus-node-exporter
      "$ROOT"/var/lib/systemd/deb-systemd-helper-*/{,*/}prometheus-node-exporter.service*)
  [[ -n $(package_state python3-pynvml) ]] ||
    paths+=("$ROOT"/usr/lib/python3/dist-packages/__pycache__/pynvml.*.pyc)
  for path in ${paths[@]+"${paths[@]}"}; do
    [[ ! -e $path && ! -L $path ]] || echo "${path#"$ROOT"}"
  done
}

# The helper that the packages' scripts call takes away every empty directory there, the owner's as well.
# The list is in the state directory until nothing of the run can take them away again, for the run after one that is
# cut off.
list_directories() {
  find "$ROOT/etc/systemd/system" "$ROOT/etc/systemd/user" "$ROOT"/var/lib/systemd/deb-systemd-* -mindepth 1 -type d \
    -printf '%m %U:%G %p\n' 2>/dev/null >"$ROOT$STATE/directories" || :
}

restore_directories() {
  local mode owner path
  [[ -e $ROOT$STATE/directories ]] || return 0
  while read -r -u 3 mode owner path; do
    if [[ ! -e $path && ! -L $path ]] && ! { mkdir -m "$mode" "$path" && chown "$owner" "$path"; }; then
      record "could not put back the directory ${path#"$ROOT"}"
    fi
  done 3<"$ROOT$STATE/directories"
}

forget_directories() { rm -f "$ROOT$STATE/directories"; }

# What a cut-off or failed installation did not get to. A trigger can do anything that a package's script can, so what
# keeps the packages from being installed keeps this from running. 0 if the triggers were processed.
process_triggers() {
  local -a REASONS=()
  local triggered="${TRIGGERED[*]}" status=0
  if foreign_triggers_wait; then
    record "packages: $(triggers_hint)"
    return 1
  fi
  gpu_work_is_in_the_open
  no_containers_run
  package_system_is_unlocked
  if refused; then
    record "packages: the pending triggers of $triggered were not processed: ${REASONS[*]}"
    return 1
  fi
  DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 NEEDRESTART_MODE=l \
    dpkg --triggers-only "${TRIGGERED[@]}" >"$WORK/triggers.log" 2>&1 8>&- || status=$?
  systemd_was_reloaded
  if ((status)); then
    record "packages: the pending triggers of $triggered failed: $(tail -n 3 "$WORK/triggers.log" | tr '\n' ' ')"
    return 1
  fi
  record "packages: processed the pending triggers of $triggered"
}

# Takes the packages off the instance that were not there before. 0 if nothing is left of them and the package system is
# whole.
remove_packages() {
  local package state done="none was there to remove" exporter=
  local -a left dropped=() traces=()
  STILL=()
  ! has prometheus-node-exporter ${INSTALLING[@]+"${INSTALLING[@]}"} || exporter=1
  [[ -e $ROOT$STATE/directories ]] || list_directories
  mapfile -t left < <(left_packages)
  if ((${#left[@]})); then
    done="removed again what this script installed (${left[*]})"
    # its removal disables it
    ! has prometheus-node-exporter "${left[@]}" || systemctl stop prometheus-node-exporter.service >/dev/null 2>&1
    # the packages' scripts reload systemd, at the installation too, but each of those is followed by one of ours
    if ! purge "${left[@]}"; then
      say "$(tail -n 5 "$WORK/purge.log")"
      for package in "${left[@]}"; do
        if [[ -n $(package_state "$package") ]] && removal_script_failed "$package"; then
          rm -f "$ROOT/var/lib/dpkg/info/$package".{prerm,postrm} "$ROOT/var/lib/dpkg/info/$package":*.{prerm,postrm}
          dropped+=("$package")
        fi
      done
      if ((${#dropped[@]})); then
        purge "${dropped[@]}" || say "$(tail -n 5 "$WORK/purge.log")"
        # what the scripts would have done
        if has prometheus-node-exporter "${dropped[@]}" && [[ -z $(package_state prometheus-node-exporter) ]]; then
          # the helper serves maintainer scripts alone, and knows them by this
          DPKG_MAINTSCRIPT_PACKAGE=prometheus-node-exporter deb-systemd-helper purge prometheus-node-exporter.service
          update-rc.d prometheus-node-exporter remove
        fi >/dev/null 2>&1
        if has python3-pynvml "${dropped[@]}" && [[ -z $(package_state python3-pynvml) ]]; then
          rm -f "$ROOT"/usr/lib/python3/dist-packages/__pycache__/pynvml.*.pyc
        fi
      fi
    fi
    systemd_was_reloaded
    restore_directories
  fi
  [[ -z $exporter ]] || rm -f "$ROOT$NODE_DEFAULTS.dpkg-dist"
  mapfile -t STILL < <(left_packages)
  if has prometheus-node-exporter ${STILL[@]+"${STILL[@]}"}; then
    systemctl disable prometheus-node-exporter.service >/dev/null 2>&1
    systemd_was_reloaded
  fi
  if ((${#STILL[@]} == 0)) && only_triggers_wait; then
    process_triggers || :
  fi
  state=$(dpkg --audit 2>&1) || state=${state:-dpkg --audit fails}
  if ((${#STILL[@]})); then
    record "packages: could not remove ${STILL[*]}: $(tail -n 2 "$WORK/purge.log" | tr '\n' ' '); dpkg --audit: ${state:-clean}"
    return 1
  fi
  # a run that takes up what another left does not know what was there before that one
  [[ -e $WORK/traces ]] || : >"$WORK/traces"
  mapfile -t traces < <(traces | grep -vxFs -f "$WORK/traces")
  record "packages: $done; dpkg --audit: ${state:-clean}"
  ((${#traces[@]} == 0)) || record "packages: left of them: ${traces[*]}"
  INSTALLING=()
  # with the list, a later run knows whose the triggers are that still wait
  [[ -n $state ]] || write_list installing
  [[ -z $state ]] && ((${#traces[@]} == 0))
}

note_needrestart() { # also in the list of what is being installed, for the run that finds it
  local name
  for name in unpacked errored; do
    [[ ! -e $ROOT/run/needrestart/$name ]] || touch "$WORK/needrestart-$name"
  done
}

# needrestart's note for its next run, made by dpkg's hook while needrestart is suspended
forget_needrestart() {
  local name
  for name in unpacked errored; do
    [[ -e $WORK/needrestart-$name ]] || rm -f "$ROOT/run/needrestart/$name"
  done
}

# The notes as they were before the run that was cut off; what it did not write down is taken as it is now.
recall_needrestart() {
  local name
  if grep -qxs needrestart "$ROOT$STATE/installing"; then
    for name in unpacked errored; do
      ! grep -qx "needrestart-$name" "$ROOT$STATE/installing" || touch "$WORK/needrestart-$name"
    done
  else
    note_needrestart
  fi
}

# The package starts the exporter, and with its own defaults that listens on every address and tells everything about
# the machine. So its settings are there first, and dpkg keeps a file that it finds.
install_packages() {
  local package path
  local -a notes=(needrestart)
  STEP="installing packages (${MISSING[*]})"
  getent passwd prometheus >/dev/null || touch "$WORK/no-user"
  getent group prometheus >/dev/null || touch "$WORK/no-group"
  traces >"$WORK/traces"
  list_directories
  # the packages', their scripts' and the programs' they start, as far as their removal leaves them
  note_directories /run/needrestart/x /var/lib/prometheus/node-exporter/x \
    /var/log/prometheus/x /usr/lib/python3/dist-packages/__pycache__/x
  write_saved
  if has prometheus-node-exporter "${MISSING[@]}"; then
    for path in "${EXPORTER_FILES[@]}"; do
      if has "$path" ${CHANGED[@]+"${CHANGED[@]}"}; then
        place "$WORK/stage$path" "$path"
      fi
    done
    systemd-tmpfiles --create "$ROOT/etc/tmpfiles.d/snucse-cloud.conf"
    flush "${EXPORTER_FILES[@]}"
  fi
  note_needrestart
  INSTALLING=("${MISSING[@]}")
  for path in needrestart-unpacked needrestart-errored; do
    [[ ! -e $WORK/$path ]] || notes+=("$path")
  done
  write_list installing "${INSTALLING[@]}" "${notes[@]}"
  # needrestart would restart services of the instance's owner after the installation
  DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 NEEDRESTART_MODE=l \
    apt apt.conf --no-download install "${MISSING[@]}" >"$WORK/apt.log" 2>&1 || {
    say "$(tail -n 20 "$WORK/apt.log")"
    exit 1
  }
  for package in "${MISSING[@]}"; do
    installed "$package"
    record "installed package $package"
  done
  if has prometheus-node-exporter "${MISSING[@]}"; then
    # the package's version of the file, which dpkg leaves beside ours
    rm -f "$ROOT$NODE_DEFAULTS.dpkg-dist"
    cmp "$WORK/stage$NODE_DEFAULTS" "$ROOT$NODE_DEFAULTS"
  fi
  restore_directories
  forget_needrestart
}

# A power loss after this leaves the files with their text. Only ours: the owner may have much unwritten data, and the
# instance's sync(1) flushes everything whatever it is given.
flush() { # PATH...
  local path
  local -a paths=()
  for path; do
    paths+=("$ROOT$path" "$(dirname "$ROOT$path")")
  done
  ((${#paths[@]} == 0)) || python3 -I -c '
import os, sys
for path in dict.fromkeys(sys.argv[1:]):
    fd = os.open(path, os.O_RDONLY)
    os.fsync(fd)
    os.close(fd)
' "${paths[@]}"
}

units_among() { # PATH...
  local path
  for path; do
    [[ $path != /etc/systemd/system/* ]] || return 0
  done
  return 1
}

install_files() {
  local service
  STEP="installing files"
  installer install-live >"$WORK/written"
  # a reload is not free, see gpu_work_is_in_the_open
  # a run that was cut off may not have told systemd of what it saved
  if units_among ${SAVED[@]+"${SAVED[@]}"}; then
    reload_systemd
  fi
  systemd-tmpfiles --create "$ROOT/etc/tmpfiles.d/snucse-cloud.conf"
  for service in ${TO_ENABLE[@]+"${TO_ENABLE[@]}"}; do
    ENABLED_NOW+=("$service")
    systemctl enable "$service.service" >"$WORK/enable.log" 2>&1 || {
      say "$(<"$WORK/enable.log")"
      exit 1
    }
    systemd_was_reloaded
  done
  flush ${CHANGED[@]+"${CHANGED[@]}"}
}

# Undoes a run that stopped before its files were in place. No service was restarted.
# shellcheck disable=SC2317,SC2329 # called through a trap
undo() {
  local service path whole=1 text i
  local -a files=() wrong=() except=("$STATE")
  for service in ${ENABLED_NOW[@]+"${ENABLED_NOW[@]}"}; do
    systemctl disable "$service.service" >/dev/null 2>&1
    systemd_was_reloaded
  done
  # a run that was cut off can have enabled and started units whose files go now
  for path in ${EARLIER[@]+"${EARLIER[@]}"}; do
    if [[ $path == /etc/systemd/system/*.service ]] && has "$path" ${CREATED[@]+"${CREATED[@]}"}; then
      systemctl disable --now "${path##*/}" >/dev/null 2>&1
      systemd_was_reloaded
    fi
  done
  if ((${#INSTALLING[@]})); then
    except+=("apt's and dpkg's logs")
    if ! remove_packages; then
      whole=
      ((${#STILL[@]} == 0)) || wrong+=("still there: ${STILL[*]}")
      ! only_triggers_wait || wrong+=("$(triggers_hint)")
      if has prometheus-node-exporter ${STILL[@]+"${STILL[@]}"}; then
        # Without this file, "dpkg --configure -a" would put the package's own there and start the exporter with it.
        cmp -s "$WORK/stage$NODE_DEFAULTS" "$ROOT$NODE_DEFAULTS" || place "$WORK/stage$NODE_DEFAULTS" "$NODE_DEFAULTS"
        forget "$NODE_DEFAULTS"
        record "prometheus-node-exporter is left $(package_state prometheus-node-exporter)," \
          "$(systemctl is-active prometheus-node-exporter.service) and disabled, with our $NODE_DEFAULTS"
      fi
    fi
    forget_directories
    forget_needrestart
    for path in user:passwd group:group; do
      if [[ -e $WORK/no-${path%:*} ]] && getent "${path#*:}" prometheus >/dev/null; then
        except+=("the ${path%:*} prometheus")
      fi
    done
  fi
  mapfile -t files < <(printf '%s\n' ${SAVED[@]+"${SAVED[@]}"})
  if ((${#SAVED[@]} == 0)) || put_back "${files[@]}"; then
    forget ${SAVED[@]+"${SAVED[@]}"}
  else
    whole=
    wrong+=("files that could not be put back")
  fi
  # the inner before the outer; one that holds something else stays
  for ((i = ${#MADE[@]} - 1; i >= 0; i--)); do
    rmdir "$ROOT${MADE[i]}" 2>/dev/null
  done
  MADE=()
  write_saved
  prune_sums
  write_list pending ${OWED[@]+"${OWED[@]}"}
  # systemd has read units that are gone, in this run or in the one that was cut off
  if [[ -n $RELOADED ]] || units_among ${EARLIER[@]+"${EARLIER[@]}"}; then
    reload_systemd
  fi
  printf -v text ', %s' "${except[@]}"
  if [[ -n $whole ]]; then
    CLOSING="apply: stopped while $STEP; no service was restarted; everything is as before, except for ${text:2}"
  else
    ((${#wrong[@]})) || wrong=("see above")
    CLOSING="apply: stopped while $STEP; no service was restarted; NOT everything is as before: ${wrong[*]};"
    CLOSING+=" besides ${text:2}"
  fi
}

# Runs the boot-time step now, as an instance started lately has a token on its drive already.
take_token() {
  local before copy owed=
  before=$(sha256sum "$ROOT$VMAGENT_SETTINGS" "$ROOT/etc/vmagent/remote-write-token" 2>/dev/null) || :
  if [[ -n $EDITED ]]; then
    copy=$(sha256sum <"$ROOT$VMAGENT_SETTINGS")
    copy=$STATE/vmagent-settings.${copy:0:12}
    install -m 600 "$ROOT$VMAGENT_SETTINGS" "$ROOT$copy"
    record "$VMAGENT_SETTINGS was edited by somebody: it is replaced now and at every boot; the edited text is in $copy"
  fi
  save "$VMAGENT_SETTINGS"
  # before the step, so that a run cut off here leaves the restart owed
  ! has vmagent ${PENDING[@]+"${PENDING[@]}"} || owed=1
  restart_later vmagent
  write_pending
  if ! systemctl restart "$TOKEN_UNIT.service"; then
    record "the step that takes the metrics token failed: $(why "$TOKEN_UNIT")"
    INCOMPLETE=1
  fi
  if [[ $before != "$(sha256sum "$ROOT$VMAGENT_SETTINGS" "$ROOT/etc/vmagent/remote-write-token" 2>/dev/null)" ]]; then
    record "vmagent has new settings from the config drive's step"
  else
    forget "$VMAGENT_SETTINGS"
    if [[ -z $owed ]]; then
      drop_pending vmagent
    fi
  fi
}

drop_pending() { # SERVICE
  local other
  local -a left=()
  for other in ${PENDING[@]+"${PENDING[@]}"}; do
    [[ $other == "$1" ]] || left+=("$other")
  done
  PENDING=(${left[@]+"${left[@]}"})
  write_pending
}

look() { # SERVICE: sets active, restarts, result and condition of the caller
  local key value
  active='' restarts='' result='' condition=''
  while IFS='=' read -r key value; do
    case $key in
      ActiveState) active=$value ;;
      NRestarts) restarts=$value ;;
      Result) result=$value ;;
      ConditionResult) condition=$value ;;
    esac
  done < <(systemctl show -p ActiveState -p NRestarts -p Result -p ConditionResult "$1.service")
}

# The longest that a service which cannot run takes to show it: its start, and the unit's pause before the next one.
# The DCGM exporter pauses 10 s and starts anew for ever: 45 s hold a start of 30 s and its pause.
seconds_to_watch() { # SERVICE
  case $1 in
    nvidia-dcgm-exporter) echo 45 ;;
    vmagent) echo 15 ;;
    *) echo 10 ;;
  esac
}

# Starts it anew. 0: it ran through the watch without a restart of its own, or its own condition skips it (no GPU, no
# settings for vmagent).
start_anew() { # SERVICE
  local active restarts result condition first left
  systemctl restart "$1.service" || return 1
  look "$1"
  first=$restarts
  for ((left = $(seconds_to_watch "$1"); ; left -= 5)); do
    case $active in
      active) [[ $restarts == "$first" ]] || return 1 ;;
      inactive)
        [[ $result == exec-condition || $condition == no ]]
        return
        ;;
      *) return 1 ;;
    esac
    ((left > 0)) || return 0
    sleep 5
    look "$1"
  done
}

why() { # SERVICE
  local active restarts result condition
  look "$1"
  echo "$active, result $result, last words: $(journalctl -u "$1.service" -n 2 -o cat --no-pager 2>/dev/null |
    tr '\n' ' ' | cut -c 1-400)"
}

restart_service() { # SERVICE
  local service=$1 was reason
  local -a files
  CURRENT=$service
  was=$(systemctl is-active "$service.service") || :
  mapfile -t files < <(saved_of "$service")
  if start_anew "$service"; then
    record "restarted $service"
    drop_pending "$service"
    ((${#files[@]} == 0)) || forget "${files[@]}"
    return
  fi

  trap '' INT TERM
  trap - ERR
  set +e
  reason=$(why "$service")
  if [[ $service == prometheus-node-exporter ]] && ((${#INSTALLING[@]})) &&
    has prometheus-node-exporter "${INSTALLING[@]}"; then
    stop_exporter
    record "$service, new here, does not run ($reason): stopped and disabled, with our settings in place"
  elif [[ $was != active ]]; then
    record "$service does not run ($reason); it was not running before either: ${was:-unknown}"
  elif ((${#files[@]})); then
    put_back "${files[@]}"
    reload_systemd
    systemctl reset-failed "$service.service" 2>/dev/null
    if start_anew "$service"; then
      forget "${files[@]}"
      record "$service did not run with the new files ($reason): the old ones are back, and it runs again"
    else
      record "$service IS DOWN. It did not run with the new files ($reason), nor with the old ones, which are back" \
        "($(why "$service"))"
    fi
  else
    systemctl reset-failed "$service.service" 2>/dev/null
    if start_anew "$service"; then
      record "$service, of which no file changed, did not run after a restart ($reason), but does after another"
      drop_pending "$service"
    else
      record "$service IS DOWN. No file of it changed, but it does not run after a restart ($(why "$service"))"
    fi
  fi
  exit 1
}

# shellcheck disable=SC2317,SC2329 # a trap calls it
finish() {
  local status=$? warning
  trap '' INT TERM HUP
  trap - EXIT ERR
  set +e
  if [[ -n $FAILED ]] && ((${#REASONS[@]} == 0)); then
    if [[ -n $TOUCHED ]]; then
      record "failed: $FAILED"
    else
      say "failed: $FAILED"
    fi
  fi
  case $PHASE in
    changing) undo ;;
    removing)
      CLOSING="apply: stopped at the removal of packages that an earlier run left; still there: ${STILL[*]:-none}; see above"
      ;;
    services)
      CLOSING="apply: stopped at the restart of ${CURRENT:-the services}; the files are in place; still to restart:"
      CLOSING+=" ${PENDING[*]:-none}"
      ;;
    *)
      if [[ -n $TOUCHED ]]; then
        ((status == 0)) || CLOSING="${CLOSING:-apply: stopped after the removal of packages that an earlier run left}"
      elif ((status != 0 && status != 3 && ${#REASONS[@]} == 0)); then
        say "stopped before changing anything"
      fi
      ;;
  esac
  # once more at the end, where nobody misses it
  for warning in ${WARNINGS[@]+"${WARNINGS[@]}"}; do
    say "$warning"
  done
  warn_of_containers
  if [[ -n $WORK && -s $WORK/messages ]]; then
    say "programs said: $(head -n 20 "$WORK/messages" | tr '\n' '|')"
  fi
  [[ -z $CLOSING ]] || record "$CLOSING"
  [[ -z $WORK ]] || rm -rf "$WORK"
  if [[ -z $PHASE ]] && ((status == 0 || status == 3)); then
    exit "$status"
  fi
  [[ -z $TOUCHED ]] || exit 11
  exit 10
}

# shellcheck disable=SC2317,SC2329 # a trap calls it
stopped_by_signal() {
  trap '' INT TERM
  exit 1
}

# Whether a run that was cut off left the package system half-way: packages of ours, or triggers that they set off.
was_cut_off() {
  if foreign_triggers_wait; then
    refuse "$(triggers_hint)"
  fi
  [[ -e $ROOT$STATE/installing ]] && ((${#INSTALLING[@]} + ${#TRIGGERED[@]}))
}

check() {
  local cut_off=
  say "check: script $IDENTITY"
  if was_cut_off; then
    cut_off=1
    ((${#INSTALLING[@]} == 0)) ||
      say "package  remove ${INSTALLING[*]}, which a run that was cut off left half installed"
    ((${#TRIGGERED[@]} == 0)) ||
      say "package  process the pending triggers of ${TRIGGERED[*]}, which a run that was cut off left"
    gpu_work_is_in_the_open
    no_containers_run
    package_system_is_unlocked
  else
    plan
    if ! nothing_to_do; then
      guards
    fi
    print_plan
  fi
  if refused; then
    print_reasons
    say "check: apply would change nothing and refuse"
    exit 10
  fi
  print_work
  if [[ -z $cut_off ]] && nothing_to_do; then
    say "check: nothing to change"
    exit 0
  fi
  say "check: apply would make these changes"
  exit 3
}

stop_if_refused() {
  refused || return 0
  print_reasons
  if [[ -n $TOUCHED ]]; then
    record "refused: ${REASONS[*]}"
  else
    say "apply: refused, nothing was changed"
  fi
  exit 1
}

begin() {
  [[ -z $TOUCHED ]] || return 0
  TOUCHED=1
  mkdir -p "$ROOT$STATE"
  record "apply '$DISPLAY_TEXT', script $IDENTITY"
}

# The exporter package's own version of its settings, which dpkg left beside ours, and not something of the owner's.
drop_copy() {
  local sum
  grep -qxs prometheus-node-exporter "$ROOT$STATE/installing" && [[ -f $ROOT$NODE_DEFAULTS.dpkg-dist ]] || return 0
  sum=$(md5sum <"$ROOT$NODE_DEFAULTS.dpkg-dist")
  # shellcheck disable=SC2016 # dpkg-query's format
  if dpkg-query -W -f='${Conffiles}\n' prometheus-node-exporter 2>/dev/null |
    grep -xF " $NODE_DEFAULTS ${sum%% *}" >/dev/null; then
    rm -f "$ROOT$NODE_DEFAULTS.dpkg-dist"
  fi
}

# What a run that was cut off did install is there as any package is, and from now on not this script's to remove.
forget_list() {
  restore_directories
  forget_directories
  [[ -e $ROOT$STATE/installing ]] || return 0
  drop_copy
  if grep -qx needrestart "$ROOT$STATE/installing"; then
    recall_needrestart
    forget_needrestart
  fi
  rm -f "$ROOT$STATE/installing"
}

apply() {
  local service path
  local -a settled=()
  if was_cut_off; then
    gpu_work_is_in_the_open
    no_containers_run
    package_system_is_unlocked
    stop_if_refused
    begin
    record_work
    PHASE=removing
    ((${#INSTALLING[@]} == 0)) ||
      record "removing ${INSTALLING[*]}, which a run that was cut off left half installed"
    drop_copy
    recall_needrestart
    if ! remove_packages; then
      exit 1
    fi
    restore_directories
    forget_directories
    forget_needrestart
    PHASE=
  fi
  INSTALLING=()

  plan
  if refused || ! nothing_to_do; then
    guards
  fi
  stop_if_refused
  if nothing_to_do; then
    # after the recovery of a run that was cut off this belongs in the record
    [[ -n $TOUCHED ]] || say "apply: nothing to change"
    [[ -z $TOUCHED ]] || CLOSING="apply: nothing to change"
    exit 0
  fi
  # the download can have taken minutes
  if ((${#MISSING[@]})); then
    gpu_work_is_in_the_open
    no_containers_run
    package_system_is_unlocked
    package_system_is_whole
    stop_if_refused
  fi

  begin
  record_work
  forget_list
  if [[ -f $ROOT$STATE/pending ]]; then
    mapfile -t OWED <"$ROOT$STATE/pending"
  fi
  read_saved
  # with its package there, the exporter's files are no longer a step to undo: it starts with them
  if installed prometheus-node-exporter; then
    forget "${EXPORTER_FILES[@]}"
  fi
  EARLIER=(${SAVED[@]+"${SAVED[@]}"})
  STEP="preparing"
  PHASE=changing
  write_pending
  prepare_files
  if ((${#MISSING[@]})); then
    install_packages
    plan
    stop_if_refused
    write_pending
    prepare_files
  fi
  install_files
  PHASE=services
  warn_of_containers
  ((${#SAVED[@]} == 0)) || record "wrote ${SAVED[*]}"
  ((${#TO_ENABLE[@]} == 0)) || record "enabled ${TO_ENABLE[*]}"
  forget_directories
  write_list installing
  for path in ${SAVED[@]+"${SAVED[@]}"}; do
    service=$(service_of "$path")
    if [[ -z $service ]] || ! has "$service" ${PENDING[@]+"${PENDING[@]}"}; then
      settled+=("$path")
    fi
  done
  MADE=()
  forget ${settled[@]+"${settled[@]}"}
  take_token
  for service in "${SERVICES[@]}"; do
    if has "$service" ${PENDING[@]+"${PENDING[@]}"}; then
      restart_service "$service"
    fi
  done
  PHASE=
  if [[ -n $INCOMPLETE ]]; then
    CLOSING="apply: done, except for the step that takes the metrics token, which runs again at the next boot"
    exit 1
  fi
  CLOSING="apply: done"
  exit 0
}

main() {
  local mode=${1:-} path package state
  # for everything that runs here, the traps included
  exec </dev/null
  case $mode:$# in
    check:1 | check:2 | apply:2) ;;
    *)
      echo "usage: FILE check [DISPLAY] | apply DISPLAY" >&2
      exit 12
      ;;
  esac
  DISPLAY_TEXT=${2:-}
  if [[ $# == 2 && (-z $DISPLAY_TEXT || $DISPLAY_TEXT == *[[:cntrl:]]*) ]]; then
    echo "the image's display text must be one line" >&2
    exit 12
  fi
  if [[ -z $ROOT ]] && ((EUID != 0)); then
    echo "run this as root" >&2
    exit 12
  fi
  exec 8>&1
  export PATH LC_ALL=C.UTF-8
  unset APT_CONFIG
  umask 022
  # a handler, unlike an ignored signal, is not inherited by the programs started here
  trap : PIPE
  trap '' HUP
  trap stopped_by_signal INT TERM
  trap 'FAILED="line $LINENO, status $?: $BASH_COMMAND"' ERR
  trap finish EXIT

  this_is_our_image
  # a run whose session was lost may still be at work; the lock is on a file that every such instance has
  if ! refused; then
    exec 9<"$ROOT/usr/local/bin/vmagent"
    if [[ $mode == apply ]]; then
      flock -n 9 || refuse "a check or another run of this script is at work"
    else
      flock -n -s 9 || refuse "a check or another run of this script is at work"
    fi
  fi
  if refused; then
    print_reasons
    say "$mode: refused, nothing was changed"
    exit 10
  fi
  if [[ $mode == apply ]]; then
    # of runs that were killed: whoever has the lock knows that none is at work
    for path in "$ROOT$WORK_PARENT"/snucse-retrofit.*; do
      if [[ ${path##*/} =~ ^snucse-retrofit\.[A-Za-z0-9]{10}$ && -d $path && ! -L $path && $(stat -c %u "$path") == "$(id -u)" ]]; then
        rm -rf "$path"
      fi
    done
  fi
  WORK=$(mktemp -d "$ROOT$WORK_PARENT/snucse-retrofit.XXXXXXXXXX")
  # apt's downloads run as a user of its own, and what they and others keep for a moment goes with the rest
  chmod 755 "$WORK"
  mkdir -m 700 "$WORK/tmp"
  chown _apt "$WORK/tmp" 2>/dev/null || :
  export TMPDIR=$WORK/tmp
  # the session gets this script's own lines alone; what programs complain of is told at the end
  exec 2>"$WORK/messages"
  unpack "$WORK/source"
  if [[ -f $ROOT$STATE/installing ]]; then
    # A package that is whole by now, or removed, can be the owner's: only what a cut-off installation leaves counts.
    while read -r -u 3 package; do
      state=$(package_state "$package")
      if has "$package" "${PACKAGES[@]}" &&
        has "$state" half-installed unpacked half-configured triggers-awaited triggers-pending; then
        INSTALLING+=("$package")
      fi
    done 3<"$ROOT$STATE/installing"
  fi
  if [[ $# == 1 && -f $ROOT/etc/snucse-cloud/image ]]; then
    DISPLAY_TEXT=$(<"$ROOT/etc/snucse-cloud/image")
  fi
  case $mode in
    check) check ;;
    apply) apply ;;
  esac
}

SELF=${BASH_SOURCE[0]:-}
case $SELF in
  '' | /dev/* | /proc/*)
    echo "this is not to be read from standard input: run it from a file" >&2
    exit 12
    ;;
esac

# The files it carries, in comments: none of these lines can run.
# @FILES@

main "$@"
exit
