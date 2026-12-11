from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .config import Settings
from .locking import locked_state
from .source import FavoriteRecipe, KptnCookSource, SourceError
from .state import StateError, StateStore
from .tandoor import TandoorClient, TandoorError, apply_keyword_aliases

logger = logging.getLogger(__name__)


@dataclass
class RunSummary:
    favorites: int = 0
    unresolved: int = 0
    imported: int = 0
    # Counters below are mutually exclusive: each favorite lands in at most one.
    already_handled: int = 0
    uncertain: int = 0
    image_warnings: int = 0
    failed: int = 0


def _cover_bytes(exporter: Any, recipe: object) -> bytes | None:
    try:
        return exporter.get_cover_image_bytes(recipe)
    except Exception as exc:
        logger.warning("Cover download skipped (%s)", type(exc).__name__)
        return None


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def sync_once(
    settings: Settings,
    source: KptnCookSource | None = None,
    destination: TandoorClient | None = None,
    exporter: Any | None = None,
) -> RunSummary:
    store = StateStore(settings.state_path, settings.kptncook_account_id, settings.destination_identity)
    summary = RunSummary()
    with locked_state(settings.state_path):
        store.initialize()
        own_source = source is None
        own_destination = destination is None
        source = source or KptnCookSource(settings)
        destination = destination or TandoorClient(settings)
        try:
            fetched = source.fetch_all()
            favorites = fetched.favorites
            summary.favorites = len(favorites)
            summary.unresolved = len(fetched.unresolved)
            if exporter is None:
                try:
                    from kptncook.tandoor import TandoorExporter
                    exporter = TandoorExporter()
                except ImportError as exc:
                    raise SourceError("Installed kptncook release lacks its Tandoor converter") from exc
            # Loaded once per run: a failed lookup fails the run (retried next
            # interval) rather than importing recipes with unmapped tags.
            aliases = destination.load_keyword_aliases()
            for favorite in favorites:
                status = store.get_status(favorite.oid)
                if status in {"uncertain", "in_flight"}:
                    summary.uncertain += 1
                    logger.error("Source recipe %s is blocked for manual reconciliation", favorite.oid)
                    continue
                if status is not None:
                    summary.already_handled += 1
                    continue
                try:
                    payload = destination.build_payload(exporter, favorite.recipe, settings.tandoor_space_id)
                    apply_keyword_aliases(payload, aliases)
                    destination.ensure_no_secrets(
                        payload,
                        (settings.kptncook_api_key, settings.kptncook_access_token),
                    )
                except Exception as exc:
                    summary.failed += 1
                    detail = str(exc) if isinstance(exc, TandoorError) else type(exc).__name__
                    logger.error("Source recipe %s: conversion failed (%s)", favorite.oid, detail)
                    continue
                image = _cover_bytes(exporter, favorite.recipe)
                store.begin_create(
                    favorite.oid,
                    title=payload.get("name"),
                    source_url=_optional_str(payload.get("source_url")),
                )
                try:
                    destination_id = destination.create_recipe(payload)
                except Exception as exc:
                    try:
                        store.mark_uncertain(favorite.oid)
                    except Exception:
                        logger.exception("Could not persist uncertain state for source recipe %s", favorite.oid)
                    summary.uncertain += 1
                    detail = str(exc) if isinstance(exc, TandoorError) else type(exc).__name__
                    logger.error("Source recipe %s: %s", favorite.oid, detail)
                    continue
                # Log the ID first: if persisting it fails, this line is the only
                # record an operator can use for `mark-imported`.
                logger.info(
                    "Source recipe %s created as Tandoor recipe %d", favorite.oid, destination_id
                )
                # Persist the tombstone before the nonessential image request.
                try:
                    store.mark_imported(favorite.oid, destination_id)
                except StateError as exc:
                    logger.error(
                        "Source recipe %s was created as Tandoor recipe %d, but the import "
                        "could not be saved to history (%s). Stopping; after fixing storage, run "
                        "`mark-imported %s %d`.",
                        favorite.oid,
                        destination_id,
                        exc,
                        favorite.oid,
                        destination_id,
                    )
                    raise StateError(
                        f"Could not record import of source recipe {favorite.oid} "
                        f"as Tandoor recipe {destination_id}"
                    ) from exc
                summary.imported += 1
                if image is not None:
                    try:
                        destination.upload_cover(destination_id, image)
                    except Exception as exc:
                        summary.image_warnings += 1
                        detail = str(exc) if isinstance(exc, TandoorError) else type(exc).__name__
                        logger.warning("Source recipe %s: %s", favorite.oid, detail)
        finally:
            if own_source:
                source.close()
            if own_destination:
                destination.close()
    logger.info(
        "Sync complete: favorites=%d unresolved=%d imported=%d already_handled=%d "
        "uncertain=%d image_warnings=%d failed=%d",
        summary.favorites,
        summary.unresolved,
        summary.imported,
        summary.already_handled,
        summary.uncertain,
        summary.image_warnings,
        summary.failed,
    )
    return summary

