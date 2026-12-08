#!/bin/sh
# Builds the image for this machine with Docker Compose.
set -eu
cd "$(dirname "$0")"
. ./build-common.sh

resolve_build_inputs
echo "Building with kptncook $KPTNCOOK_VERSION on $BASE_IMAGE"
docker compose build --no-cache sync
