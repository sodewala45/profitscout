"""Owner, 2026-12-10: "unblur some things ... show title and images of products first 5".
Free (blur on): the first 5 of the Free top list (score order) show name and photo; all locked rows send
units / video views / creators as ranges. Revenue, exact price, TikTok link, shop and suppliers stay locked."""
from __future__ import annotations

import json

import pytest

from test_creators_v2 import DB, H, client, cv2, main, on, seed


@pytest.fixture(autouse=True)
def _teaser(monkeypatch):
    monkeypatch.setattr(cv2, "FREE_NAME_VISIBLE", 5)
    yield


def _seed_full():
    rows = seed()
    for i, r in enumerate(rows):
        r.update(thumbnail_url=f"https://img.example/{i}.jpg", product_url=f"https://shop.tiktok.com/view/{i}",
                 shop_name=f"Shop{i}", video_views=123_456, creator_count=37)
    return rows


def test_first_five_show_name_and_photo_only(monkeypatch):
    on(monkeypatch)
    rows = _seed_full()
    DB.add_user("f", "free@example.com")
    ps = client.get("/products", headers=H("f")).json()["products"]
    by_name = {p["id"]: p for p in ps}
    for i in range(5):
        p = by_name[rows[i]["id"]]
        assert p["product_name"] == f"P{i}" and p["thumbnail_url"] == f"https://img.example/{i}.jpg"
        assert p["teaser"] is True and p["name_locked"] is False and p["gmv_locked"] is True
        assert p["tiktok_price"] is None and p["price_band"] == "$25-50"
        assert p.get("product_url") is None and p.get("shop_name") is None and p.get("tiktok_product_id") is None
        assert p["gmv_7d"] is None and p["revenue_window"] is None and p["units_sold_7d"] is None
    for i in range(5, 10):
        p = by_name[rows[i]["id"]]
        assert p["product_name"] == "Locked product" and p["name_locked"] is True and p.get("thumbnail_url") is None
    raw = json.dumps([by_name[rows[i]["id"]] for i in range(5, 10)])
    assert "img.example" not in raw and "P7" not in raw


def test_resorting_does_not_reveal_more_names(monkeypatch):
    on(monkeypatch)
    rows = _seed_full()
    DB.add_user("f", "free@example.com")
    ps = client.get("/products?sort=growth&dir=asc", headers=H("f")).json()["products"]
    named = {p["id"] for p in ps if p.get("teaser")}
    assert named == {r["id"] for r in rows[:5]}


def test_counts_are_ranges_not_numbers(monkeypatch):
    on(monkeypatch)
    _seed_full()
    DB.add_user("f", "free@example.com")
    ps = client.get("/products", headers=H("f")).json()["products"]
    for p in ps:
        assert p["units_bucket"] == "100+" and p["video_views_bucket"] == "100K+" and p["creators_bucket"] == "10+"
        assert p["video_views"] is None and p["creator_count"] is None
    assert "123456" not in json.dumps(ps)


def test_detail_teaser_and_supplier_gate(monkeypatch):
    on(monkeypatch)
    rows = _seed_full()
    DB.add_user("f", "free@example.com")
    d = client.get(f"/products/{rows[0]['id']}", headers=H("f")).json()["product"]
    assert d["product_name"] == "P0" and d["teaser"] is True and d.get("product_url") is None and d["gmv_7d"] is None
    d7 = client.get(f"/products/{rows[7]['id']}", headers=H("f")).json()["product"]
    assert d7["product_name"] == "Locked product"
    # suppliers still need the unlock, even for a named teaser row
    assert client.get(f"/products/{rows[0]['id']}/suppliers/alibaba", headers=H("f")).status_code in (402, 403)


def test_count_bucket():
    assert cv2.count_bucket(0) is None and cv2.count_bucket(None) is None
    assert cv2.count_bucket(5) == "Under 10" and cv2.count_bucket(2_500_000) == "1M+"
