"""Creators v2 + Free blur + one-time unlock (2026-12-02). Offline: fake Supabase, no Apify, no Lemon Squeezy.

Covers: actor parsing / email cleanup / top-N selection, fill-nulls-only creator writes, flags off = no
change, Free GMV only on the top 3 (values not sent), creator masking for Free, Pro full, $1 unlock full,
supplier teaser (range, no cost/link), unlocked suppliers without credits, webhook unlock insert /
idempotency / forged product / refund, pack reveals, unlock checkout payload."""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import uuid

import pytest

import test_security as ts          # sets env + patches supabase before importing main
from test_security import DB, H, client, main

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("fetch_product_creators",
                                               os.path.join(ROOT, "scripts", "fetch_product_creators.py"))
fpc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fpc)

import creators_v2 as cv2  # noqa: E402

FLAGS = ("CREATORS_V2_ENABLED", "FREE_BLUR_ENABLED", "LS_UNLOCK_VARIANT_ID", "LS_UNLOCK_PRODUCT_ID",
         "UNLOCK_PRICE_LABEL", "UNLOCK_PACK_SIZE", "UNLOCK_KIND")


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    DB.reset()
    main._free_cache.clear()
    main.limiter.reset()
    main._manual_limits.storage.reset()
    for f in FLAGS:
        monkeypatch.delenv(f, raising=False)
    yield


def on(monkeypatch, creators=True, blur=True, variant="999"):
    if creators:
        monkeypatch.setenv("CREATORS_V2_ENABLED", "true")
    if blur:
        monkeypatch.setenv("FREE_BLUR_ENABLED", "true")
    if variant:
        monkeypatch.setenv("LS_UNLOCK_VARIANT_ID", variant)


# ------------------------------------------------------------------ fixture data (made up)
ACTOR_ITEMS = [
    {"type": "product", "productId": "1001", "title": "Blanket"},
    {"type": "creator", "username": "@Alice.Cozy", "followers": 412900, "videos": 300, "earnsCommission": True,
     "emails": ["-Alice@Gmail.com."], "profileUrl": "https://www.tiktok.com/@alice.cozy",
     "promotedProducts": [{"productId": "1001"}],
     "promoVideos": [{"productId": "1001", "views": 500, "url": "https://t/v/1", "uploadedAt": "2026-05-01T00:00:00Z"},
                     {"productId": "1001", "views": 3000, "url": "https://t/v/2", "uploadedAt": "2026-06-01T00:00:00Z"}]},
    {"type": "creator", "username": "bob", "followers": 1000, "bio": "collabs: BOB@agency.co;", "emails": [],
     "promotedProducts": [{"productId": "1001"}, {"productId": "2002"}], "promoViews": 99, "promoVideoCount": 1},
    {"type": "creator", "username": "nomail", "followers": 50, "emails": [], "bio": "hi",
     "promotedProducts": [{"productId": "1001"}],
     "promoVideos": [{"productId": "1001", "views": 10_000, "url": "https://t/v/3"}]},
    {"type": "creator", "username": "elsewhere", "promotedProducts": [{"productId": "7777"}]},
    {"type": "notice", "kind": "not-found", "input": "https://shop.tiktok.com/us/pdp/3003"},
    {"type": "notice", "notice": "Run summary"},
]


def test_parse_actor_rows_and_clean_emails():
    rows = fpc.creator_rows(ACTOR_ITEMS, wanted={"1001", "2002"})
    by = {(r["product_id"], r["handle"]): r for r in rows}
    assert ("7777", "elsewhere") not in by                     # not a product we asked for
    a = by[("1001", "alice.cozy")]
    assert a["email"] == "alice@gmail.com"                      # stray punctuation trimmed, lowercased
    assert a["promo_videos"] == 2 and a["promo_views"] == 3500
    assert a["best_video_url"] == "https://t/v/2" and a["best_video_views"] == 3000
    assert a["last_posted"] == "2026-06-01T00:00:00Z" and a["earns_commission"] is True
    assert by[("1001", "bob")]["email"] == "bob@agency.co"      # from the bio
    assert by[("2002", "bob")]["promo_views"] == 99             # creator-level fallback
    assert by[("1001", "nomail")]["email"] is None
    assert fpc.not_found(ACTOR_ITEMS) == ["https://shop.tiktok.com/us/pdp/3003"]


def test_top_per_product_keeps_n_by_views():
    rows = fpc.creator_rows(ACTOR_ITEMS, wanted={"1001"})
    top = fpc.top_per_product(rows, 2)
    assert [r["handle"] for r in top] == ["nomail", "alice.cozy"]


def test_cost_estimate_and_actor_input():
    assert fpc.estimate_cost(50, 10) == pytest.approx(1.76)
    inp = fpc.actor_input(["1"], 10)
    assert inp["startUrls"] == [{"url": "https://shop.tiktok.com/us/pdp/1"}]
    assert inp["includeCreators"] and not inp["trackSales"] and not inp["productDetails"]
    assert inp["maxReviewsPerProduct"] == 0 and inp["bestSellers"] is False


def test_fill_nulls_never_overwrites_kalodata():
    existing = {"tiktok_handle": "bob", "followers": 777, "gmv_total": 5000, "contact_email": None}
    new = fpc.creator_record({"handle": "bob", "followers": 1000, "email": "bob@x.co", "profile_url": "u"}, "T")
    w = fpc.merge_fill_nulls(existing, new)
    assert "followers" not in w and "gmv_total" not in w
    assert w["contact_email"] == "bob@x.co" and w["last_fetched_at"] == "T"
    assert fpc.merge_fill_nulls(None, new)["followers"] == 1000


def test_write_db_fills_nulls_and_links(tmp_path):
    DB.tables["creators"] = [{"tiktok_handle": "bob", "followers": 777, "gmv_total": 5000.0, "contact_email": None}]
    rows = fpc.top_per_product(fpc.creator_rows(ACTOR_ITEMS, wanted={"1001"}), 10)
    fpc.write_db(main.supabase, rows, "2026-12-02T00:00:00+00:00", log=lambda *a: None)
    bob = next(c for c in DB.tables["creators"] if c["tiktok_handle"] == "bob")
    assert bob["followers"] == 777 and bob["gmv_total"] == 5000.0 and bob["contact_email"] == "bob@agency.co"
    assert {c["tiktok_handle"] for c in DB.tables["creators"]} == {"bob", "alice.cozy", "nomail"}
    assert len(DB.tables["product_creators"]) == 3
    stats = fpc.write_outputs(str(tmp_path), {"items": ACTOR_ITEMS}, rows, "T")
    assert stats["with_email"] == 2 and (tmp_path / "seed.sql").read_text().count("coalesce(creators.") > 0
    header = (tmp_path / "product_creators.csv").read_text().splitlines()[0]
    assert header == ",".join(fpc.ARTIFACT_CSV_COLS) and "email" not in header     # the CI artifact has no PII
    csv_text = (tmp_path / "product_creators.csv").read_text()
    assert "alice@gmail.com" not in csv_text and "bob@agency.co" not in csv_text


def test_masks():
    assert cv2.mask_email("Jane.Doe@gmail.com") == "j***@gmail.com"
    assert cv2.mask_handle("kenzifigard") == "ke•••••••rd"
    assert cv2.round_count(412_900) == 410_000
    assert cv2.margin_range([38.2, 44.9]) == {"low": 35, "high": 45, "label": "High", "text": "35–45%"}
    assert cv2.margin_range([40.0])["text"] == "40–45%"


# ------------------------------------------------------------------ catalogue fixtures
def seed(n=12):
    rows = []
    for i in range(n):
        rows.append({"id": str(uuid.UUID(int=i + 1)), "tiktok_product_id": str(1000 + i), "product_name": f"P{i}",
                     "virality_score": 100 - i, "tiktok_price": 40.0, "category": "Home > Bedding > Blankets",
                     "is_active": True, "gmv_7d": 70000.0 - i, "revenue_window": 10000.0 - i, "window_days": 1,
                     "units_sold_7d": 300, "video_revenue": 5.0, "gmv_growth_pct": 12.5})
    DB.tables["tiktok_products"] = rows
    return rows


def seed_creators(pid_tt="1000"):
    DB.tables["product_creators"] = [
        {"tiktok_product_id": pid_tt, "tiktok_handle": f"creator{i}", "followers": 123_456 + i, "promo_videos": 2,
         "promo_views": 1_000_000 - i, "best_video_url": f"https://t/v/{i}", "best_video_views": 900_000 - i,
         "earns_commission": True} for i in range(5)]
    DB.tables["creators"] = [{"tiktok_handle": f"creator{i}", "contact_email": f"c{i}@gmail.com" if i % 2 == 0 else None}
                             for i in range(5)] + [
        {"tiktok_handle": "similar1", "niche": "Blankets", "gmv_total": 9e5, "followers": 5000,
         "contact_email": "s@x.com", "avg_unit_price": 35.0},
        {"tiktok_handle": "faraway", "niche": "Blankets", "gmv_total": 8e5, "avg_unit_price": 500.0}]


def unlock_row(user, product_id, kind="all", order="o-1", slot=0, revoked=None):
    DB.tables.setdefault("product_unlocks", []).append(
        {"id": len(DB.tables.get("product_unlocks", [])) + 1, "user_id": user.id, "product_id": product_id,
         "kind": kind, "order_id": order, "slot": slot, "revoked_at": revoked})


# ------------------------------------------------------------------ flags off = today
def test_flags_off_nothing_changes():
    rows = seed()
    DB.add_user("f", "free@example.com")
    r = client.get("/products", headers=H("f")).json()
    assert all("gmv_locked" not in p for p in r["products"]) and r["products"][9]["gmv_7d"] == rows[9]["gmv_7d"]
    assert r["features"] == {"free_blur": False, "creators_v2": False} and r["total_available"] == 10
    assert client.get(f"/products/{rows[0]['id']}/creators", headers=H("f")).status_code == 404
    assert client.get(f"/products/{rows[0]['id']}/suppliers-teaser", headers=H("f")).status_code == 404


# ------------------------------------------------------------------ GMV blur
def test_free_sees_gmv_on_top3_only_and_values_are_not_sent(monkeypatch):
    on(monkeypatch)
    monkeypatch.setattr(cv2, "FREE_GMV_VISIBLE", 3)      # the old teaser, now opt-in (default 0)
    rows = seed()
    DB.add_user("f", "free@example.com")
    r = client.get("/products", headers=H("f")).json()
    ps = r["products"]
    assert len(ps) == 10 and r["gmv_visible"] == 3 and r["total_available"] == 10 and r["catalogue_total"] == 12
    assert r["limits"] == {"free_limit": 10, "gmv_visible": 3} and r["features"]["free_blur"] is True
    for p in ps[:3]:
        assert p["gmv_locked"] is False and p["gmv_7d"] is not None
    for p in ps[3:]:
        assert p["gmv_locked"] is True and p["gmv_bucket"] == "$5K+"
        for k in ("gmv_7d", "revenue_window", "revenue_per_day", "units_sold_7d", "video_revenue"):
            assert p[k] is None, k
        assert p["gmv_growth_pct"] == 12.5 and p["product_name"] == "Locked product"   # signal stays, identity goes
    raw = json.dumps(ps[3:])
    assert "69996" not in raw and "9996" not in raw
    # the shared cache was not modified
    assert main.free_top_products()[5]["gmv_7d"] == rows[5]["gmv_7d"]
    # same rule on search and tier and the single product
    assert client.get("/search?q=zz", headers=H("f")).json()["products"][5]["gmv_7d"] is None
    tier = client.get("/products/tier/hot", headers=H("f")).json()["products"]
    assert tier[0]["gmv_7d"] is not None and tier[5]["gmv_7d"] is None
    assert client.get(f"/products/{rows[5]['id']}", headers=H("f")).json()["product"]["gmv_7d"] is None
    assert client.get(f"/products/{rows[1]['id']}", headers=H("f")).json()["product"]["gmv_7d"] is not None


def test_signed_out_also_blurred_and_pro_sees_all(monkeypatch):
    on(monkeypatch)
    seed()
    assert client.get("/products", headers=H()).json()["products"][4]["gmv_7d"] is None
    DB.add_user("p", "pro@example.com", plan="pro")
    ps = client.get("/products?limit=100", headers=H("p")).json()["products"]
    assert len(ps) == 12 and all(p.get("gmv_7d") is not None and "gmv_locked" not in p for p in ps)


def test_unlocked_product_shows_gmv_for_that_user(monkeypatch):
    on(monkeypatch)
    rows = seed()
    u = DB.add_user("f", "free@example.com")
    unlock_row(u, rows[6]["id"])
    ps = client.get("/products", headers=H("f")).json()["products"]
    assert ps[6]["gmv_7d"] is not None and ps[7]["gmv_7d"] is None


# ------------------------------------------------------------------ creators endpoint
def test_free_creators_are_masked(monkeypatch):
    on(monkeypatch)
    rows = seed()
    seed_creators()
    DB.add_user("f", "free@example.com")
    r = client.get(f"/products/{rows[0]['id']}/creators", headers=H("f"))
    assert r.status_code == 200
    d = r.json()
    assert d["locked"] is True and d["summary"]["text"] == "5 creators selling this · 3 with email"
    assert d["unlock"]["available"] and d["unlock"]["price_label"] == "$1"
    ex = d["exact"]
    assert len(ex) == 5 and all(c["locked"] and c["email"] is None and c["best_video_url"] is None
                                and c["profile_url"] is None for c in ex)
    assert ex[0]["handle"] == "cr••••r0" and ex[0]["email_masked"] == "c***@gmail.com"
    assert ex[0]["followers"] == 120_000 and ex[0]["best_video_views"] == 900_000
    assert ex[2]["handle"] is None and ex[2]["followers"] is None and ex[2]["has_email"] is True
    raw = json.dumps(d)
    assert "c0@gmail.com" not in raw and "creator0" not in raw and "https://t/v/0" not in raw
    sim = d["similar"]
    assert d["summary"]["similar_total"] == 1 and sim[0]["email"] is None   # faraway is out of the price band


def test_pro_and_admin_see_everything(monkeypatch):
    on(monkeypatch)
    rows = seed()
    seed_creators()
    DB.add_user("p", "pro@example.com", plan="pro")
    d = client.get(f"/products/{rows[0]['id']}/creators", headers=H("p")).json()
    assert d["locked"] is False and d["unlock"] is None
    assert d["exact"][0]["handle"] == "creator0" and d["exact"][0]["email"] == "c0@gmail.com"
    assert d["exact"][0]["best_video_url"] == "https://t/v/0" and d["similar"][0]["email"] == "s@x.com"
    DB.add_user("b", "boss@example.com")                                  # ADMIN_EMAILS in test env
    assert client.get(f"/products/{rows[0]['id']}/creators", headers=H("b")).json()["locked"] is False


def test_unlocked_free_user_sees_everything_for_that_product_only(monkeypatch):
    on(monkeypatch)
    rows = seed()
    seed_creators()
    u = DB.add_user("f", "free@example.com")
    unlock_row(u, rows[0]["id"])
    assert client.get(f"/products/{rows[0]['id']}/creators", headers=H("f")).json()["exact"][0]["email"] == "c0@gmail.com"
    assert client.get(f"/products/{rows[1]['id']}/creators", headers=H("f")).json()["locked"] is True
    unlock_row(u, rows[1]["id"], kind="suppliers", order="o-2")          # suppliers-only unlock: creators stay locked
    assert client.get(f"/products/{rows[1]['id']}/creators", headers=H("f")).json()["locked"] is True
    unlock_row(u, rows[2]["id"], order="o-3", revoked="2026-12-01")      # refunded
    assert client.get(f"/products/{rows[2]['id']}/creators", headers=H("f")).json()["locked"] is True


def test_free_outside_top10_is_403_unless_unlocked(monkeypatch):
    on(monkeypatch)
    rows = seed()
    u = DB.add_user("f", "free@example.com")
    assert client.get(f"/products/{rows[11]['id']}/creators", headers=H("f")).status_code == 403
    unlock_row(u, rows[11]["id"])
    assert client.get(f"/products/{rows[11]['id']}/creators", headers=H("f")).status_code == 200
    assert client.get(f"/products/{rows[11]['id']}", headers=H("f")).status_code == 200


# ------------------------------------------------------------------ suppliers
def seed_suppliers(product_id):
    DB.tables["suppliers"] = [
        {"id": str(uuid.uuid4()), "tiktok_product_id": product_id, "platform": "alibaba", "supplier_name": "Acme Textiles",
         "unit_cost_min": c, "moq": 50, "supplier_url": f"https://alibaba.example/{c}", "match_method": "auto",
         "hidden": False, "similarity": None, "sourced_at": "2026-11-20"} for c in (5.0, 6.0)]


def test_supplier_teaser_shows_range_not_cost(monkeypatch):
    on(monkeypatch)
    rows = seed()
    seed_suppliers(rows[0]["id"])
    DB.add_user("f", "free@example.com")
    d = client.get(f"/products/{rows[0]['id']}/suppliers-teaser", headers=H("f")).json()
    ali = next(p for p in d["platforms"] if p["platform"] == "alibaba")
    assert d["locked"] is True and d["total"] == 2 and ali["count"] == 2
    assert ali["margin"]["text"].endswith("%") and "Supplier found · margin" in d["text"]
    raw = json.dumps(d)
    assert "alibaba.example" not in raw and "Acme" not in raw and "5.0" not in raw.replace("15.0", "")
    assert DB.consumed == []                                              # no credit touched


def test_unlocked_suppliers_without_credits(monkeypatch):
    on(monkeypatch)
    rows = seed()
    seed_suppliers(rows[0]["id"])
    u = DB.add_user("f", "free@example.com")
    assert client.get(f"/products/{rows[0]['id']}/unlocked-suppliers/alibaba", headers=H("f")).status_code == 403
    unlock_row(u, rows[0]["id"])
    r = client.get(f"/products/{rows[0]['id']}/unlocked-suppliers/alibaba", headers=H("f")).json()
    assert r["success"] and len(r["suppliers"]) == 2 and r["suppliers"][0]["supplier_url"]
    assert r["credit_charged"] is False and DB.consumed == [] and not any(
        name == "consume_credit" for name, _ in DB.rpc_calls)


# ------------------------------------------------------------------ webhook
def _post(payload):
    body = json.dumps(payload).encode()
    sig = hmac.new(b"whsec-test", body, hashlib.sha256).hexdigest()
    return client.post("/lemonsqueezy-webhook", content=body, headers={"x-signature": sig})


def unlock_order(u, product_id, *, order_id="ord1", variant="999", status="paid", forge=False, signed=True):
    custom = {"kind": "unlock", "product_id": product_id,
              "unlock_sig": main._unlock_sig(u.id, "someone-else" if forge else product_id)}
    if signed:
        custom.update({"user_id": u.id, "email": u.email, "sig": main._checkout_sig(u.id)})
    return _post({"meta": {"event_name": "order_created", "custom_data": custom},
                  "data": {"type": "orders", "id": order_id,
                           "attributes": {"status": status, "user_email": u.email, "created_at": "2026-12-02T00:00:00Z",
                                          "first_order_item": {"variant_id": int(variant)}}}})


def test_webhook_unlock_inserts_row_and_is_idempotent(monkeypatch):
    on(monkeypatch)
    rows = seed()
    u = DB.add_user("f", "free@example.com")
    assert unlock_order(u, rows[4]["id"]).status_code == 200
    assert unlock_order(u, rows[4]["id"]).status_code == 200              # LS retry
    ul = DB.tables["product_unlocks"]
    assert len(ul) == 1 and ul[0]["product_id"] == rows[4]["id"] and ul[0]["user_id"] == u.id
    assert ul[0]["kind"] == "all" and ul[0]["order_id"] == "ord1"
    assert ts.plans()["free@example.com"] == "free"                       # plan untouched
    assert not any(n in ("start_credit_period", "consume_credit") for n, _ in DB.rpc_calls)
    # and the product is now open
    seed_creators(rows[4]["tiktok_product_id"])
    assert client.get(f"/products/{rows[4]['id']}/creators", headers=H("f")).json()["locked"] is False


def test_webhook_unlock_rejects_forged_unsigned_and_unpaid(monkeypatch):
    on(monkeypatch)
    rows = seed()
    u = DB.add_user("f", "free@example.com")
    unlock_order(u, rows[4]["id"], forge=True, order_id="a")
    unlock_order(u, rows[4]["id"], signed=False, order_id="b")
    unlock_order(u, rows[4]["id"], status="pending", order_id="c")
    assert DB.tables.get("product_unlocks", []) == []


def test_webhook_refund_revokes(monkeypatch):
    on(monkeypatch)
    rows = seed()
    u = DB.add_user("f", "free@example.com")
    unlock_order(u, rows[4]["id"])
    _post({"meta": {"event_name": "order_refunded", "custom_data": {"user_id": u.id, "sig": main._checkout_sig(u.id)}},
           "data": {"type": "orders", "id": "ord1",
                    "attributes": {"status": "refunded", "user_email": u.email, "updated_at": "2026-12-03T00:00:00Z",
                                   "first_order_item": {"variant_id": 999}}}})
    assert DB.tables["product_unlocks"][0]["revoked_at"]


def test_unlock_variant_unset_keeps_old_behaviour():
    rows = seed()
    u = DB.add_user("f", "free@example.com")
    assert unlock_order(u, rows[4]["id"]).status_code == 200              # unknown variant: ignored as before
    assert DB.tables.get("product_unlocks", []) == [] and ts.plans()["free@example.com"] == "free"


def test_pack_of_reveals_and_claim(monkeypatch):
    on(monkeypatch)
    monkeypatch.setenv("UNLOCK_PACK_SIZE", "3")
    monkeypatch.setenv("UNLOCK_PRICE_LABEL", "$9")
    rows = seed()
    u = DB.add_user("f", "free@example.com")
    unlock_order(u, rows[4]["id"])
    assert len(DB.tables["product_unlocks"]) == 3
    acc = client.get(f"/products/{rows[5]['id']}/access", headers=H("f")).json()
    assert acc["spare_unlocks"] == 2 and acc["unlock"]["label"] == "Get 3 product unlocks for $9"
    assert client.post(f"/products/{rows[5]['id']}/unlock/claim", headers=H("f")).json()["success"]
    assert client.post(f"/products/{rows[6]['id']}/unlock/claim", headers=H("f")).json()["success"]
    assert client.post(f"/products/{rows[7]['id']}/unlock/claim", headers=H("f")).status_code == 402
    assert client.get(f"/products/{rows[6]['id']}/access", headers=H("f")).json()["creators"] is True


# ------------------------------------------------------------------ checkout
class _Resp:
    def __init__(self, code, body):
        self.status_code, self._body = code, body

    def json(self):
        return self._body


def test_unlock_checkout_payload(monkeypatch):
    on(monkeypatch)
    monkeypatch.setenv("LEMONSQUEEZY_API_KEY", "k")
    monkeypatch.setenv("LEMONSQUEEZY_STORE_ID", "1")
    rows = seed()
    u = DB.add_user("f", "free@example.com")
    sent = {}

    class FakeHTTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, json=None, headers=None):
            sent.update(json)
            return _Resp(201, {"data": {"attributes": {"url": "https://pay.example/u"}}})
    monkeypatch.setattr(main.httpx, "Client", FakeHTTP)
    r = client.post("/create-unlock-checkout", json={"product_id": rows[4]["id"]}, headers=H("f"))
    assert r.status_code == 200 and r.json()["checkout_url"] == "https://pay.example/u"
    attrs = sent["data"]["attributes"]
    custom = attrs["checkout_data"]["custom"]
    assert sent["data"]["relationships"]["variant"]["data"]["id"] == "999"
    assert custom["product_id"] == rows[4]["id"] and custom["user_id"] == u.id
    assert custom["unlock_sig"] == main._unlock_sig(u.id, rows[4]["id"])
    assert attrs["product_options"]["redirect_url"].endswith(f"product={rows[4]['id']}")
    assert client.post("/create-unlock-checkout", json={"product_id": rows[4]["id"]}, headers=H()).status_code == 401


def test_unlock_checkout_unconfigured_is_503(monkeypatch):
    on(monkeypatch, variant=None)
    seed()
    DB.add_user("f", "free@example.com")
    assert client.post("/create-unlock-checkout", json={"product_id": str(uuid.UUID(int=5))},
                       headers=H("f")).status_code == 503


def test_creators_tab_free_masks_email_with_total(monkeypatch):
    DB.tables["creators"] = [{"id": i, "tiktok_handle": f"h{i}", "gmv_total": 100 - i,
                              "contact_email": "jane@gmail.com" if i < 4 else None} for i in range(25)]
    r = client.get("/creators", headers=H()).json()                    # flag off: still locked (2026-12-03)
    assert r["creators"][0]["email_masked"] == "j***@gmail.com" and "total_available" not in r
    assert "jane@gmail.com" not in json.dumps(r) and r["creators"][0]["tiktok_handle"] == "h••"
    main._free_cache.clear()
    on(monkeypatch)
    r = client.get("/creators", headers=H()).json()
    assert r["total_available"] == 25 and r["with_email_shown"] == 4 and len(r["creators"]) == 10
    assert r["creators"][0]["email_masked"] == "j***@gmail.com" and "contact_email" not in r["creators"][0]
    assert "jane@gmail.com" not in json.dumps(r)
