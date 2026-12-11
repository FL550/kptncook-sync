from __future__ import annotations

import logging
import math
import re
from collections import defaultdict, deque
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit

from .config import Settings

logger = logging.getLogger(__name__)
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]+$")


class TandoorError(RuntimeError):
    pass


class TandoorClient:
    def __init__(self, settings: Settings):
        import httpx

        self.settings = settings
        self.httpx = httpx
        self.client = httpx.Client(
            base_url=settings.tandoor_url + "/",
            headers={
                "Authorization": f"Bearer {settings.tandoor_token}",
                "Accept": "application/json",
            },
            timeout=httpx.Timeout(settings.request_timeout_seconds),
            follow_redirects=False,
        )

    @staticmethod
    def build_payload(exporter: Any, recipe: object, space_id: int) -> dict[str, Any]:
        try:
            payload = dict(exporter.get_recipe_payload(recipe))
        except Exception as exc:
            raise TandoorError(f"Recipe conversion failed ({type(exc).__name__})") from None
        # The ZIP importer accepts a top-level ingredient list; the API does not.
        # API ingredients live on steps, so retaining both forms would duplicate them.
        grouped_ingredients = payload.pop("ingredients", [])
        if not isinstance(grouped_ingredients, list):
            raise TandoorError("Converted recipe contains an invalid ingredient list")
        _reconcile_ingredients(payload.get("steps"), grouped_ingredients)
        payload["cookbook"] = space_id
        payload = _drop_none(payload)
        if not isinstance(payload.get("name"), str) or not payload["name"].strip():
            raise TandoorError("Converted recipe has no title")
        steps = payload.get("steps")
        if not isinstance(steps, list) or not steps:
            raise TandoorError("Converted recipe has no instructions")
        for step in steps:
            if not isinstance(step, dict) or not isinstance(step.get("instruction"), str):
                raise TandoorError("Converted recipe contains an invalid instruction")
            ingredients = step.get("ingredients", [])
            if not isinstance(ingredients, list):
                raise TandoorError("Converted recipe contains invalid step ingredients")
            for ingredient in ingredients:
                if (
                    not isinstance(ingredient, dict)
                    or not isinstance(ingredient.get("food"), dict)
                    or not isinstance(ingredient["food"].get("name"), str)
                    or not ingredient["food"]["name"].strip()
                ):
                    raise TandoorError("Converted recipe contains an invalid ingredient")
                # Tandoor requires both keys even when empty; _drop_none removed
                # them for ingredients without a quantity, such as salt "to taste".
                if "amount" not in ingredient:
                    ingredient["amount"] = 0
                    ingredient["no_amount"] = True
                ingredient.setdefault("unit", None)
        return payload

    @staticmethod
    def ensure_no_secrets(payload: dict[str, Any], secrets: tuple[str, ...]) -> None:
        for value in _strings(payload):
            if any(secret and secret in value for secret in secrets):
                raise TandoorError("Converted recipe contains a configured credential")
            for match in re.findall(r"https?://[^\s\"'<>]+", value, re.IGNORECASE):
                parsed = urlsplit(match.rstrip(".,);]"))
                # Query strings are allowed: a configured key or token inside one
                # is already caught by the secret check above.
                if parsed.username or parsed.password:
                    raise TandoorError("Converted recipe contains a credential-bearing URL")

    def create_recipe(self, payload: dict[str, Any]) -> int:
        try:
            response = self.client.post("api/recipe/", json=payload)
        except Exception:
            raise TandoorError("Recipe create request failed; remote outcome is uncertain") from None
        if response.status_code < 200 or response.status_code >= 300:
            if response.status_code in {401, 403}:
                raise TandoorError(
                    f"Tandoor authentication or permission failed (HTTP {response.status_code}); "
                    "remote outcome is uncertain"
                )
            raise TandoorError(
                f"Recipe create returned HTTP {response.status_code}; remote outcome is uncertain"
                f"{_reason(response)}"
            )
        try:
            result = response.json()
            recipe_id = result.get("id") if isinstance(result, dict) else None
            if isinstance(recipe_id, int) and not isinstance(recipe_id, bool):
                if recipe_id > 0:
                    return recipe_id
            elif isinstance(recipe_id, str) and re.fullmatch(r"[1-9][0-9]*", recipe_id):
                return int(recipe_id)
        except (ValueError, TypeError):
            pass
        raise TandoorError("Recipe create returned no validated ID; remote outcome is uncertain") from None

    def upload_cover(self, recipe_id: int, image: bytes) -> None:
        if not _SAFE_SEGMENT.fullmatch(str(recipe_id)):
            raise ValueError("Invalid destination recipe ID")
        try:
            # Tandoor's image action accepts only PUT (POST answers HTTP 405).
            response = self.client.put(
                f"api/recipe/{recipe_id}/image/",
                files={"image": ("cover.jpg", image, "image/jpeg")},
            )
        except Exception:
            raise TandoorError("Cover upload failed") from None
        if response.status_code < 200 or response.status_code >= 300:
            if response.status_code in {401, 403}:
                raise TandoorError(
                    f"Tandoor image authentication or permission failed "
                    f"(HTTP {response.status_code})"
                )
            raise TandoorError(f"Cover upload returned HTTP {response.status_code}")

    def load_keyword_aliases(self) -> dict[str, dict[str, Any]]:
        """Map KptnCook tags to existing keywords via Tandoor's KEYWORD_ALIAS automations.

        Tandoor applies these automations only in its own importer, not to recipes
        created through the API, so the sync applies them itself. Keys are casefolded
        alias names; values reference the target keyword by ID and exact name.
        """
        automations = self._get_all("api/automation/?type=KEYWORD_ALIAS&page_size=200")
        keywords = self._get_all("api/keyword/?page_size=200")
        by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for keyword in keywords:
            name = keyword.get("name")
            if isinstance(name, str) and isinstance(keyword.get("id"), int):
                by_name[name.strip().casefold()].append(keyword)
        aliases: dict[str, dict[str, Any]] = {}
        for automation in automations:
            if automation.get("disabled"):
                continue
            source, target = automation.get("param_1"), automation.get("param_2")
            if not isinstance(source, str) or not isinstance(target, str):
                continue
            if not source.strip() or not target.strip():
                continue
            matches = by_name.get(target.strip().casefold(), [])
            if len(matches) != 1:
                logger.warning(
                    "Keyword alias %r ignored: target keyword %r %s",
                    source,
                    target,
                    "does not exist" if not matches else "is ambiguous",
                )
                continue
            aliases[source.strip().casefold()] = {
                "id": matches[0]["id"],
                "name": matches[0]["name"],
            }
        return aliases

    def _get_all(self, path: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_path: str | None = path
        while next_path is not None:
            try:
                response = self.client.get(next_path)
            except Exception:
                raise TandoorError(f"Tandoor request {path} failed") from None
            if response.status_code != 200:
                raise TandoorError(f"Tandoor request {path} returned HTTP {response.status_code}")
            try:
                page = response.json()
                page_results = page["results"]
                next_url = page.get("next")
            except (ValueError, TypeError, KeyError):
                raise TandoorError(f"Tandoor request {path} returned no result page") from None
            results.extend(item for item in page_results if isinstance(item, dict))
            next_path = self._relative_next(next_url) if next_url else None
        return results

    def _relative_next(self, next_url: str) -> str:
        # Tandoor's "next" link is absolute and may carry http:// behind a proxy.
        # Only its path and query are used, and only on the configured host, so
        # the token is never sent elsewhere.
        base = urlsplit(self.settings.tandoor_url)
        parsed = urlsplit(next_url)
        prefix = base.path.rstrip("/") + "/"
        if parsed.netloc not in ("", base.netloc) or not parsed.path.startswith(prefix):
            raise TandoorError("Tandoor pagination link points outside the configured URL")
        relative = parsed.path[len(prefix):]
        return f"{relative}?{parsed.query}" if parsed.query else relative

    def close(self) -> None:
        self.client.close()


def apply_keyword_aliases(payload: dict[str, Any], aliases: dict[str, dict[str, Any]]) -> None:
    """Rewrite mapped keywords to existing Tandoor keywords; keep unmapped ones as-is."""
    keywords = payload.get("keywords")
    if not isinstance(keywords, list):
        return
    result: list[Any] = []
    seen: set[str] = set()
    for keyword in keywords:
        name = keyword.get("name") if isinstance(keyword, dict) else None
        if not isinstance(name, str):
            result.append(keyword)
            continue
        target = aliases.get(name.strip().casefold())
        if target is not None:
            keyword = dict(target)
            name = target["name"]
        key = name.strip().casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(keyword)
    payload["keywords"] = result


_MAX_REASON_CHARS = 1000


def _reason(response: Any) -> str:
    """Tandoor's error body as one bounded log line, e.g. DRF validation errors."""
    try:
        text = " ".join(str(response.text).split())
    except Exception:
        return ""
    if not text:
        return ""
    if len(text) > _MAX_REASON_CHARS:
        text = text[:_MAX_REASON_CHARS] + "…"
    return f"; Tandoor said: {text}"


def _drop_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _drop_none(child) for key, child in value.items() if child is not None}
    if isinstance(value, list):
        return [_drop_none(child) for child in value if child is not None]
    return value


def _strings(value: Any):
    if isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)
    elif isinstance(value, str):
        yield value


def _ingredient_fingerprint(ingredient: object) -> tuple[str, int | float | None, str | None]:
    if not isinstance(ingredient, dict):
        raise TandoorError("Converted recipe contains an invalid ingredient entry")
    food = ingredient.get("food")
    name = food.get("name") if isinstance(food, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise TandoorError("Converted recipe contains an ingredient without a food name")

    amount = ingredient.get("amount")
    if amount is not None and (
        isinstance(amount, bool)
        or not isinstance(amount, (int, float))
        or not math.isfinite(amount)
    ):
        raise TandoorError("Converted recipe contains an invalid ingredient amount")

    unit = ingredient.get("unit")
    if isinstance(unit, dict):
        unit = unit.get("name")
    if unit is not None and not isinstance(unit, str):
        raise TandoorError("Converted recipe contains an invalid ingredient unit")
    return name.strip().casefold(), amount, unit.strip().casefold() if unit else None


def _reconcile_ingredients(steps: Any, entries: list[object]) -> None:
    if not isinstance(steps, list) or not steps:
        return

    by_fingerprint: dict[tuple[str, int | float | None, str | None], deque[dict[str, Any]]] = (
        defaultdict(deque)
    )
    for step in steps:
        if not isinstance(step, dict):
            continue
        step_ingredients = step.get("ingredients", [])
        if not isinstance(step_ingredients, list):
            continue
        for ingredient in step_ingredients:
            by_fingerprint[_ingredient_fingerprint(ingredient)].append(ingredient)

    active_group: str | None = None
    unassigned: list[dict[str, Any]] = []
    seen_groups: dict[
        tuple[str, int | float | None, str | None], str | None
    ] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise TandoorError("Converted recipe contains an invalid ingredient entry")
        if entry.get("is_header"):
            label = entry.get("note")
            active_group = label.strip() if isinstance(label, str) and label.strip() else None
            continue

        fingerprint = _ingredient_fingerprint(entry)
        if fingerprint in seen_groups and seen_groups[fingerprint] != active_group:
            raise TandoorError(
                "Converted recipe has indistinguishable ingredients in different groups"
            )
        seen_groups[fingerprint] = active_group
        matched = by_fingerprint[fingerprint]
        if matched:
            target = matched.popleft()
            if active_group:
                note = target.get("note")
                if note not in (None, "", active_group):
                    raise TandoorError(
                        "Converted recipe has conflicting ingredient and group notes"
                    )
                target["note"] = active_group
            continue

        ingredient = {
            key: deepcopy(entry[key])
            for key in ("food", "amount", "unit")
            if key in entry
        }
        if active_group:
            note = ingredient.get("note")
            if note not in (None, "", active_group):
                raise TandoorError(
                    "Converted recipe has conflicting ingredient and group notes"
                )
            ingredient["note"] = active_group
        unassigned.append(ingredient)

    if unassigned:
        last_step = steps[-1]
        if not isinstance(last_step, dict):
            raise TandoorError("Converted recipe contains an invalid final step")
        step_ingredients = last_step.setdefault("ingredients", [])
        if not isinstance(step_ingredients, list):
            raise TandoorError("Converted recipe contains invalid final step ingredients")
        step_ingredients.extend(unassigned)

