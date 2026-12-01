from __future__ import annotations

import logging
import os
import threading
import time
import warnings
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import requests
import urllib3

from .config import enabled_games
from .constants import DEFAULT_XIZI_UUID
from .mogushijian import fetch_catalog as fetch_mogushijian_catalog
from .parsers import PARSERS
from .search_ids import candidates_for_game
from .storage import append_prices, configured_price_path
from .utils import compact_json, render_template

LOGGER = logging.getLogger(__name__)
_HTTP_STATE = threading.local()


class MerchantUnavailableError(RuntimeError):
    pass


def http_session() -> requests.Session:
    session = getattr(_HTTP_STATE, "session", None)
    if session is None:
        session = requests.Session()
        _HTTP_STATE.session = session
    return session


def missing_required_env(merchant: dict[str, Any]) -> list[str]:
    return [env_name for env_name in merchant.get("requires_env", []) if not os.getenv(env_name)]


def has_empty_token(merchant: dict[str, Any]) -> bool:
    endpoint = merchant.get("endpoint", {})
    headers = endpoint.get("headers", {})
    for value in headers.values():
        if isinstance(value, str) and value.strip().lower() == "bearer":
            return True
    return False


def make_error_record(
    *,
    merchant_key: str,
    merchant_name: str,
    game: dict[str, Any],
    error: str,
    fetched_at: str,
    status: str = "error",
) -> dict[str, Any]:
    return {
        "merchant": merchant_key,
        "merchant_name": merchant_name,
        "game_slug": game.get("slug"),
        "game_name": game.get("name"),
        "item_id": None,
        "sku_id": None,
        "sell_price": None,
        "recycle_price": None,
        "currency": "CNY",
        "status": status,
        "fetched_at": fetched_at,
        "error": error,
    }


def persistable_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [record for record in records if record.get("status") not in {"ready", "skipped"}]


def request_json(endpoint: dict[str, Any], request_settings: dict[str, Any]) -> dict[str, Any]:
    method = endpoint.get("method", "GET").upper()
    timeout = int(request_settings.get("timeout_seconds", 10))
    retries = int(request_settings.get("retries", 2))
    backoff = float(request_settings.get("retry_backoff_seconds", 1))
    verify_ssl = bool(request_settings.get("verify_ssl", True))

    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        warnings.filterwarnings("ignore", category=urllib3.exceptions.InsecureRequestWarning)

    last_error: Exception | None = None
    headers = normalize_headers(endpoint.get("headers") or {})

    for attempt in range(retries + 1):
        try:
            response = http_session().request(
                method=method,
                url=endpoint["url"],
                headers=headers or None,
                json=endpoint.get("json"),
                data=endpoint.get("data"),
                timeout=timeout,
                verify=verify_ssl,
            )
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001 - keep one merchant failure isolated.
            last_error = exc
            if attempt < retries:
                time.sleep(backoff * (attempt + 1))
            else:
                break
    raise RuntimeError(str(last_error))


def normalize_headers(headers: dict[str, Any]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for key, value in headers.items():
        if value is None or value == "":
            continue
        normalized[str(key)] = str(value)
    return normalized


def fetch_hailuo_prices(
    endpoint: dict[str, Any], request_settings: dict[str, Any], wanted_ids: set[str],
    *, page_size: int = 100, max_pages: int = 200,
) -> dict[str, dict[str, Any]]:
    origin = urlsplit(endpoint["url"])
    found: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        query = urlencode({"ids[]": 0, "page": page, "limit": page_size})
        url = urlunsplit((origin.scheme, origin.netloc, "/api/home/products", query, ""))
        payload = request_json({"method": "GET", "url": url, "headers": endpoint.get("headers", {})}, request_settings)
        data = payload.get("data")
        items = data.get("list") if isinstance(data, dict) else None
        if payload.get("status") != 200 or not isinstance(items, list):
            raise RuntimeError("hailuo catalog returned an invalid product list")
        if not items:
            return found
        ids = {str(item["id"]) for item in items if isinstance(item, dict) and item.get("id") is not None}
        if not ids - seen:
            raise RuntimeError(f"hailuo catalog repeated page: {page}")
        seen.update(ids)
        found.update({str(item["id"]): item for item in items if isinstance(item, dict) and str(item.get("id")) in wanted_ids})
        if wanted_ids <= found.keys() or len(items) < page_size:
            return found
    raise RuntimeError(f"hailuo catalog exceeded {max_pages} pages")


def hangzhouxizi_detail_bianma(detail: dict[str, Any], preferred_sku_id: str | None = None) -> str | None:
    data = detail.get("data") if isinstance(detail.get("data"), dict) else {}
    guige_groups = data.get("guige") if isinstance(data, dict) else None
    if not isinstance(guige_groups, list):
        return None
    candidates: list[dict[str, Any]] = []
    for group in guige_groups:
        values = group.get("gg_value") if isinstance(group, dict) else None
        if not isinstance(values, list):
            continue
        candidates.extend(value for value in values if isinstance(value, dict) and value.get("bianma"))
    if not candidates:
        return None
    if preferred_sku_id:
        preferred_sku = str(preferred_sku_id)
        matched = next(
            (
                candidate
                for candidate in candidates
                if str(candidate.get("id") or "") == preferred_sku
                or str(candidate.get("sku_id") or "") == preferred_sku
                or str(candidate.get("bianma") or "") == preferred_sku
            ),
            None,
        )
        if matched is not None:
            return str(matched.get("bianma"))
    preferred = next(
        (
            candidate
            for candidate in candidates
            if "二手" in str(candidate.get("title") or "") and "盒" in str(candidate.get("title") or "")
        ),
        candidates[0],
    )
    return str(preferred.get("bianma"))


def request_merchant_payload(merchant: dict[str, Any], endpoint: dict[str, Any], request_settings: dict[str, Any]) -> dict[str, Any]:
    parser_name = merchant.get("parser")
    if parser_name == "huoqiangshou" and merchant.get("apprize_endpoint"):
        apprize_endpoint = render_template(merchant["apprize_endpoint"], endpoint.get("_context", {}))
        return {
            "detail": request_json(endpoint, request_settings),
            "apprize": request_json(apprize_endpoint, request_settings),
        }
    if parser_name == "hangzhouxizi" and merchant.get("guige_endpoint"):
        context = endpoint.get("_context", {})
        detail = request_json(endpoint, request_settings)
        guige = hangzhouxizi_detail_bianma(
            detail,
            preferred_sku_id=str(context.get("sku_id") or "") or None,
        )
        if not guige:
            return detail
        guige_endpoint = render_template(merchant["guige_endpoint"], {**context, "guige": guige})
        return {
            "detail": detail,
            "guige": request_json(guige_endpoint, request_settings),
        }
    return request_json(endpoint, request_settings)


def match_mogushijian_catalog(game: dict[str, Any], catalog: list[dict[str, Any]]) -> dict[str, Any]:
    configured_id = str(
        game.get("merchant_ids", {}).get("mogushijian", {}).get("game_id") or ""
    )
    if configured_id:
        configured_match = next(
            (item for item in catalog if str(item.get("cardsId")) == configured_id),
            None,
        )
        if configured_match is not None:
            return configured_match

    rows = [
        {"game_id": str(item.get("cardsId")), "game_name": str(item.get("name") or "")}
        for item in catalog
        if item.get("cardsId") is not None and item.get("name")
    ]
    candidates = candidates_for_game(game, "mogushijian", rows, top=1)
    if not candidates or not candidates[0].get("rule_passed"):
        raise MerchantUnavailableError("mogushijian catalog does not list this game")
    matched_id = str(candidates[0]["game_id"])
    return next(item for item in catalog if str(item.get("cardsId")) == matched_id)


def collect(config: dict[str, Any], game_slug: str | None = None, dry_run: bool = False) -> list[dict[str, Any]]:
    request_settings = config.get("settings", {}).get("request", {})
    default_xizi_uuid = str(config.get("settings", {}).get("default_xizi_uuid") or DEFAULT_XIZI_UUID)
    merchants = config.get("merchants", {})
    records: list[dict[str, Any]] = []
    mogushijian_catalog: list[dict[str, Any]] | None = None
    hailuo_prices: dict[str, dict[str, Any]] | None = None
    hailuo_catalog_error: Exception | None = None
    games = enabled_games(config, game_slug)
    hailuo_ids = {
        str(ids.get("game_id") or ids.get("productId") or ids.get("id"))
        for game in games
        for ids in [game.get("merchant_ids", {}).get("hailuo", {})]
        if ids.get("game_id") or ids.get("productId") or ids.get("id")
    }
    fetched_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    for game in games:
        merchant_ids = game.get("merchant_ids", {})
        for merchant_key, merchant in merchants.items():
            merchant_name = merchant.get("name", merchant_key)
            if not merchant.get("enabled", True):
                continue

            ids = merchant_ids.get(merchant_key, {})
            game_id = ids.get("game_id") or ids.get("productId") or ids.get("id")
            uses_public_catalog = merchant.get("catalog_mode") == "public_cards"
            if not game_id and not uses_public_catalog:
                message = "missing game_id"
                LOGGER.warning("%s/%s skipped: %s", merchant_key, game.get("slug"), message)
                records.append(
                    make_error_record(
                        merchant_key=merchant_key,
                        merchant_name=merchant_name,
                        game=game,
                        error=message,
                        fetched_at=fetched_at,
                        status="skipped",
                    )
                )
                continue

            missing_env = missing_required_env(merchant)
            if missing_env or has_empty_token(merchant):
                message = f"required token is missing: {', '.join(missing_env)}" if missing_env else "required token is missing"
                LOGGER.warning("%s/%s skipped: %s", merchant_key, game.get("slug"), message)
                records.append(
                    make_error_record(
                        merchant_key=merchant_key,
                        merchant_name=merchant_name,
                        game=game,
                        error=message,
                        fetched_at=fetched_at,
                        status="skipped",
                    )
                )
                continue

            context = {**ids, "game_id": game_id}
            if merchant_key == "hangzhouxizi" and not context.get("uuid"):
                context["uuid"] = default_xizi_uuid
            endpoint = render_template(merchant.get("endpoint", {}), context)
            endpoint["_context"] = context
            parser_name = merchant.get("parser", merchant_key)
            parser = PARSERS.get(parser_name)
            if parser is None:
                records.append(
                    make_error_record(
                        merchant_key=merchant_key,
                        merchant_name=merchant_name,
                        game=game,
                        error=f"unknown parser: {parser_name}",
                        fetched_at=fetched_at,
                    )
                )
                continue

            if dry_run:
                records.append(
                    make_error_record(
                        merchant_key=merchant_key,
                        merchant_name=merchant_name,
                        game=game,
                        error="dry-run ready; remote API not called",
                        fetched_at=fetched_at,
                        status="ready",
                    )
                )
                continue

            try:
                if uses_public_catalog:
                    if mogushijian_catalog is None:
                        mogushijian_catalog = fetch_mogushijian_catalog(
                            http_session(),
                            timeout=int(request_settings.get("timeout_seconds", 10)),
                            retries=int(request_settings.get("retries", 2)),
                            backoff=float(request_settings.get("retry_backoff_seconds", 1)),
                            verify=bool(request_settings.get("verify_ssl", True)),
                        )
                    raw = match_mogushijian_catalog(game, mogushijian_catalog)
                    game_id = raw.get("cardsId")
                else:
                    raw = request_merchant_payload(merchant, endpoint, request_settings)
                    if parser_name == "hailuo":
                        store = (raw.get("data") or {}).get("storeInfo") or {}
                        if store.get("id") is not None and str(store.get("out_recycle")) != "0":
                            if hailuo_prices is None and hailuo_catalog_error is None:
                                try:
                                    hailuo_prices = fetch_hailuo_prices(endpoint, request_settings, hailuo_ids)
                                except Exception as exc:
                                    hailuo_catalog_error = exc
                            if hailuo_catalog_error is not None:
                                raise RuntimeError(f"hailuo catalog failed: {hailuo_catalog_error}") from hailuo_catalog_error
                            if str(store["id"]) != str(game_id):
                                raise RuntimeError("hailuo detail returned a different product id")
                            raw = {"detail": raw, "catalog_item": (hailuo_prices or {}).get(str(game_id))}
                parsed = parser(raw)
                record = {
                    "merchant": merchant_key,
                    "merchant_name": merchant_name,
                    "game_slug": game.get("slug"),
                    "game_name": parsed.game_name or game.get("name"),
                    "item_id": parsed.item_id or str(game_id),
                    "sku_id": parsed.sku_id,
                    "sell_price": parsed.sell_price,
                    "recycle_price": parsed.recycle_price,
                    "currency": parsed.currency,
                    "status": parsed.status,
                    "fetched_at": fetched_at,
                    "parser_note": parsed.parser_note,
                }
                if request_settings.get("save_raw_response", False):
                    record["raw_response"] = compact_json(raw)
                records.append(record)
            except MerchantUnavailableError as exc:
                LOGGER.info("%s/%s unavailable: %s", merchant_key, game.get("slug"), exc)
                records.append(
                    make_error_record(
                        merchant_key=merchant_key,
                        merchant_name=merchant_name,
                        game=game,
                        error=str(exc),
                        fetched_at=fetched_at,
                        status="unavailable",
                    )
                )
            except Exception as exc:  # noqa: BLE001 - keep one merchant failure isolated.
                LOGGER.exception("%s/%s failed", merchant_key, game.get("slug"))
                records.append(
                    make_error_record(
                        merchant_key=merchant_key,
                        merchant_name=merchant_name,
                        game=game,
                        error=str(exc),
                        fetched_at=fetched_at,
                    )
                )

    if not dry_run:
        append_prices(configured_price_path(config), persistable_records(records))
    return records
