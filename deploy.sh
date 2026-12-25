#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PROFILE=${1:?Usage: deploy.sh a100|gtx1080 DEST}
DEST=${2:?Usage: deploy.sh a100|gtx1080 DEST}
case "$PROFILE" in
  a100)
    DRIVER=620
    DRIVER_FLAVOR=open
    ;;
  gtx1080)
    DRIVER=580
    DRIVER_FLAVOR=proprietary
    ;;
  *)
    echo "Unknown profile: $PROFILE" >&2
    exit 1
    ;;
esac

UBUNTU_RELEASES_URL=https://cloud-images.ubuntu.com/releases/resolute
if [[ -z ${SOURCE_URL:-} ]]; then
  LATEST_RELEASE=$(curl -fsSL "$UBUNTU_RELEASES_URL/" | grep -oE 'release-[0-9]{8}' | sort -u | tail -n 1)
  : "${LATEST_RELEASE:?Failed to find the latest Ubuntu 26.04 release directory}"
  SOURCE_URL="$UBUNTU_RELEASES_URL/$LATEST_RELEASE/ubuntu-26.04-server-cloudimg-amd64.img"
fi
echo "Using base image: $SOURCE_URL"

./build_image.sh \
  --source "$SOURCE_URL" \
  --dest "$DEST" \
  --driver "$DRIVER" \
  --driver-flavor "$DRIVER_FLAVOR" \
  --cuda-keyring cuda-keyring_1.1-1_all.deb \
  --dcgm-exporter 4.8.4.3955-1 \
  --vmagent v1.156.0
