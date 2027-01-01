#!/usr/bin/env bash
set -euo pipefail

# Mount the image in a mount namespace of our own. Otherwise the mounts
# propagate into the private namespaces of running services (systemd-logind,
# chronyd, ...), unmounting here leaves them mounted there, and the filesystem
# is never cleanly unmounted or written out before the image is converted.
if [[ -z ${BUILD_IMAGE_NAMESPACE:-} ]]; then
  exec env BUILD_IMAGE_NAMESPACE=1 unshare --mount --propagation private "$0" "$@"
fi

CUDA_KEYRING=cuda-keyring_1.1-1_all.deb
DCGM_EXPORTER_VERSION=4.8.4.3955-1
VMAGENT_VERSION=v1.156.0
DRIVER_FLAVOR=open
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
GUEST_DIR="$SCRIPT_DIR/guest"

while (($#)); do
  case "$1" in
    --source)
      SOURCE="$2"
      shift 2
      ;;
    --dest)
      DEST="$2"
      shift 2
      ;;
    --driver)
      DRIVER="$2"
      shift 2
      ;;
    --display)
      IMAGE_DISPLAY="$2"
      shift 2
      ;;
    --driver-file)
      DRIVER_FILE="$2"
      shift 2
      ;;
    --driver-flavor)
      DRIVER_FLAVOR="$2"
      shift 2
      ;;
    --cuda-repo)
      CUDA_REPO="$2"
      shift 2
      ;;
    --cuda-keyring)
      CUDA_KEYRING="$2"
      shift 2
      ;;
    --dcgm-exporter)
      DCGM_EXPORTER_VERSION="$2"
      shift 2
      ;;
    --vmagent)
      VMAGENT_VERSION="$2"
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

: "${SOURCE:?--source is required}"
: "${DEST:?--dest is required}"
: "${DRIVER:?--driver is required}"
: "${IMAGE_DISPLAY:?--display is required}"
: "${DRIVER_FILE:?--driver-file is required}"

if ((EUID != 0)); then
  echo "Run this script as root." >&2
  exit 1
fi

case "$DRIVER_FLAVOR" in
  open) DRIVER_SUFFIX=-open ;;
  proprietary) DRIVER_SUFFIX= ;;
  *)
    echo "--driver-flavor must be open or proprietary" >&2
    exit 1
    ;;
esac

BASE_URL="${SOURCE%/*}"
IMG_NAME="${SOURCE##*/}"
if [[ -z ${CUDA_REPO:-} ]]; then
  if [[ ! $IMG_NAME =~ ubuntu-([0-9]+)\.([0-9]+) ]]; then
    echo "Cannot determine the Ubuntu version from $IMG_NAME; pass --cuda-repo." >&2
    exit 1
  fi
  CUDA_REPO="https://developer.download.nvidia.com/compute/cuda/repos/ubuntu${BASH_REMATCH[1]}${BASH_REMATCH[2]}/x86_64"
fi

DEST=$(realpath -m "$DEST")
DRIVER_FILE=$(realpath -m "$DRIVER_FILE")
mkdir -p "$(dirname "$DEST")"
WORK_DIR=$(mktemp -d)
ROOT_DIR="$WORK_DIR/root"
LOOP_DEVICE=
cleanup() {
  if mountpoint -q "$ROOT_DIR"; then
    umount -R "$ROOT_DIR"
  fi
  if [[ -n $LOOP_DEVICE ]]; then
    losetup --detach "$LOOP_DEVICE"
  fi
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT
cd "$WORK_DIR"

VMUTILS="vmutils-linux-amd64-$VMAGENT_VERSION"
VMUTILS_URL="https://github.com/VictoriaMetrics/VictoriaMetrics/releases/download/$VMAGENT_VERSION"

wget --no-verbose -O "$IMG_NAME" "$SOURCE"
wget --no-verbose -O SHA256SUMS "$BASE_URL/SHA256SUMS"
awk -v name="$IMG_NAME" '$2 == name || $2 == "*" name { print; found=1 } END { if (!found) exit 1 }' SHA256SUMS >source.sha256
sha256sum -c source.sha256

wget --no-verbose -O cuda-keyring.deb "$CUDA_REPO/$CUDA_KEYRING"
wget --no-verbose -O "$VMUTILS.tar.gz" "$VMUTILS_URL/$VMUTILS.tar.gz"
wget --no-verbose -O "${VMUTILS}_checksums.txt" "$VMUTILS_URL/${VMUTILS}_checksums.txt"
awk -v name="$VMUTILS.tar.gz" '$2 == name || $2 == "*" name { print; found=1 } END { if (!found) exit 1 }' "${VMUTILS}_checksums.txt" >vmutils.sha256
sha256sum -c vmutils.sha256
tar -xzf "$VMUTILS.tar.gz" --no-same-owner vmagent-prod

# The NVIDIA kernel module and the driver's user space must be the same
# version, and a new module only loads at boot. Updating either while the VM
# runs breaks the GPU until it reboots, so unattended upgrades leave the kernel
# and the driver alone; a manual apt upgrade and reboot moves them together.
UNATTENDED_UPGRADES='Unattended-Upgrade::Package-Blacklist {
    "linux-(image|modules|headers|generic|virtual)";
    "nvidia-";
    "libnvidia-";
};
'

qemu-img convert -f qcow2 -O raw "$IMG_NAME" work.raw
rm "$IMG_NAME"
qemu-img resize -f raw work.raw 16G
LOOP_DEVICE=$(losetup --find --show --partscan "$WORK_DIR/work.raw")
udevadm settle --timeout=30
growpart "$LOOP_DEVICE" 1
udevadm settle --timeout=30
BOOT_DEVICE=$(lsblk --raw --noheadings --paths --output NAME,LABEL "$LOOP_DEVICE" | awk '$2 == "BOOT" {print $1}')
EFI_DEVICE=$(lsblk --raw --noheadings --paths --output NAME,LABEL "$LOOP_DEVICE" | awk '$2 == "UEFI" {print $1}')
: "${BOOT_DEVICE:?Image must contain a BOOT partition}"
: "${EFI_DEVICE:?Image must contain a UEFI partition}"

mkdir "$ROOT_DIR"
mount "${LOOP_DEVICE}p1" "$ROOT_DIR"
resize2fs "${LOOP_DEVICE}p1"
mount "$BOOT_DEVICE" "$ROOT_DIR/boot"
mount "$EFI_DEVICE" "$ROOT_DIR/boot/efi"
mount --rbind /dev "$ROOT_DIR/dev"
mount --make-rslave "$ROOT_DIR/dev"
mount -t proc proc "$ROOT_DIR/proc"
mount -t sysfs sysfs "$ROOT_DIR/sys"
cp -a "$ROOT_DIR/etc/resolv.conf" resolv.conf
rm "$ROOT_DIR/etc/resolv.conf"
cp -L /etc/resolv.conf "$ROOT_DIR/etc/resolv.conf"
printf '#!/bin/sh\nexit 101\n' >"$ROOT_DIR/usr/sbin/policy-rc.d"
chmod 755 "$ROOT_DIR/usr/sbin/policy-rc.d"
# Maintainer scripts ask uname for the running kernel and rebuild its
# initramfs; here that is the build host's kernel, which the image does not
# have. Until the image is finished, uname -r names the image's newest kernel.
UNAME=$(chroot "$ROOT_DIR" readlink -f /usr/bin/uname)
chroot "$ROOT_DIR" dpkg-divert --quiet --local --rename --divert /usr/bin/uname.distrib --add /usr/bin/uname
if [[ $UNAME == /usr/bin/uname ]]; then
  UNAME=/usr/bin/uname.distrib
fi
cat >"$ROOT_DIR/usr/bin/uname" <<EOF
#!/bin/sh
if [ "\$*" = -r ]; then
  linux-version list | linux-version sort | tail -n 1
else
  exec $UNAME "\$@"
fi
EOF
chmod 755 "$ROOT_DIR/usr/bin/uname"

export DEBIAN_FRONTEND=noninteractive SYSTEMD_OFFLINE=1
chroot "$ROOT_DIR" apt-get update --error-on=any
chroot "$ROOT_DIR" apt-get -y \
  -o Dpkg::Options::=--force-confdef \
  -o Dpkg::Options::=--force-confold \
  upgrade --with-new-pkgs
chroot "$ROOT_DIR" apt-get install -y --no-install-recommends \
  "linux-modules-nvidia-${DRIVER}-server${DRIVER_SUFFIX}-generic" \
  "nvidia-headless-no-dkms-${DRIVER}-server${DRIVER_SUFFIX}" \
  "nvidia-utils-${DRIVER}-server" \
  prometheus-node-exporter python3-pynvml zsh-common
# shellcheck disable=SC2016 # ${...} is dpkg-query's format, not the shell's
chroot "$ROOT_DIR" dpkg-query -W -f='${source:Upstream-Version}\n' \
  "nvidia-utils-${DRIVER}-server" >driver-version
# The kernel's own hook rewrites the boot loader's configuration, but not
# where it takes the build host for a container. The image must boot the
# kernel that has the driver's modules, and at the user space's version: the
# archive can hold the two at different versions for a while.
chroot "$ROOT_DIR" update-grub
BOOT_KERNEL=$(grep -m 1 -oE 'vmlinuz-[^ ]+' "$ROOT_DIR/boot/grub/grub.cfg")
# The module that this kernel loads under the name nvidia, as its module index
# resolves it: files named after the module are not all modules.
MODULE_VERSION=$(chroot "$ROOT_DIR" modinfo -k "${BOOT_KERNEL#vmlinuz-}" -F version nvidia) || MODULE_VERSION=
# shellcheck disable=SC2086 # no argument when the kernel has no such module
"$SCRIPT_DIR/driver-version.sh" "$DRIVER" "$(<driver-version)" $MODULE_VERSION
install -m 644 cuda-keyring.deb "$ROOT_DIR/tmp/cuda-keyring.deb"
chroot "$ROOT_DIR" dpkg -i /tmp/cuda-keyring.deb
rm "$ROOT_DIR/tmp/cuda-keyring.deb"
chroot "$ROOT_DIR" apt-get update --error-on=any
chroot "$ROOT_DIR" apt-get install -y --no-install-recommends \
  datacenter-gpu-manager-4-core datacenter-gpu-manager-4-proprietary \
  "datacenter-gpu-manager-exporter=$DCGM_EXPORTER_VERSION"
# The exporter is built against one DCGM release: hold DCGM and the exporter
# together, so that an apt upgrade cannot move one without the other.
# shellcheck disable=SC2016 # ${...} is dpkg-query's format, not the shell's
chroot "$ROOT_DIR" dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' \
  'datacenter-gpu-manager*' 'libdcgm*' dcgmi nv-hostengine |
  awk '$1 == "ii" { print $2 }' >dcgm-packages
chroot "$ROOT_DIR" xargs apt-mark hold <dcgm-packages
install -m 755 vmagent-prod "$ROOT_DIR/usr/local/bin/vmagent"
printf '%s' "$UNATTENDED_UPGRADES" >"$ROOT_DIR/etc/apt/apt.conf.d/51nvidia-unattended-upgrades"

# zsh-common is installed above so that the installer edits its conffile: a file
# that existed before the package would make apt stop to ask about it.
"$SCRIPT_DIR/install-guest.sh" install "$ROOT_DIR" "$WORK_DIR/guest" "$IMAGE_DISPLAY" >installed
# what the check of the finished disk compares: pairs of source and path in the image
INSTALLED=()
while read -r mode _ path; do
  if [[ $mode != append ]]; then
    INSTALLED+=("$WORK_DIR/guest$path" "$path")
  fi
done <installed

chroot "$ROOT_DIR" useradd --system --no-create-home --shell /usr/sbin/nologin vmagent
chroot "$ROOT_DIR" systemctl enable nvidia-dcgm.service nvidia-dcgm-exporter.service \
  prometheus-node-exporter.service gpu-processes.service vmagent.service
chroot "$ROOT_DIR" apt-get clean
chroot "$ROOT_DIR" cloud-init clean --logs
truncate -s 0 "$ROOT_DIR/etc/machine-id"
rm "$ROOT_DIR/usr/bin/uname"
chroot "$ROOT_DIR" dpkg-divert --quiet --local --rename --remove /usr/bin/uname
rm "$ROOT_DIR/usr/sbin/policy-rc.d" "$ROOT_DIR/etc/resolv.conf"
cp -a resolv.conf "$ROOT_DIR/etc/resolv.conf"
# Files written above without fsync may still be only in the page cache;
# unmounting alone has left them empty in the image.
sync --file-system "$ROOT_DIR"
fstrim "$ROOT_DIR"
umount -R "$ROOT_DIR"
losetup --detach "$LOOP_DEVICE"
# The loop device stays while anything still has the filesystem mounted.
if losetup "$LOOP_DEVICE" >/dev/null 2>&1; then
  echo "warning: $LOOP_DEVICE is still in use after unmounting; held by:" >&2
  grep -l "${LOOP_DEVICE#/dev/}p" /proc/[0-9]*/mountinfo 2>/dev/null |
    while read -r info; do
      pid=${info#/proc/}
      pid=${pid%/mountinfo}
      echo "  $pid $(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null)" >&2
    done || true
fi
LOOP_DEVICE=

# Read the finished disk afresh and check that the files we wrote reached it.
# The device is writable so that ext4 can replay its journal if it was not
# cleanly unmounted; the filesystem itself is mounted read-only.
LOOP_DEVICE=$(losetup --find --show --partscan "$WORK_DIR/work.raw")
udevadm settle --timeout=30
mount -o ro "${LOOP_DEVICE}p1" "$ROOT_DIR"
cmp vmagent-prod "$ROOT_DIR/usr/local/bin/vmagent"
if [[ -e $ROOT_DIR/usr/bin/uname.distrib || -e $ROOT_DIR/usr/sbin/policy-rc.d ]] ||
  grep -qs linux-version "$ROOT_DIR/usr/bin/uname"; then
  echo "The image still holds the build's stand-ins." >&2
  exit 1
fi
for ((i = 0; i < ${#INSTALLED[@]}; i += 2)); do
  cmp "${INSTALLED[i]}" "$ROOT_DIR${INSTALLED[i + 1]}"
done
tail -n 1 "$GUEST_DIR/zprofile" | grep -qxFf - "$ROOT_DIR/etc/zsh/zprofile"
umount "$ROOT_DIR"
losetup --detach "$LOOP_DEVICE"
LOOP_DEVICE=

qemu-img convert -f raw -O qcow2 -c work.raw "$DEST"
qemu-img check "$DEST"
install -m 644 driver-version "$DRIVER_FILE"
cd "$(dirname "$DEST")"
sha256sum "$(basename "$DEST")" >"$DEST.sha256"
