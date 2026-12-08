# Shared by build.sh and deploy.sh: resolves what an image build should use.
# Sets KPTNCOOK_VERSION (newest stable, non-yanked kptncook on PyPI) and
# BASE_IMAGE (python:3.12-slim pinned to its current digest).

resolve_build_inputs() {
  KPTNCOOK_VERSION="$(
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
  # RepoDigests holds the multi-platform index digest, so the pin is valid for
  # any target platform, not only the one this machine runs.
  BASE_IMAGE="$(docker image inspect --format '{{index .RepoDigests 0}}' "$base_tag")"
  case "$BASE_IMAGE" in
    *@sha256:*) ;;
    *) echo "Could not resolve a digest for $base_tag" >&2; return 1 ;;
  esac
  export KPTNCOOK_VERSION BASE_IMAGE
}
