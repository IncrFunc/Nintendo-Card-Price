from urllib.parse import parse_qs, urlsplit

import pytest

from nsg_price.collector import collect, fetch_hailuo_prices
from nsg_price.parsers import ParserError, parse_hailuo


def test_catalog_pages_stop_after_matching_all_required_ids(monkeypatch):
    pages = []

    def request(endpoint, settings):
        url = urlsplit(endpoint["url"])
        query = parse_qs(url.query)
        assert url.path == "/api/home/products"
        assert query["ids[]"] == ["0"]
        assert query["limit"] == ["2"]
        assert endpoint["headers"] == {"appid": "test"}
        page = int(query["page"][0])
        pages.append(page)
        items = [{"id": 1, "price": 500}, {"id": 2, "price": 192}] if page == 1 else [{"id": 3, "price": 180}, {"id": 4, "price": 99}]
        return {"status": 200, "data": {"list": items}}

    monkeypatch.setattr("nsg_price.collector.request_json", request)
    rows = fetch_hailuo_prices({"url": "https://example.test/api/product/detail/2", "headers": {"appid": "test"}}, {}, {"2", "3"}, page_size=2)
    assert pages == [1, 2]
    assert set(rows) == {"2", "3"}
    assert rows["2"]["price"] == 192


@pytest.mark.parametrize("response", [{"status": 110002, "msg": "login"}, {"status": 200, "data": {}}, {"status": 200, "data": {"list": "invalid"}}])
def test_catalog_rejects_invalid_responses(monkeypatch, response):
    monkeypatch.setattr("nsg_price.collector.request_json", lambda *args: response)
    with pytest.raises(RuntimeError, match="invalid product list"):
        fetch_hailuo_prices({"url": "https://example.test/detail/1"}, {}, {"1"})


def test_catalog_handles_end_of_list_and_repeated_pages(monkeypatch):
    monkeypatch.setattr("nsg_price.collector.request_json", lambda *args: {"status": 200, "data": {"list": [{"id": 2}]}})
    assert fetch_hailuo_prices({"url": "https://example.test/detail/1"}, {}, {"1"}) == {}
    with pytest.raises(RuntimeError, match="repeated page"):
        fetch_hailuo_prices({"url": "https://example.test/detail/1"}, {}, {"1"}, page_size=1)
    with pytest.raises(RuntimeError, match="exceeded"):
        fetch_hailuo_prices({"url": "https://example.test/detail/1"}, {}, {"1"}, page_size=1, max_pages=1)


def detail(product_id=2, out_recycle=1):
    return {"status": 200, "data": {"storeInfo": {"id": product_id, "store_name": "NS Zelda", "out_diff": 20, "out_recycle": out_recycle}}}


def test_parser_combines_catalog_price_with_matching_detail():
    parsed = parse_hailuo({"detail": detail(), "catalog_item": {"id": 2, "price": 192}})
    assert parsed.item_id == "2"
    assert parsed.sell_price == 192
    assert parsed.recycle_price == 172
    assert "catalog_item.price" in parsed.parser_note


@pytest.mark.parametrize("item", [None, {"id": 3, "price": 192}, {"id": 2}])
def test_parser_reports_missing_or_mismatched_catalog_prices(item):
    payload = detail()
    payload["data"]["storeInfo"]["price"] = 999
    with pytest.raises(ParserError):
        parse_hailuo({"detail": payload, "catalog_item": item})


def test_parser_retains_outside_card_availability():
    parsed = parse_hailuo({"detail": detail(out_recycle=0), "catalog_item": None})
    assert parsed.status == "unavailable"
    assert parsed.recycle_price is None


def config(tmp_path):
    return {
        "settings": {"storage": {"prices_path": str(tmp_path / "prices.db")}},
        "games": [{"slug": f"game-{i}", "name": f"Game {i}", "merchant_ids": {"hailuo": {"game_id": str(i)}}} for i in (2, 3, 4)],
        "merchants": {"hailuo": {"parser": "hailuo", "endpoint": {"method": "GET", "url": "https://example.test/api/product/detail/{{game_id}}"}}},
    }


def test_collect_shares_one_fresh_catalog_and_keeps_unavailable_games(monkeypatch, tmp_path):
    calls = []

    def request(endpoint, settings):
        calls.append(endpoint["url"])
        if "/home/products" in endpoint["url"]:
            return {"status": 200, "data": {"list": [{"id": 2, "price": 192}, {"id": 3, "price": 180}]}}
        product_id = int(endpoint["url"].rsplit("/", 1)[1])
        return detail(product_id, out_recycle=0 if product_id == 4 else 1)

    monkeypatch.setattr("nsg_price.collector.request_json", request)
    records = collect(config(tmp_path))
    assert sum("/home/products" in call for call in calls) == 1
    assert [r["status"] for r in records] == ["ok", "ok", "unavailable"]
    assert [r["recycle_price"] for r in records] == [172, 160, None]
    calls.clear()
    collect(config(tmp_path))
    assert sum("/home/products" in call for call in calls) == 1


def test_collect_isolates_catalog_failure_and_avoids_repeating_it(monkeypatch, tmp_path):
    catalogs = []

    def request(endpoint, settings):
        if "/home/products" in endpoint["url"]:
            catalogs.append(endpoint)
            raise RuntimeError("connection timeout")
        product_id = int(endpoint["url"].rsplit("/", 1)[1])
        return detail(product_id, out_recycle=0 if product_id == 4 else 1)

    monkeypatch.setattr("nsg_price.collector.request_json", request)
    records = collect(config(tmp_path))
    assert len(catalogs) == 1
    assert [r["status"] for r in records] == ["error", "error", "unavailable"]


def test_dry_run_uses_no_remote_requests(monkeypatch, tmp_path):
    def fail(*args):
        pytest.fail("dry run called a remote API")

    monkeypatch.setattr("nsg_price.collector.request_json", fail)
    assert all(r["status"] == "ready" for r in collect(config(tmp_path), dry_run=True))
