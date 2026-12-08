#!/bin/sh
# Builds the image for another platform, saves it as a tarball and copies it
# to a remote Docker host.
#
# Usage: sh deploy.sh [--load]
#   --load   also run `docker load` on the remote host after copying.
#
# Settings (environment variables, defaults shown):
#   DEPLOY_HOST=eichhoernchen@192.168.1.15
#   DEPLOY_DIR=/media/data/docker
#   PLATFORM=linux/amd64
#   IMAGE=kptncook-sync
set -eu
cd "$(dirname "$0")"
. ./build-common.sh

DEPLOY_HOST="${DEPLOY_HOST:-eichhoernchen@192.168.1.15}"
DEPLOY_DIR="${DEPLOY_DIR:-/media/data/docker}"
PLATFORM="${PLATFORM:-linux/amd64}"
IMAGE="${IMAGE:-kptncook-sync}"

load=false
for arg in "$@"; do
  case "$arg" in
    --load) load=true ;;
    -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

resolve_build_inputs
tarball="$IMAGE.tar"
remote_tarball="$DEPLOY_DIR/$tarball"

echo "Building $IMAGE for $PLATFORM with kptncook $KPTNCOOK_VERSION on $BASE_IMAGE"
# --provenance=false keeps the image a single-platform manifest that
# `docker save` and `docker load` handle on any Docker version.
docker build \
  --platform "$PLATFORM" \
  --provenance=false \
  --no-cache \
  --build-arg "KPTNCOOK_VERSION=$KPTNCOOK_VERSION" \
  --build-arg "BASE_IMAGE=$BASE_IMAGE" \
  -t "$IMAGE:latest" \
  -t "$IMAGE:$KPTNCOOK_VERSION" \
  .

echo "Saving $IMAGE:latest and $IMAGE:$KPTNCOOK_VERSION to $tarball"
docker save --platform "$PLATFORM" -o "$tarball" "$IMAGE:latest" "$IMAGE:$KPTNCOOK_VERSION"

echo "Copying $tarball to $DEPLOY_HOST:$remote_tarball"
scp "$tarball" "$DEPLOY_HOST:$remote_tarball"
rm -f "$tarball"

if [ "$load" = true ]; then
  echo "Loading the image on $DEPLOY_HOST"
  # shellcheck disable=SC2029 # the path is meant to expand locally
  ssh "$DEPLOY_HOST" "docker load -i '$remote_tarball'"
  echo "Done. On $DEPLOY_HOST, restart with: docker compose up -d"
else
  echo "Done. On $DEPLOY_HOST, run: docker load -i $remote_tarball && docker compose up -d"
fi
