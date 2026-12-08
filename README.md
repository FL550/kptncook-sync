<div align="center">

# KptnCook → Tandoor sync

**Import your KptnCook favorites into a Tandoor cookbook, automatically and only once.**

[Overview](#overview) • [Prerequisites](#prerequisites) • [Setup](#setup) • [Deploy](#deploy-to-another-host) • [Running tests](#running-tests) • [Operations](#operations)

</div>

## Overview

`tandoor-sync/` is a small Docker service. When it starts, it reads your current KptnCook favorites and creates each new one as a recipe in Tandoor. It then repeats this every 24 hours.

- **Create only.** It never updates or deletes anything in Tandoor. Unfavoriting a recipe in KptnCook does nothing in Tandoor.
- **Each recipe once.** A local SQLite history remembers every imported recipe, so it is never recreated, even if you delete it in Tandoor.
- **No guessing.** If a create request fails and the service can't tell whether Tandoor saved the recipe, it marks the recipe `uncertain` and stops trying. You decide what happens next with a CLI command.
- **Uses the published client.** Recipes are fetched and converted with the latest stable [`kptncook`](https://pypi.org/project/kptncook/) release from PyPI. Its code is not copied or modified.

> [!WARNING]
> The KptnCook mobile API is unofficial and can change without notice. The history starts empty, so the first run can duplicate recipes that are already in Tandoor.

```
kptncook-sync/
├── PLAN.md          # design decisions and requirements
├── STATUS.md        # implementation status and open issues
└── tandoor-sync/    # the service: source, tests, Dockerfile, compose.yaml
```

## Prerequisites

| To… | You need |
|---|---|
| Run the service | Docker Engine with Compose and Buildx, `curl`, Python 3 with `pip`, and network access to PyPI |
| Run the tests | [uv](https://docs.astral.sh/uv/) and Python 3.12 (uv can install it: `uv python install 3.12`) |
| Sync recipes | A KptnCook API key and account access token, plus a Tandoor instance with an API token |

## Setup

All commands are run from `tandoor-sync/`.

```sh
cd tandoor-sync
```

### 1. Configure

Copy the example settings and make the file readable only by you:

```sh
cp .env.example .env
chmod 600 .env
```

Then fill in these values:

| Variable | Description |
|---|---|
| `KPTNCOOK_API_KEY` | KptnCook API key |
| `KPTNCOOK_ACCESS_TOKEN` | Access token for the account whose favorites you want to import |
| `KPTNCOOK_ACCOUNT_ID` | A stable label for that account that isn't secret. The history is tied to it. |
| `KPTNCOOK_LANG`, `KPTNCOOK_STORE` | Source language and regional store. Both default to `de`. The `kptncook` package reads these directly. |
| `KPTNCOOK_FAVORITES_COMPLETE` | Leave this `false` until you have checked the favorites count (step 3). While it is `false`, the container logs an error and exits. |
| `TANDOOR_URL` | Base URL of your Tandoor instance. It must use HTTPS unless it is localhost. |
| `TANDOOR_TOKEN` | Tandoor API token that can create recipes and upload images |
| `TANDOOR_SPACE_ID` | Numeric ID of the target space. The history is tied to it. |
| `SYNC_INTERVAL_SECONDS` | Time between runs. Defaults to `86400` (24 hours). |
| `HTTP_TIMEOUT_SECONDS` | Timeout for each API request, from 1 to 120. Defaults to `30`. |

> [!TIP]
> If you use the `kptncook` CLI, `kptncook setup` and `kptncook kptncook-access-token` can get the API key and access token for you.

### 2. Build the image

```sh
sh build.sh
```

`build.sh` looks up the newest stable `kptncook` release on PyPI, pins `python:3.12-slim` to its current digest, and builds the image without cache. Both are recorded in image labels, and the `kptncook` version is also logged at startup.

> [!IMPORTANT]
> Always build with `sh build.sh`. A plain `docker compose up` or `docker compose build` doesn't pass in the `kptncook` version, so the build fails.

### 3. Check that all your favorites are returned

The service won't do anything until you confirm that KptnCook returns all of your favorites. This read-only check prints how many favorites the API returned:

```sh
docker compose run --rm --entrypoint python sync -c '
from kptncook.api import KptnCookClient
client = KptnCookClient()
try:
    print(f"Favorites returned: {len(client.list_favorites())}")
finally:
    client.close()
'
```

Compare the number with what the KptnCook app shows once its favorites list has fully loaded. If the two match, set `KPTNCOOK_FAVORITES_COMPLETE=true` in `.env`.

### 4. Start

```sh
docker compose up -d
docker compose logs -f sync
```

The container syncs right away and then again after every `SYNC_INTERVAL_SECONDS`. Runs never overlap. Network and API errors are logged and retried on the next run. Errors that need you to act, such as bad configuration or a history problem, stop the container, and Docker keeps restarting it with the error in the logs until you fix it.

### Deploy to another host

`deploy.sh` builds the image for another platform (default `linux/amd64`), saves it as `kptncook-sync.tar` and copies it to a remote Docker host with `scp`:

```sh
sh deploy.sh          # build, save, copy
sh deploy.sh --load   # also run `docker load` on the remote host over ssh
```

It resolves the `kptncook` version and base image the same way as `build.sh`, and tags the image both `kptncook-sync:latest` and `kptncook-sync:<kptncook version>`, so the previous version stays available for rollback. Override the target with `DEPLOY_HOST`, `DEPLOY_DIR`, `PLATFORM` and `IMAGE`; `sh deploy.sh --help` shows the defaults.

On the remote host, copy [`docker-compose.sample.yml`](tandoor-sync/docker-compose.sample.yml) to `docker-compose.yml` and put a filled-in `.env` next to it. The sample has no build section and runs the loaded `kptncook-sync:latest` image with the same hardening as `compose.yaml`, plus log rotation.

## Running tests

### Unit tests

The unit tests use mocked HTTP and a temporary state database, so they never contact KptnCook or Tandoor:

```sh
cd tandoor-sync
uv sync --extra test
uv run pytest
```

To run a single test:

```sh
uv run pytest tests/test_service.py -k uncertain
```

### Tandoor integration test (opt-in)

`tests/test_tandoor_integration.py` creates a temporary recipe in a real Tandoor instance and uploads a JPEG cover. It checks the nested ingredients and the space assignment, then deletes the recipe again. It is skipped unless you set the confirmation variable:

```sh
TANDOOR_INTEGRATION_CONFIRM=I_ACCEPT_DISPOSABLE_TANDOOR_DATA \
TANDOOR_TEST_URL=https://disposable-tandoor.example \
TANDOOR_TEST_TOKEN=... \
TANDOOR_TEST_SPACE_ID=1 \
TANDOOR_TEST_IMAGE=/path/to/test.jpg \
uv run pytest -q tests/test_tandoor_integration.py
```

> [!CAUTION]
> Only point this test at a throwaway Tandoor instance. Never use it on a real recipe library. The token needs permission to create, read, upload images and delete.

## Operations

Some create requests end without a clear answer from Tandoor, for example after a timeout or a crash. The affected recipes are blocked until you look in Tandoor and resolve them yourself. `list-uncertain` shows each one's title and source URL to help you find it:

```sh
docker compose run --rm sync list-uncertain
docker compose run --rm sync mark-imported SOURCE_OID TANDOOR_RECIPE_ID
docker compose run --rm sync clear-for-retry SOURCE_OID --confirm-no-remote-recipe
```

Use `mark-imported` if the recipe exists in Tandoor, and `clear-for-retry` if it doesn't. If you clear a recipe that does exist, the next run creates a duplicate.

The import history is stored in the `sync-state` Docker volume. Back it up whenever you back up Tandoor, because losing it means every favorite is imported again. `docker compose down -v` deletes the history but leaves Tandoor untouched.

For backup and restore commands, more detail on recovery, and the known limitations, see [`tandoor-sync/README.md`](tandoor-sync/README.md). Open issues are tracked in [`STATUS.md`](STATUS.md).
