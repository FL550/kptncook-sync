# Implementation status

Snapshot of `tandoor-sync/` against `PLAN.md`, taken 2026-12-08 at commit `7a4cf09`.

Test run: `uv sync --extra test && uv run pytest -q` → **27 passed, 1 skipped** (the skipped test is the opt-in Tandoor integration test). Upstream package resolved locally: `kptncook 0.0.40`, which has every interface the adapter checks for (`list_favorites`, `resolve_recipe_summaries`, `TandoorExporter.get_recipe_payload`, `TandoorExporter.get_cover_image_bytes`).

## What is implemented

| Plan item | Status | Where |
|---|---|---|
| 1. Service skeleton, PyPI dependency, config | Done | `pyproject.toml`, `Dockerfile`, `build.sh`, `config.py` |
| 2. Favorites acquisition and normalization | Done (all-or-nothing, see below) | `source.py` |
| 3. Tandoor API adapter | Done, not verified against a live instance | `tandoor.py` |
| 4. Durable history and crash-safe state machine | Done | `state.py`, `locking.py`, `sync.py` |
| 5. Reconciliation CLI and logging | Done | `cli.py` |
| 6. Packaging and deployment docs | Done | `compose.yaml`, `tandoor-sync/README.md` |
| 7. Verification | Partial | `tests/` |

**Build and dependency.** `build.sh` asks PyPI for the newest non-yanked stable `kptncook` release and builds with `--pull --no-cache`. The Dockerfile pins that exact version, verifies it, writes it to `/usr/share/kptncook-version`, checks the required upstream interfaces at build time, and runs as UID 10001. The service also checks the interfaces again at runtime and logs the resolved version on startup.

**Configuration.** Values come from environment variables. Both base URLs must be HTTPS (localhost may use HTTP) and must not contain credentials or a query string. Timeout, interval and space ID are range-checked. `KPTNCOOK_FAVORITES_COMPLETE` defaults to `false` and blocks every source request until set to `true`.

**Source.** Favorites are fetched and resolved to full recipes, and each recipe is validated with the upstream `Recipe` model. The canonical OID is the identity. UID aliases are mapped onto OIDs and duplicates are removed. Conflicting aliases, unresolved entries and non-list responses all abort the run before anything is written. An empty list is treated as a successful no-op. Auth failures (401/403), other HTTP errors and transport failures each produce a distinct error. The KptnCook HTTP client does not follow redirects, and its timeout is forced to the configured value.

**Destination.** The payload comes from the upstream ZIP exporter. The service removes the top-level `ingredients` list and merges it into the nested step ingredients, carrying group headers over as ingredient notes and adding nothing twice. It sets `cookbook` to the space ID and drops `null`s. A payload without a title or steps, or with a malformed ingredient, fails validation. The service also refuses to send a payload that contains a configured secret or a URL with credentials or a query string. Recipes are created with `POST api/recipe/`, and a create only counts as successful when the response has a positive integer ID. The cover is uploaded as multipart to `api/recipe/{id}/image/`. Redirects are not followed.

**State.** History lives in SQLite (`synchronous=FULL`, `journal_mode=DELETE`) with a schema version, and it is bound to the source account label and the Tandoor URL plus space. If either changes, the service raises an error. Each record moves through `in_flight` → `imported` (permanent tombstone) or `uncertain`. Any `in_flight` record left over at startup becomes `uncertain`. An `flock` on the state file plus an in-process lock means only one sync or admin command can run at a time.

**Operations.** The service runs once at startup, then sleeps the configured interval after each completed run. SIGTERM/SIGINT stop it between runs. The CLI has three commands: `list-uncertain`, `mark-imported SOURCE_OID DESTINATION_ID` and `clear-for-retry SOURCE_OID --confirm-no-remote-recipe`, with input validation. Each run ends with a one-line summary. Compose runs a read-only root filesystem, `cap_drop: ALL`, `no-new-privileges`, a named volume, `restart: unless-stopped` and a 150 s stop grace period. The README covers token setup, the completeness probe, backup and restore, reconciliation, reset and limitations.

## What is left

**Live Tandoor verification has not been done.** `tests/test_tandoor_integration.py` exists but is opt-in, and nothing in the repo shows it was ever run against Tandoor 2.7.2 or the current release. Until it runs, these remain unconfirmed: how the space is chosen (Tandoor's recipe serializer takes the space from the request, not from a `cookbook` field, and DRF silently drops unknown fields, so `TANDOOR_SPACE_ID` most likely only serves as the history binding), the format of nested ingredients and units, the multipart image field name, and token scopes. This is the biggest open risk.

**The KptnCook inventory has not been verified.** It is still unknown whether `/accounts/me/favorites` paginates or truncates. Today the only guard is the manual `KPTNCOOK_FAVORITES_COMPLETE` gate.

**Missing tests from plan item 7:**
- a crash at each write boundary (after `begin_create`, after a successful POST but before `mark_imported`, and a failure of `mark_imported` itself)
- persistence failures (disk full, read-only volume)
- overlapping runs and lock contention (`locking.py` has no tests)
- timeouts as such, as opposed to generic exceptions
- the CLI admin commands end to end (`cli.py` has no tests)
- the scheduler loop and signal handling
- schema-version mismatch
- a Docker image build test, including the build-time interface check
- a Compose run with a mounted volume and UID 10001 ownership

**No lint or type checking is configured.** The plan asks for formatting, lint and type checks, but there is no ruff or mypy configuration and no CI.

## Changes made since the snapshot

All items from the original "What should be changed" list are implemented, with tests written first. Test run on Python 3.12: **42 passed, 1 skipped**. The Docker image build and `build.sh` have not been run since these changes (no Docker daemon was available).

1. **Tandoor ID is logged before it is saved.** If saving it fails, the error names the exact `mark-imported` command and the run stops with a `StateError`.
2. **Permanent errors stop the container.** These are configuration errors, `StateError` (binding mismatch, unknown schema, failed writes), the completeness gate, and an incompatible `kptncook` release (`FatalSourceError`). Transient errors are still retried after the interval.
3. **Lang/store fields removed.** The service no longer has its own lang/store settings. The docs now say that the `kptncook` package reads `KPTNCOOK_LANG`, `KPTNCOOK_STORE` and the API key (for cover downloads) from the environment. The cover download keeps upstream's host allowlist for redirects and its 60 s limit.
4. **`KPTNCOOK_HOME` moved out of the state volume.** It now points to `/opt/kptncook-home`, an empty, root-owned, read-only directory. Compose sets it explicitly, so `.env` cannot override it.
5. **Uncertain records show title and source URL.** History schema v2 stores both, and v1 databases are migrated automatically. `list-uncertain` prints them, with whitespace normalized and `-` where a value is unknown.
6. **Unresolved favorites are skipped and reported.** The rest of the favorites are still imported, and the summary has a new `unresolved` counter. Conflicting identities, or a response where nothing resolves, still stop the run.
7. **Query strings in URLs are allowed.** Configured secrets and URLs with a user name or password are still rejected.
8. **Run-summary counters no longer overlap.** `already_handled` counts only imported records.
9. **`get_favorites` fallback removed** from the source, the Dockerfile and the README probe.
10. **Repository cleaned up.** `.DS_Store` is untracked and `.gitignore` now covers `.DS_Store`, `.venv/`, `*.egg-info/`, `.pytest_cache/` and `uv.lock`. Upstream links point to <https://github.com/ephes/kptncook>, and a top-level README was added.
11. **Minor items:**
    - Lock contention raises `StateLockedError` and is logged as a one-line warning.
    - `build.sh` pins `python:3.12-slim` to its digest and records it in the `org.opencontainers.image.base.name` label.
    - Python support is now 3.12 only (`requires-python = ">=3.12,<3.13"`, `.python-version`), with no committed lock file.

The newer tests also cover some of the gaps listed under "What is left": lock contention, the scheduler loop's error handling, schema-version mismatch, and the `list-uncertain` command. The other gaps in that section are still open.
