#!/bin/sh
set -eu

version="$(
  curl -fsSL https://pypi.org/pypi/kptncook/json |
    python3 -c '
import json
import sys
from pip._vendor.packaging.version import InvalidVersion, Version

releases = json.load(sys.stdin)["releases"]
stable = []
for raw_version, files in releases.items():
    try:
        version = Version(raw_version)
    except InvalidVersion:
        continue
    if files and not version.is_prerelease and not version.is_devrelease:
        if not all(file.get("yanked", False) for file in files):
            stable.append(version)
if not stable:
    raise SystemExit("PyPI returned no non-yanked stable KptnCook release")
print(max(stable))
'
)"

base_tag="python:3.12-slim"
docker pull --quiet "$base_tag" >/dev/null
base_image="$(docker image inspect --format '{{index .RepoDigests 0}}' "$base_tag")"
case "$base_image" in
  *@sha256:*) ;;
  *) echo "Could not resolve a digest for $base_tag" >&2; exit 1 ;;
esac

echo "Building with kptncook $version on $base_image"
export KPTNCOOK_VERSION="$version"
export BASE_IMAGE="$base_image"
docker compose build --no-cache sync
