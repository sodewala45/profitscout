"""/products and /search: whitelisted sort, dir, launched_within (2026-12-03), and the Free rules:
Free keeps the same fixed top 10, sort/filter only reorder or narrow it, sort=gmv_7d is ignored, and the
unblurred rows are always the default top 3."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

import test_security as ts          # sets env + patches supabase before importing main
from test_security import DB, H, client, main
import test_creators_v2 as tc


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    DB.reset()
    main._free_cache.clear()
    main.limiter.reset()
    main._manual_limits.storage.reset()
    for f in tc.FLAGS:
        monkeypatch.delenv(f, raising=False)
    yield


def _days_ago(n):
    return (datetime.now(timezone.utc).date() - timedelta(days=n)).isoformat()


def seed(n=15):
    """Default order = virality desc: P0..P14. gmv rises with i (so gmv order is the reverse of the default),
    growth is i*3 except a few nulls, launch_date i*10 days ago except a few nulls."""
    rows = []
    for i in range(n):
        rows.append({"id": str(uuid.UUID(int=i + 1)), "product_name": f"P{i}", "virality_score": 100 - i,
                     "gmv_7d": 1000.0 + i * 100, "revenue_window": 1000.0 + i * 100, "window_days": 7,
                     "gmv_growth_pct": None if i in (2, 5) else float(i * 3),
                     "launch_date": None if i in (1, 4) else _days_ago(i * 10),
                     "tiktok_price": 10.0, "category": "Home", "is_active": True})
    DB.tables["tiktok_products"] = rows
    return rows


def _name(p):
    """Seed name for a row: blurred Free rows carry "Locked product", so map our own UUID back (P<i>)."""
    return f"P{uuid.UUID(p['id']).int - 1}" if p.get("name_locked") else p["product_name"]


def names(r):
    return [_name(p) for p in r.json()["products"]]


@pytest.fixture
def top3(monkeypatch):
    """The old top-3 teaser (FREE_GMV_VISIBLE=3 on Render); the default since 2026-12-05 is 0."""
    monkeypatch.setattr(tc.cv2, "FREE_GMV_VISIBLE", 3)


def pro():
    DB.add_user("p", "pro@example.com", plan="pro")
    return H("p")


# ---------------------------------------------------------------- whitelist / validation
@pytest.mark.parametrize("qs", ["sort=gmv_7d;drop", "sort=gmv_7d%3Bdrop%20table%20x", "sort=id",
                                "sort=product_name", "dir=sideways", "dir=asc;drop", "launched_within=0",
                                "launched_within=3651", "launched_within=abc"])
def test_bad_sort_dir_launch_rejected(qs):
    h = pro()
    assert client.get(f"/products?{qs}", headers=h).status_code == 422
    assert client.get(f"/search?q=P1&{qs}", headers=h).status_code == 422
    assert client.get(f"/products?{qs}", headers=H()).status_code == 422     # Free too


def test_sort_column_comes_from_the_dict_not_the_request():
    assert main.SORT_COLUMNS == {"virality_score": "virality_score", "gmv_7d": "gmv_7d",
                                 "growth": "gmv_growth_pct", "launch_date": "launch_date"}


# ---------------------------------------------------------------- paid
def test_paid_default_order_unchanged_without_sort():
    seed()
    h = pro()
    assert names(client.get("/products?limit=5", headers=h)) == ["P0", "P1", "P2", "P3", "P4"]
    # dir alone does not change the default order
    assert names(client.get("/products?limit=5&dir=asc", headers=h)) == ["P0", "P1", "P2", "P3", "P4"]


def test_paid_sort_asc_desc_nulls_last_and_paging():
    seed()
    h = pro()
    assert names(client.get("/products?sort=gmv_7d&limit=3", headers=h)) == ["P14", "P13", "P12"]
    assert names(client.get("/products?sort=gmv_7d&dir=asc&limit=3", headers=h)) == ["P0", "P1", "P2"]
    g = names(client.get("/products?sort=growth&limit=100", headers=h))
    assert g[:2] == ["P14", "P13"] and g[-2:] == ["P2", "P5"]               # nulls last, id tie-break
    ga = names(client.get("/products?sort=growth&dir=asc&limit=100", headers=h))
    assert ga[:2] == ["P0", "P1"] and ga[-2:] == ["P2", "P5"]               # nulls last on asc too
    ld = names(client.get("/products?sort=launch_date&limit=100", headers=h))
    assert ld[0] == "P0" and ld[-2:] == ["P1", "P4"]
    p2 = names(client.get("/products?sort=gmv_7d&limit=3&offset=3", headers=h))
    assert p2 == ["P11", "P10", "P9"]


def test_paid_launched_within_filters_and_total_is_exact():
    seed()
    h = pro()
    r = client.get("/products?launched_within=45&limit=2", headers=h).json()
    # i*10 <= 45 days -> P0..P4; P1 and P4 have no launch_date and are excluded
    assert r["total_available"] == 3 and [p["product_name"] for p in r["products"]] == ["P0", "P2"]
    r2 = client.get("/products?launched_within=45&sort=launch_date&dir=asc", headers=h).json()
    assert [p["product_name"] for p in r2["products"]] == ["P3", "P2", "P0"]
    s = client.get("/search?q=P1&launched_within=3650&sort=gmv_7d", headers=h).json()
    # P1 (null launch) excluded; P10..P14 kept
    assert s["total_available"] == 5 and [p["product_name"] for p in s["products"]][:2] == ["P14", "P13"]


def test_paid_cache_key_includes_sort():
    seed()
    h = pro()
    a = names(client.get("/products?limit=3", headers=h))
    b = names(client.get("/products?limit=3&sort=gmv_7d", headers=h))
    assert a != b


# ---------------------------------------------------------------- free
def test_free_set_never_changes(monkeypatch):
    tc.on(monkeypatch)
    seed()
    base = set(names(client.get("/products", headers=H())))
    assert base == {f"P{i}" for i in range(10)}
    for qs in ("sort=gmv_7d", "sort=gmv_7d&dir=asc", "sort=growth", "sort=growth&dir=asc",
               "sort=launch_date&dir=asc", "sort=virality_score&dir=asc", "launched_within=3650&sort=growth"):
        got = set(names(client.get(f"/products?{qs}", headers=H())))
        assert got <= base, qs                                   # never reaches beyond the top 10
    assert set(names(client.get("/search?q=P14&sort=growth", headers=H()))) == base


def test_free_gmv_sort_is_ignored(monkeypatch):
    tc.on(monkeypatch)
    seed()
    default = names(client.get("/products", headers=H()))
    assert names(client.get("/products?sort=gmv_7d", headers=H())) == default
    assert names(client.get("/products?sort=gmv_7d&dir=asc", headers=H())) == default


def test_free_growth_and_launch_sort_within_top10(monkeypatch):
    tc.on(monkeypatch)
    seed()
    g = names(client.get("/products?sort=growth", headers=H()))
    assert g == ["P9", "P8", "P7", "P6", "P4", "P3", "P1", "P0", "P2", "P5"]
    r = client.get("/products?launched_within=45", headers=H()).json()
    assert [_name(p) for p in r["products"]] == ["P0", "P2", "P3"]
    assert r["total_available"] == 3 and r["count"] == 3


def test_free_blur_is_unaffected_by_sort(monkeypatch, top3):
    tc.on(monkeypatch)
    seed()
    def unblurred(qs):
        return {_name(p) for p in client.get(f"/products?{qs}", headers=H()).json()["products"]
                if not p.get("gmv_locked")}
    assert unblurred("") == {"P0", "P1", "P2"}
    for qs in ("sort=growth", "sort=growth&dir=asc", "sort=launch_date&dir=asc",
               "sort=virality_score&dir=asc", "sort=gmv_7d&dir=asc"):
        assert unblurred(qs) == {"P0", "P1", "P2"}, qs
    rows = client.get("/products?sort=virality_score&dir=asc", headers=H()).json()["products"]
    assert _name(rows[0]) == "P9" and rows[0]["gmv_locked"] is True and rows[0]["gmv_7d"] is None
    # the filter can drop unblurred rows but never unblur others
    assert unblurred("launched_within=45") == {"P0", "P2"}



def test_free_default_blurs_every_row_and_hides_identity(monkeypatch):
    """2026-12-05 owner: "blur all". No name, photo, exact price, TikTok id/link or shop on any Free row."""
    tc.on(monkeypatch)
    seed()
    rows = client.get("/products", headers=H()).json()["products"]
    assert len(rows) == 10 and all(p["gmv_locked"] and p["name_locked"] for p in rows)
    for p in rows:
        assert p["product_name"] == "Locked product" and p["price_band"] == "$10-25"
        for k in ("tiktok_price", "tiktok_product_id", "tiktok_product_url", "thumbnail_url",
                  "image_storage_url", "shop_name", "gmv_7d", "virality_score"):
            assert p.get(k) is None, k
    d = client.get(f"/products/{rows[0]['id']}", headers=H()).json()["product"]
    assert d["name_locked"] and d["product_name"] == "Locked product" and d.get("tiktok_product_url") is None


# ---------------------------------------------------------------- autopilot IndexNow key
def test_autopilot_indexnow_key_has_no_default_and_ping_is_a_noop(monkeypatch, caplog):
    import importlib
    import sys
    sys.modules.pop("autopilot", None)
    monkeypatch.delenv("INDEXNOW_KEY", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    ap = importlib.import_module("autopilot")
    assert ap.INDEXNOW_KEY == ""
    called = []
    monkeypatch.setattr(ap.requests, "post", lambda *a, **k: called.append(1))
    with caplog.at_level("WARNING", logger="autopilot"):
        ap.ping_indexnow("https://blog.example.com/x")          # no crash, no request
    assert called == [] and "INDEXNOW_KEY is not set" in caplog.text
    monkeypatch.setenv("INDEXNOW_KEY", "test-key-not-real")
    ap = importlib.reload(ap)
    sent = []
    monkeypatch.setattr(ap.requests, "post",
                        lambda url, json=None, timeout=None: sent.append(json) or type("R", (), {"status_code": 200})())
    ap.ping_indexnow("https://blog.example.com/x")
    assert sent and sent[0]["key"] == "test-key-not-real"
    sys.modules.pop("autopilot", None)


def test_free_suppliers_need_unlock_when_blur_on(monkeypatch):
    """Supplier results name the product: with the blur on, Free needs the $1 unlock even for the top 10."""
    tc.on(monkeypatch)
    rows = seed()
    DB.add_user("f", "free@example.com")
    r = client.get(f"/products/{rows[0]['id']}/suppliers/alibaba", headers=H("f"))
    assert r.status_code == 403 and r.json()["detail"]["code"] == "upgrade_required"


def test_free_shops_hide_identity_when_blur_on(monkeypatch):
    tc.on(monkeypatch)
    DB.tables["shops"] = [{"id": "s1", "shop_name": "GlowLab Beauty", "gmv_total": 50000.0,
                           "shop_url": "https://x", "avatar_url": "https://y", "gmv_growth_pct": 5.0}]
    main._free_cache.clear()
    s = client.get("/shops", headers=H()).json()["shops"][0]
    assert s["shop_name"] == "Gl••••••••••ty" and s["shop_url"] is None and s["avatar_url"] is None
    assert s["gmv_total"] is None and s["shop_locked"] is True and s["gmv_growth_pct"] == 5.0
