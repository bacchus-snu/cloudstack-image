#!/bin/sh
# usage: driver-version.sh BRANCH USER_SPACE [KERNEL_MODULE...]
# Succeeds when the driver's user space is a version of the branch and every kernel module given, those of the
# kernel the image boots, is that version.
set -eu
branch=$1 user_space=$2
shift 2
case $user_space in
  "$branch".*) ;;
  *)
    echo "The driver's user space is version '$user_space', not of branch $branch." >&2
    exit 1
    ;;
esac
if [ $# -eq 0 ]; then
  echo "The kernel that the image boots has no NVIDIA module." >&2
  exit 1
fi
for module; do
  if [ "$module" != "$user_space" ]; then
    echo "An NVIDIA kernel module is version $module and the driver's user space $user_space: the archive has not caught up, build again later." >&2
    exit 1
  fi
done
