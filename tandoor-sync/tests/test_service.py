from __future__ import annotations

import argparse
import dataclasses
import contextlib
import io
import itertools
import logging
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kptncook_tandoor_sync import cli
from kptncook_tandoor_sync.config import ConfigurationError, Settings
from kptncook_tandoor_sync.locking import StateLockedError, locked_state
from kptncook_tandoor_sync.source import (
    FatalSourceError,
    FetchResult,
    KptnCookSource,
    SourceError,
)
from kptncook_tandoor_sync.state import StateError, StateStore
from kptncook_tandoor_sync.sync import sync_once
from kptncook_tandoor_sync.tandoor import TandoorClient, TandoorError, apply_keyword_aliases


def settings(path: Path) -> Settings:
    return Settings(
        kptncook_api_key="source-key",
        kptncook_access_token="source-token",
        kptncook_account_id="test-account",
        kptncook_api_url="https://source.example",
        kptncook_favorites_complete=True,
        tandoor_url="https://tandoor.example",
        tandoor_token="destination-token",
        tandoor_space_id=7,
        interval_seconds=86400,
        state_path=path,
        request_timeout_seconds=10,
    )


class FakeRecipeModel:
    @staticmethod
    def model_validate(value):
        if not isinstance(value, dict) or not value.get("id", {}).get("oid"):
            raise ValueError("invalid")
        return SimpleNamespace(
            id=SimpleNamespace(oid=value["id"]["oid"]),
            uid=value.get("uid"),
            data=value,
        )


class FakeSourceClient:
    def __init__(self, summaries, recipes):
        self.summaries = summaries
        self.recipes = recipes

    def list_favorites(self):
        return self.summaries

    def resolve_recipe_summaries(self, _summaries):
        return self.recipes


class FakeSource:
    def __init__(self, favorites, unresolved=()):
        self.favorites = favorites
        self.unresolved = list(unresolved)

    def fetch_all(self):
        return FetchResult(list(self.favorites), list(self.unresolved))


class FakeExporter:
    def get_recipe_payload(self, _recipe):
        return {
            "name": "Soup",
            "description": "",
            "source_url": "https://share.kptncook.com/uid-1",
            "servings": 2,
            "steps": [
                {
                    "instruction": "Cook",
                    "ingredients": [{"food": {"name": "carrot"}, "amount": 1}],
                }
            ],
            "ingredients": [{"food": {"name": "carrot"}, "amount": 1}],
            "keywords": [],
        }

    def get_cover_image_bytes(self, _recipe):
        return None


class FakeDestination:
    build_payload = staticmethod(TandoorClient.build_payload)
    ensure_no_secrets = staticmethod(TandoorClient.ensure_no_secrets)

    def __init__(self, fail=False, aliases=None):
        self.fail = fail
        self.created = []
        self.aliases = aliases or {}

    def load_keyword_aliases(self):
        return self.aliases

    def create_recipe(self, payload):
        self.created.append(payload)
        if self.fail:
            raise TandoorError("remote outcome is uncertain")
        return 42

    def upload_cover(self, _recipe_id, _image):
        raise AssertionError("no image expected")


class SourceTests(unittest.TestCase):
    def source(self, summaries, recipes):
        source = object.__new__(KptnCookSource)
        source.client = FakeSourceClient(summaries, recipes)
        source.recipe_model = FakeRecipeModel
        source.complete_inventory = True
        return source

    def test_uid_aliases_resolve_and_deduplicate_by_canonical_oid(self):
        full = {"id": {"oid": "oid-1"}, "uid": "uid-1"}
        source = self.source(
            [{"uid": "uid-1"}, {"identifier": "oid-1"}],
            [full],
        )
        result = source.fetch_all()
        self.assertEqual(
            [(item.oid, item.recipe.uid) for item in result.favorites],
            [("oid-1", "uid-1")],
        )
        self.assertEqual(result.unresolved, [])

    def test_published_client_favorites_interface_is_supported(self):
        try:
            from kptncook.api import KptnCookClient
        except ImportError:
            self.skipTest("kptncook dependencies are not installed")

        self.assertTrue(callable(getattr(KptnCookClient, "list_favorites", None)))

    def test_unresolved_favorite_is_reported_and_others_are_kept(self):
        source = self.source(
            [{"uid": "missing"}, {"uid": "uid-1"}],
            [{"id": {"oid": "oid-1"}, "uid": "uid-1"}],
        )
        result = source.fetch_all()
        self.assertEqual([item.oid for item in result.favorites], ["oid-1"])
        self.assertEqual(result.unresolved, [1])

    def test_invalid_recipe_is_reported_as_unresolved(self):
        source = self.source(
            [{"uid": "uid-1"}, {"uid": "uid-2"}],
            [{"id": {"oid": "oid-1"}, "uid": "uid-1"}, {"uid": "uid-2"}],
        )
        result = source.fetch_all()
        self.assertEqual([item.oid for item in result.favorites], ["oid-1"])
        self.assertEqual(result.unresolved, [2])

    def test_nothing_resolved_from_nonempty_favorites_fails_closed(self):
        source = self.source([{"uid": "missing"}], [])
        with self.assertRaisesRegex(SourceError, "none of the"):
            source.fetch_all()

    def test_source_authentication_failure_is_distinguished(self):
        source = self.source([], [])

        class RequestFailure(Exception):
            response = SimpleNamespace(status_code=401)

        source.client.list_favorites = Mock(side_effect=RequestFailure())
        with self.assertRaisesRegex(SourceError, "authentication or permission"):
            source.fetch_all()

    def test_conflicting_summary_aliases_fail_closed(self):
        source = self.source(
            [{"uid": "uid-1", "identifier": "oid-2"}],
            [
                {"id": {"oid": "oid-1"}, "uid": "uid-1"},
                {"id": {"oid": "oid-2"}, "uid": "uid-2"},
            ],
        )
        with self.assertRaisesRegex(SourceError, "conflicting"):
            source.fetch_all()

    def test_uid_shared_by_different_recipes_fails_closed(self):
        source = self.source(
            [{"uid": "shared-uid"}],
            [
                {"id": {"oid": "oid-1"}, "uid": "shared-uid"},
                {"id": {"oid": "oid-2"}, "uid": "shared-uid"},
            ],
        )
        with self.assertRaisesRegex(SourceError, "conflicting"):
            source.fetch_all()

    def test_empty_favorites_is_successful_noop(self):
        self.assertEqual(self.source([], []).fetch_all(), FetchResult([], []))

    def test_non_list_inventory_is_not_treated_as_empty(self):
        source = self.source({"results": []}, [])
        with self.assertRaisesRegex(SourceError, "not a complete list"):
            source.fetch_all()

    def test_inventory_must_be_confirmed_complete_before_source_request(self):
        source = self.source([], [])
        source.complete_inventory = False
        with self.assertRaisesRegex(FatalSourceError, "completeness has not been confirmed"):
            source.fetch_all()


class TandoorPayloadTests(unittest.TestCase):
    def test_zip_ingredient_list_removed_but_nested_step_ingredients_preserved(self):
        recipe = SimpleNamespace()
        payload = TandoorClient.build_payload(FakeExporter(), recipe, 7)
        self.assertNotIn("ingredients", payload)
        self.assertEqual(payload["cookbook"], 7)
        self.assertEqual(payload["steps"][0]["ingredients"][0]["food"]["name"], "carrot")

    def test_ingredients_without_quantity_keep_required_fields(self):
        # Tandoor rejects step ingredients lacking "amount"/"unit" keys (HTTP 400),
        # e.g. "Salz" or "Pfeffer" that KptnCook lists without a quantity.
        class ToTasteExporter(FakeExporter):
            def get_recipe_payload(self, _recipe):
                value = super().get_recipe_payload(_recipe)
                value["steps"][0]["ingredients"] = [
                    {"food": {"name": "Salz"}, "amount": None, "unit": None},
                    {"food": {"name": "carrot"}, "amount": 2.0, "unit": {"name": "g"}},
                ]
                value["ingredients"] = []
                return value

        payload = TandoorClient.build_payload(ToTasteExporter(), SimpleNamespace(), 7)
        salt, carrot = payload["steps"][0]["ingredients"]
        self.assertEqual(salt["amount"], 0)
        self.assertIn("unit", salt)
        self.assertIsNone(salt["unit"])
        self.assertTrue(salt["no_amount"])
        self.assertEqual(carrot["amount"], 2.0)
        self.assertEqual(carrot["unit"], {"name": "g"})
        self.assertNotIn("no_amount", carrot)

    def test_group_labels_are_kept_as_step_ingredient_notes(self):
        class GroupExporter(FakeExporter):
            def get_recipe_payload(self, _recipe):
                value = super().get_recipe_payload(_recipe)
                value["ingredients"] = [
                    {"note": "Dressing", "is_header": True, "amount": 0},
                    {"food": {"name": "carrot"}, "amount": 1},
                ]
                return value

        payload = TandoorClient.build_payload(GroupExporter(), SimpleNamespace(), 7)
        self.assertEqual(payload["steps"][0]["ingredients"][0]["note"], "Dressing")

    def test_flat_ingredients_missing_from_steps_are_added_without_duplicates(self):
        class IncompleteStepsExporter(FakeExporter):
            def get_recipe_payload(self, _recipe):
                value = super().get_recipe_payload(_recipe)
                value["ingredients"] = [
                    {"note": "Main", "is_header": True},
                    {"food": {"name": "carrot"}, "amount": 1},
                    {"note": "Garnish", "is_header": True},
                    {
                        "food": {"name": "parsley"},
                        "amount": 0.5,
                        "unit": {"name": "tbsp"},
                    },
                ]
                return value

        payload = TandoorClient.build_payload(
            IncompleteStepsExporter(), SimpleNamespace(), 7
        )
        ingredients = payload["steps"][0]["ingredients"]
        self.assertEqual(len(ingredients), 2)
        self.assertEqual(
            ingredients[1],
            {
                "food": {"name": "parsley"},
                "amount": 0.5,
                "unit": {"name": "tbsp"},
                "note": "Garnish",
            },
        )

    def test_indistinguishable_ingredients_across_groups_fail_closed(self):
        class AmbiguousGroupsExporter(FakeExporter):
            def get_recipe_payload(self, _recipe):
                value = super().get_recipe_payload(_recipe)
                ingredient = {"food": {"name": "carrot"}, "amount": 1}
                value["ingredients"] = [
                    {"note": "Main", "is_header": True},
                    ingredient,
                    {"note": "Garnish", "is_header": True},
                    ingredient,
                ]
                return value

        with self.assertRaisesRegex(TandoorError, "indistinguishable ingredients"):
            TandoorClient.build_payload(
                AmbiguousGroupsExporter(), SimpleNamespace(), 7
            )

    def test_credential_bearing_urls_and_secrets_are_rejected(self):
        with self.assertRaises(TandoorError):
            TandoorClient.ensure_no_secrets({"source_url": "https://example.test/?token=secret"}, ("secret",))
        with self.assertRaises(TandoorError):
            TandoorClient.ensure_no_secrets({"description": "source-token"}, ("source-token",))
        with self.assertRaises(TandoorError):
            TandoorClient.ensure_no_secrets(
                {"description": "see https://user:pw@example.test/x"}, ("secret",)
            )

    def test_harmless_query_string_urls_are_allowed(self):
        TandoorClient.ensure_no_secrets(
            {
                "source_url": "https://share.kptncook.com/r?lang=de",
                "description": "Video: https://example.test/watch?v=abc.",
            },
            ("source-key", "source-token"),
        )

    def test_create_recipe_uses_api_route_and_requires_validated_id(self):
        response = SimpleNamespace(status_code=201, json=lambda: {"id": 42})
        client = object.__new__(TandoorClient)
        post = Mock(return_value=response)
        client.client = SimpleNamespace(post=post)
        self.assertEqual(client.create_recipe({"name": "Soup"}), 42)
        post.assert_called_once_with("api/recipe/", json={"name": "Soup"})

    def test_create_recipe_with_unvalidated_success_is_uncertain(self):
        response = SimpleNamespace(status_code=201, json=lambda: {"name": "Soup"})
        client = object.__new__(TandoorClient)
        client.client = SimpleNamespace(post=lambda _path, json: response)
        with self.assertRaisesRegex(TandoorError, "no validated ID"):
            client.create_recipe({"name": "Soup"})

    def test_create_recipe_rejection_reports_tandoor_reason(self):
        body = '{"steps": [{"ingredients": [{"food": {"name": ["Ensure this field has no more than 128 characters."]}}]}]}'
        response = SimpleNamespace(status_code=400, text=body)
        client = object.__new__(TandoorClient)
        client.client = SimpleNamespace(post=lambda _path, json: response)
        with self.assertRaises(TandoorError) as caught:
            client.create_recipe({"name": "Soup"})
        message = str(caught.exception)
        self.assertIn("HTTP 400", message)
        self.assertIn("no more than 128 characters", message)

    def test_create_recipe_rejection_reason_is_bounded_to_one_line(self):
        response = SimpleNamespace(status_code=400, text="line one\nline two " + "x" * 5000)
        client = object.__new__(TandoorClient)
        client.client = SimpleNamespace(post=lambda _path, json: response)
        with self.assertRaises(TandoorError) as caught:
            client.create_recipe({"name": "Soup"})
        message = str(caught.exception)
        self.assertNotIn("\n", message)
        self.assertIn("line one line two", message)
        self.assertLess(len(message), 1200)

    def test_cover_upload_uses_put_as_tandoor_requires(self):
        # Tandoor's image endpoint allows only PUT; POST returns HTTP 405.
        response = SimpleNamespace(status_code=200)
        client = object.__new__(TandoorClient)
        put = Mock(return_value=response)
        client.client = SimpleNamespace(put=put)
        client.upload_cover(42, b"jpeg-bytes")
        put.assert_called_once_with(
            "api/recipe/42/image/",
            files={"image": ("cover.jpg", b"jpeg-bytes", "image/jpeg")},
        )

    def test_tandoor_authentication_failure_is_distinguished(self):
        response = SimpleNamespace(status_code=401)
        client = object.__new__(TandoorClient)
        client.client = SimpleNamespace(post=lambda _path, json: response)
        with self.assertRaisesRegex(TandoorError, "authentication or permission"):
            client.create_recipe({"name": "Soup"})


def _page(results, next_url=None):
    return SimpleNamespace(
        status_code=200, json=lambda: {"results": results, "next": next_url}
    )


class KeywordAliasTests(unittest.TestCase):
    ALIASES = {
        "diet_vegan": {"id": 10, "name": "Vegan"},
        "food_type_vegan": {"id": 10, "name": "Vegan"},
        "soup": {"id": 11, "name": "Suppe"},
    }

    def test_mapped_tags_become_existing_keywords_and_unmapped_stay(self):
        payload = {
            "keywords": [
                {"name": "diet_vegan"},
                {"name": "SOUP"},
                {"name": "food_type_vegan"},
                {"name": "budget_under_5_de"},
                {"name": "Vegan"},
            ]
        }
        apply_keyword_aliases(payload, self.ALIASES)
        self.assertEqual(
            payload["keywords"],
            [
                {"id": 10, "name": "Vegan"},
                {"id": 11, "name": "Suppe"},
                {"name": "budget_under_5_de"},
            ],
        )

    def test_payload_without_keywords_is_left_alone(self):
        payload = {"name": "Soup"}
        apply_keyword_aliases(payload, self.ALIASES)
        self.assertEqual(payload, {"name": "Soup"})

    def _client(self, pages, tandoor_url="https://tandoor.example/sub"):
        client = object.__new__(TandoorClient)
        base = settings(Path("unused"))
        client.settings = dataclasses.replace(base, tandoor_url=tandoor_url)
        requested = []

        def get(path):
            requested.append(path)
            return pages[path]

        client.client = SimpleNamespace(get=get)
        return client, requested

    def test_aliases_follow_pagination_and_resolve_targets_case_insensitively(self):
        pages = {
            "api/automation/?type=KEYWORD_ALIAS&page_size=200": _page(
                [
                    {"param_1": "Diet_Vegan", "param_2": "vegan", "disabled": False},
                    {"param_1": "off", "param_2": "Vegan", "disabled": True},
                ],
                "https://tandoor.example/sub/api/automation/?page=2&type=KEYWORD_ALIAS",
            ),
            "api/automation/?page=2&type=KEYWORD_ALIAS": _page(
                [{"param_1": "soup", "param_2": "Suppe", "disabled": False}]
            ),
            "api/keyword/?page_size=200": _page(
                [{"id": 10, "name": "Vegan"}],
                "http://tandoor.example/sub/api/keyword/?page=2",
            ),
            "api/keyword/?page=2": _page([{"id": 11, "name": "Suppe"}]),
        }
        client, requested = self._client(pages)
        aliases = client.load_keyword_aliases()
        self.assertEqual(
            aliases,
            {
                "diet_vegan": {"id": 10, "name": "Vegan"},
                "soup": {"id": 11, "name": "Suppe"},
            },
        )
        self.assertEqual(len(requested), 4)

    def test_alias_with_missing_or_ambiguous_target_is_skipped(self):
        pages = {
            "api/automation/?type=KEYWORD_ALIAS&page_size=200": _page(
                [
                    {"param_1": "torte", "param_2": "Kuchen", "disabled": False},
                    {"param_1": "mixed", "param_2": "Mix", "disabled": False},
                ]
            ),
            "api/keyword/?page_size=200": _page(
                [{"id": 1, "name": "Mix"}, {"id": 2, "name": "mix"}]
            ),
        }
        client, _ = self._client(pages)
        with self.assertLogs("kptncook_tandoor_sync.tandoor", "WARNING") as logs:
            self.assertEqual(client.load_keyword_aliases(), {})
        self.assertEqual(len(logs.output), 2)

    def test_pagination_to_another_host_is_refused(self):
        pages = {
            "api/automation/?type=KEYWORD_ALIAS&page_size=200": _page(
                [], "https://evil.example/sub/api/automation/?page=2"
            ),
        }
        client, _ = self._client(pages)
        with self.assertRaisesRegex(TandoorError, "pagination"):
            client.load_keyword_aliases()

    def test_failed_alias_lookup_raises(self):
        pages = {
            "api/automation/?type=KEYWORD_ALIAS&page_size=200": SimpleNamespace(
                status_code=500, json=lambda: {}
            ),
        }
        client, _ = self._client(pages)
        with self.assertRaisesRegex(TandoorError, "HTTP 500"):
            client.load_keyword_aliases()


class StateTests(unittest.TestCase):
    def test_imported_history_is_permanent_and_bound_to_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = StateStore(path, "account", "https://tandoor/space:7")
            store.initialize()
            store.begin_create("oid-1")
            store.mark_imported("oid-1", 42)
            self.assertEqual(store.get_status("oid-1"), "imported")
            with self.assertRaises(StateError):
                StateStore(path, "account", "https://other/space:7").initialize()

    def test_uncertain_write_is_not_retryable_until_explicitly_cleared(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "history.sqlite3", "account", "destination")
            store.initialize()
            store.begin_create("oid-1")
            store.initialize()
            self.assertEqual(store.get_status("oid-1"), "uncertain")
            store.reconcile_clear("oid-1")
            self.assertIsNone(store.get_status("oid-1"))

    def test_uncertain_records_keep_title_and_source_url(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "history.sqlite3", "account", "destination")
            store.initialize()
            store.begin_create("oid-1", title="Soup", source_url="https://share.example/1")
            store.mark_uncertain("oid-1")
            [record] = store.list_uncertain()
            self.assertEqual(record.title, "Soup")
            self.assertEqual(record.source_url, "https://share.example/1")

    def test_version_1_history_is_migrated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.executescript(
                    """
                    CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE imports (
                        source_oid TEXT PRIMARY KEY,
                        status TEXT NOT NULL CHECK(status IN ('in_flight', 'uncertain', 'imported')),
                        tandoor_id INTEGER,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        CHECK((status = 'imported' AND tandoor_id IS NOT NULL)
                           OR (status != 'imported' AND tandoor_id IS NULL))
                    );
                    INSERT INTO metadata VALUES ('schema_version', '1'),
                        ('source_account', 'account'), ('destination', 'destination');
                    INSERT INTO imports(source_oid, status, tandoor_id) VALUES ('oid-1', 'imported', 5);
                    INSERT INTO imports(source_oid, status) VALUES ('oid-2', 'uncertain');
                    """
                )
                db.commit()
            store = StateStore(path, "account", "destination")
            store.initialize()
            self.assertEqual(store.get_status("oid-1"), "imported")
            [record] = store.list_uncertain()
            self.assertEqual((record.source_oid, record.title), ("oid-2", None))
            store.begin_create("oid-3", title="Stew")
            store.initialize()

    def test_unknown_schema_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = StateStore(path, "account", "destination")
            store.initialize()
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.execute("UPDATE metadata SET value='99' WHERE key='schema_version'")
                db.commit()
            with self.assertRaisesRegex(StateError, "schema version"):
                store.initialize()

    def test_reconciled_import_becomes_tombstone(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StateStore(Path(directory) / "history.sqlite3", "account", "destination")
            store.initialize()
            store.begin_create("oid-1")
            store.mark_uncertain("oid-1")
            store.reconcile_imported("oid-1", 9)
            self.assertEqual(store.get_status("oid-1"), "imported")


class SyncTests(unittest.TestCase):
    def test_successful_import_and_rerun_do_not_create_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            config = settings(Path(directory) / "history.sqlite3")
            favorite = SimpleNamespace(oid="oid-1", recipe=SimpleNamespace())
            source = FakeSource([favorite])
            destination = FakeDestination()
            first = sync_once(config, source, destination, FakeExporter())
            second = sync_once(config, source, destination, FakeExporter())
            self.assertEqual(first.imported, 1)
            self.assertEqual(second.already_handled, 1)
            self.assertEqual(len(destination.created), 1)

    def test_import_renames_keywords_using_tandoor_aliases(self):
        class TaggedExporter(FakeExporter):
            def get_recipe_payload(self, _recipe):
                value = super().get_recipe_payload(_recipe)
                value["keywords"] = [{"name": "soup"}, {"name": "kid_friendly"}]
                return value

        with tempfile.TemporaryDirectory() as directory:
            config = settings(Path(directory) / "history.sqlite3")
            source = FakeSource([SimpleNamespace(oid="oid-1", recipe=SimpleNamespace())])
            destination = FakeDestination(aliases={"soup": {"id": 11, "name": "Suppe"}})
            sync_once(config, source, destination, TaggedExporter())
            self.assertEqual(
                destination.created[0]["keywords"],
                [{"id": 11, "name": "Suppe"}, {"name": "kid_friendly"}],
            )

    def test_uncertain_create_is_not_retried_on_later_run(self):
        with tempfile.TemporaryDirectory() as directory:
            config = settings(Path(directory) / "history.sqlite3")
            favorite = SimpleNamespace(oid="oid-1", recipe=SimpleNamespace())
            source = FakeSource([favorite])
            destination = FakeDestination(fail=True)
            first = sync_once(config, source, destination, FakeExporter())
            second = sync_once(config, source, destination, FakeExporter())
            self.assertEqual(first.uncertain, 1)
            self.assertEqual(second.uncertain, 1)
            self.assertEqual(second.already_handled, 0)
            self.assertEqual(len(destination.created), 1)

    def test_uncertain_marker_records_title_and_source_url(self):
        with tempfile.TemporaryDirectory() as directory:
            config = settings(Path(directory) / "history.sqlite3")
            source = FakeSource([SimpleNamespace(oid="oid-1", recipe=SimpleNamespace())])
            sync_once(config, source, FakeDestination(fail=True), FakeExporter())
            store = StateStore(config.state_path, "test-account", config.destination_identity)
            [record] = store.list_uncertain()
            self.assertEqual(record.title, "Soup")
            self.assertEqual(record.source_url, "https://share.kptncook.com/uid-1")

    def test_history_failure_after_create_logs_destination_id(self):
        with tempfile.TemporaryDirectory() as directory:
            config = settings(Path(directory) / "history.sqlite3")
            source = FakeSource([SimpleNamespace(oid="oid-1", recipe=SimpleNamespace())])
            with patch.object(
                StateStore, "mark_imported", side_effect=StateError("disk full")
            ), self.assertLogs("kptncook_tandoor_sync.sync", level="INFO") as logs:
                with self.assertRaisesRegex(StateError, "42"):
                    sync_once(config, source, FakeDestination(), FakeExporter())
            self.assertTrue(any("42" in line and "oid-1" in line for line in logs.output))

    def test_unresolved_favorites_are_counted_and_others_imported(self):
        with tempfile.TemporaryDirectory() as directory:
            config = settings(Path(directory) / "history.sqlite3")
            source = FakeSource(
                [SimpleNamespace(oid="oid-1", recipe=SimpleNamespace())], unresolved=[2]
            )
            destination = FakeDestination()
            result = sync_once(config, source, destination, FakeExporter())
            self.assertEqual(result.imported, 1)
            self.assertEqual(result.unresolved, 1)
            self.assertEqual(len(destination.created), 1)

    def test_failed_image_is_not_retried_after_recipe_import(self):
        class ImageExporter(FakeExporter):
            def get_cover_image_bytes(self, _recipe):
                return b"cover"

        class ImageFailureDestination(FakeDestination):
            def __init__(self):
                super().__init__()
                self.image_attempts = 0

            def upload_cover(self, _recipe_id, _image):
                self.image_attempts += 1
                raise TandoorError("cover upload failed")

        with tempfile.TemporaryDirectory() as directory:
            config = settings(Path(directory) / "history.sqlite3")
            source = FakeSource(
                [SimpleNamespace(oid="oid-1", recipe=SimpleNamespace())]
            )
            destination = ImageFailureDestination()
            first = sync_once(config, source, destination, ImageExporter())
            second = sync_once(config, source, destination, ImageExporter())
            self.assertEqual(first.imported, 1)
            self.assertEqual(first.image_warnings, 1)
            self.assertEqual(second.already_handled, 1)
            self.assertEqual(destination.image_attempts, 1)

    def test_unfavorite_then_refavorite_keeps_import_tombstone(self):
        with tempfile.TemporaryDirectory() as directory:
            config = settings(Path(directory) / "history.sqlite3")
            favorite = SimpleNamespace(oid="oid-1", recipe=SimpleNamespace())
            source = FakeSource([favorite])
            destination = FakeDestination()
            sync_once(config, source, destination, FakeExporter())
            source.favorites = []
            self.assertEqual(sync_once(config, source, destination, FakeExporter()).favorites, 0)
            source.favorites = [favorite]
            result = sync_once(config, source, destination, FakeExporter())
            self.assertEqual(result.already_handled, 1)
            self.assertEqual(len(destination.created), 1)


class SchedulerTests(unittest.TestCase):
    def run_schedule(self, outcomes):
        config = settings(Path("/nonexistent/history.sqlite3"))
        clock = itertools.count(step=config.interval_seconds + 1)
        with patch.object(cli, "sync_once", side_effect=outcomes) as sync, patch.object(
            cli.time, "monotonic", side_effect=lambda: next(clock)
        ), patch.object(cli.time, "sleep"), patch.object(cli.signal, "signal"):
            try:
                cli._run_schedule(config)
            except Exception as exc:
                return sync.call_count, exc
        return sync.call_count, None

    def test_permanent_errors_stop_the_scheduler(self):
        for error in (
            StateError("bound to a different destination"),
            FatalSourceError("completeness has not been confirmed"),
            ConfigurationError("bad"),
        ):
            with self.subTest(error=type(error).__name__):
                calls, raised = self.run_schedule([RuntimeError("transient"), error])
                self.assertEqual(calls, 2)
                self.assertIs(raised, error)

    def test_lock_contention_is_logged_briefly_and_retried(self):
        stop = StateError("stop")
        with self.assertLogs("kptncook_tandoor_sync.cli", level="WARNING") as logs:
            calls, raised = self.run_schedule([StateLockedError("busy"), stop])
        self.assertEqual(calls, 2)
        self.assertIs(raised, stop)
        lock_records = [r for r in logs.records if "busy" in r.getMessage()]
        self.assertEqual(len(lock_records), 1)
        self.assertIsNone(lock_records[0].exc_info)

    def test_lock_contention_raises_state_locked_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            import fcntl

            lock_path = path.with_suffix(path.suffix + ".lock")
            with lock_path.open("a+") as held:
                fcntl.flock(held.fileno(), fcntl.LOCK_EX)
                with self.assertRaises(StateLockedError):
                    with locked_state(path):
                        pass


class AdminCommandTests(unittest.TestCase):
    def test_list_uncertain_prints_title_and_source_url(self):
        with tempfile.TemporaryDirectory() as directory:
            config = settings(Path(directory) / "history.sqlite3")
            store = cli._store(config)
            store.initialize()
            store.begin_create("oid-1", title="Soup\twith\ntabs", source_url="https://s.example/1")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                cli._admin(argparse.Namespace(command="list-uncertain"), config)
            [line] = output.getvalue().splitlines()
            fields = line.split("\t")
            self.assertEqual(fields[0], "oid-1")
            self.assertEqual(fields[1], "uncertain")
            self.assertIn("Soup with tabs", fields)
            self.assertIn("https://s.example/1", fields)


class DeploymentTests(unittest.TestCase):
    root = Path(__file__).resolve().parents[1]

    def test_upstream_home_is_outside_the_state_volume(self):
        compose = (self.root / "compose.yaml").read_text()
        dockerfile = (self.root / "Dockerfile").read_text()
        self.assertNotIn("KPTNCOOK_HOME: /data", compose)
        self.assertNotIn("KPTNCOOK_HOME=/data", dockerfile)
        self.assertIn("KPTNCOOK_HOME=/opt/kptncook-home", dockerfile)

    def test_legacy_favorites_interface_is_gone(self):
        for name in ("Dockerfile", "README.md", "src/kptncook_tandoor_sync/source.py"):
            self.assertNotIn("get_favorites", (self.root / name).read_text(), name)


class ConfigurationTests(unittest.TestCase):
    def test_upstream_only_settings_are_not_duplicated(self):
        from dataclasses import fields

        names = {field.name for field in fields(Settings)}
        self.assertNotIn("kptncook_lang", names)
        self.assertNotIn("kptncook_store", names)

    def test_unsecured_remote_http_url_is_rejected(self):
        with patch.dict("os.environ", {"TANDOOR_URL": "http://example.test"}):
            with self.assertRaises(ConfigurationError):
                from kptncook_tandoor_sync.config import _base_url
                _base_url("TANDOOR_URL")

    def test_kptncook_api_url_defaults_to_published_client_host(self):
        with patch.dict(
            "os.environ",
            {
                "KPTNCOOK_API_KEY": "key",
                "KPTNCOOK_ACCESS_TOKEN": "token",
                "KPTNCOOK_ACCOUNT_ID": "account",
                "TANDOOR_URL": "https://tandoor.example",
                "TANDOOR_TOKEN": "token",
                "TANDOOR_SPACE_ID": "1",
            },
            clear=True,
        ):
            self.assertEqual(
                Settings.from_env().kptncook_api_url,
                "https://mobile.kptncook.com",
            )


if __name__ == "__main__":
    unittest.main()
