"""Remediation 2026-12-03 (Phase 1). Offline: fake Supabase, no Apify / Groq / OpenAI / Lemon Squeezy calls.

Covers: blur allow-list + score bands, global /creators lock, shop revenue bucket, daily quota 429 (and
fail-open), Cloudflare IP trust, /track hardening, webhook claim / replay / quantity / ends_at, image-less CSV
rows with rehost, autopilot import, Apify run status / retry / deadline, and the Groq -> OpenAI fallback."""
from __future__ import annotations

import importlib
import json
import os
import sys
import types
import uuid

import httpx
import pytest

import test_security as ts          # sets env + patches supabase before importing main
from test_security import DB, H, client, main
import test_creators_v2 as tc
import test_import_audit as tia
import creators_v2 as cv2
import security

fpc = tc.fpc


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    DB.reset()
    main._free_cache.clear()
    main.limiter.reset()
    main._manual_limits.storage.reset()
    for f in tc.FLAGS:
        monkeypatch.delenv(f, raising=False)
    yield


# ---------------------------------------------------------------- 1. blur allow-list + bands
def test_virality_bands():
    assert [cv2.virality_band(s) for s in (100, 80, 79.9, 65, 64, 50, 49.9, 0)] == \
        ["80+", "80+", "65-79", "65-79", "50-64", "50-64", "<50", "<50"]
    assert cv2.virality_band(None) is None


def test_blur_is_an_allow_list_and_bands_the_score():
    row = {"id": "x", "product_name": "Mug", "virality_score": 71.3, "gmv_growth_pct": 9.0,
           "creator_count": 120, "creator_conversion_pct": 3.2, "rating": 4.8, "review_count": 900,
           "brand_new_metric": 12345, "mall_take": 999, "revenue_window": 20000.0, "tiktok_price": 9.99}
    b = cv2.blur_product(row)
    assert b["virality_score"] is None and b["virality_band"] == "65-79" and b["gmv_bucket"] == "$10K+"
    for k in ("creator_count", "creator_conversion_pct", "rating", "review_count", "brand_new_metric",
              "mall_take", "revenue_window"):
        assert b[k] is None, k                                 # unknown / score-input columns fail closed
    assert b["product_name"] == "Locked product" and b["tiktok_price"] is None and b["gmv_growth_pct"] == 9.0
    assert b["price_band"] == "Under $10" and b["name_locked"] is True
    assert set(b) - set(row) == {"virality_band", "gmv_locked", "gmv_bucket", "name_locked", "price_band",
                                    "units_bucket", "video_views_bucket", "creators_bucket"}


def test_products_rows_carry_band_and_blurred_rows_have_no_score(monkeypatch):
    tc.on(monkeypatch)
    monkeypatch.setattr(tc.cv2, "FREE_GMV_VISIBLE", 3)
    tc.seed()
    r = client.get("/products", headers=H()).json()
    ps = r["products"]
    assert ps[0]["virality_score"] == 100 and ps[0]["virality_band"] == "80+"
    assert all(p["virality_score"] is None and p["virality_band"] == "80+" for p in ps[3:])
    assert "92" not in json.dumps([p.get("virality_score") for p in ps[3:]])
    assert r["offers"]["pro_price_label"] == "$39/mo" and r["offers"]["unlock"]["enabled"] is True
    DB.add_user("p", "pro@example.com", plan="pro")
    paid = client.get("/products?limit=5&offset=2", headers=H("p")).json()
    assert paid["total_available"] == 12 and len(paid["products"]) == 5 and paid["products"][0]["virality_band"]
    assert paid["plan"] == "pro" and paid["features"]["free_blur"] is True


def test_tier_and_search_carry_contract_fields(monkeypatch):
    tc.on(monkeypatch)
    tc.seed()
    t = client.get("/products/tier/hot", headers=H()).json()
    assert t["tier"] == "hot" and len(t["products"]) == 10 and t["total_available"] == 10 and "limits" in t
    DB.add_user("p", "pro@example.com", plan="pro")
    s = client.get("/search?q=P1&limit=2", headers=H("p")).json()
    assert s["total_available"] == 3 and len(s["products"]) == 2 and "features" in s   # P1, P10, P11
    assert client.get("/search?q=%25%25", headers=H("p")).json()["total_available"] == 0  # % is literal


# ---------------------------------------------------------------- 2. global /creators lock
def test_free_global_creators_never_send_identities():
    DB.tables["creators"] = [{"id": i, "tiktok_handle": f"secrethandle{i}", "username": f"secrethandle{i}",
                              "creator_name": f"Real Name {i}", "profile_url": f"https://www.tiktok.com/@secrethandle{i}",
                              "tiktok_url": f"https://tt/{i}", "best_video_url": f"https://v/{i}",
                              "contact_email": f"person{i}@gmail.com", "followers": 123_456, "gmv_total": 100 - i,
                              "niche": "Beauty"} for i in range(12)]
    r = client.get("/creators", headers=H()).json()
    raw = json.dumps(r)
    for bad in ("secrethandle", "Real Name", "https://v/", "https://tt/", "person0@gmail.com"):
        assert bad not in raw, bad
    c0, c5 = r["creators"][0], r["creators"][5]
    assert c0["tiktok_handle"] == cv2.mask_handle("secrethandle0") == c0["username"] and c0["locked"] is True
    assert c0["email_masked"] == "p***@gmail.com" and c0["followers"] == 120_000 and c0["niche"] == "Beauty"
    assert c5["tiktok_handle"] is None and c5["followers"] is None and c5["has_email"] is True
    assert c5["profile_url"] is None and c5["tiktok_url"] is None and c5["best_video_url"] is None
    DB.add_user("p", "pro@example.com", plan="pro")
    assert client.get("/creators", headers=H("p")).json()["creators"][0]["tiktok_handle"] == "secrethandle0"


# ---------------------------------------------------------------- 3. shops bucket
def test_catalogue_shops_free_get_a_bucket_not_revenue():
    DB.tables["tiktok_products"] = [
        {"id": str(uuid.UUID(int=i + 1)), "product_name": f"P{i}", "shop_name": f"Shop {i % 3}", "virality_score": 90 - i,
         "revenue_window": 12_345.0 + i, "window_days": 7, "is_active": True} for i in range(9)]
    free = client.get("/shops/catalogue", headers=H()).json()["shops"]
    assert free and all(s["revenue_window"] is None and s["revenue_share_pct"] is None for s in free)
    assert free[0]["revenue_bucket"] == "$10K+" and free[0]["revenue_locked"] is True
    assert "12345" not in json.dumps([{k: v for k, v in s.items() if k != "top_products"} for s in free])
    DB.add_user("p", "pro@example.com", plan="pro")
    paid = client.get("/shops/catalogue", headers=H("p")).json()["shops"]
    assert paid[0]["revenue_window"] > 0 and paid[0]["revenue_share_pct"] > 0 and "revenue_bucket" not in paid[0]


def test_shops_table_free_get_no_money_numbers():
    DB.tables["shops"] = [{"id": i, "shop_name": f"S{i}", "gmv_total": 54_321.0 - i, "gmv_7d": 7_777.0,
                           "video_revenue": 4_444.0, "units_sold": 999, "gmv_growth_pct": 12.5,
                           "follower_count": 100} for i in range(3)]
    free = client.get("/shops", headers=H()).json()["shops"]
    assert free and all(s["gmv_total"] is None and s["gmv_7d"] is None and s["video_revenue"] is None
                        and s["units_sold"] is None for s in free)
    assert free[0]["revenue_bucket"]
    assert free[0]["revenue_locked"] is True and free[0]["gmv_growth_pct"] == 12.5 and free[0]["follower_count"] == 100
    assert "54321" not in json.dumps(free) and "7777" not in json.dumps(free)
    DB.add_user("p", "pro@example.com", plan="pro")
    paid = client.get("/shops", headers=H("p")).json()["shops"]
    assert paid[0]["gmv_total"] == 54_321.0 and "revenue_bucket" not in paid[0]


# ---------------------------------------------------------------- 4. daily quota
def _creators(n=25):
    DB.tables["creators"] = [{"id": i, "tiktok_handle": f"h{i:02d}", "gmv_total": 1000 - i,
                              "contact_email": f"x{i}@m.com"} for i in range(n)]


def test_paid_creators_daily_quota_partial_then_429(monkeypatch):
    monkeypatch.setattr(main, "CREATORS_DAILY_CAP", 15)
    _creators()
    u = DB.add_user("p", "pro@example.com", plan="pro")
    a = client.get("/creators?limit=10", headers=H("p"))
    b = client.get("/creators?limit=10&offset=10", headers=H("p"))
    c = client.get("/creators?limit=10&offset=20", headers=H("p"))
    assert a.status_code == 200 and len(a.json()["creators"]) == 10 and a.json()["quota"] == {"limit": 15, "used": 10}
    assert b.status_code == 200 and len(b.json()["creators"]) == 5                    # only what is left
    assert c.status_code == 429
    assert c.json() == {"detail": "daily_limit", "limit": 15, "resets_at": "2026-12-04T00:00:00Z"}
    assert DB.usage[(u.id, "creators")] == 15


def test_quota_fails_open_and_admins_are_not_counted(monkeypatch):
    monkeypatch.setattr(main, "CREATORS_DAILY_CAP", 1)
    _creators()
    DB.add_user("p", "pro@example.com", plan="pro")
    DB.fail_rpcs.add("consume_usage")
    r = client.get("/creators?limit=5", headers=H("p"))
    assert r.status_code == 200 and len(r.json()["creators"]) == 5 and "quota" not in r.json()
    DB.fail_rpcs.clear()
    DB.rpc_calls.clear()
    DB.add_user("boss", "boss@example.com")
    assert client.get("/creators?limit=5", headers=H("boss")).status_code == 200
    assert not any(n == "consume_usage" for n, _ in DB.rpc_calls)


def test_creators_offset_is_clamped(monkeypatch):
    monkeypatch.setattr(main, "CREATORS_MAX_OFFSET", 20)
    _creators()
    DB.add_user("p", "pro@example.com", plan="pro")
    r = client.get("/creators?limit=10&offset=999999", headers=H("p")).json()
    assert r["offset"] == 20 and [c["tiktok_handle"] for c in r["creators"]] == [f"h{i}" for i in range(20, 25)]


def test_product_creators_daily_quota_429(monkeypatch):
    tc.on(monkeypatch)
    monkeypatch.setattr(main, "PRODUCT_CREATORS_DAILY_CAP", 2)
    rows = tc.seed()
    tc.seed_creators()
    DB.add_user("p", "pro@example.com", plan="pro")
    DB.add_user("f", "free@example.com")
    codes = [client.get(f"/products/{rows[0]['id']}/creators", headers=H("p")).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    r = client.get(f"/products/{rows[0]['id']}/creators", headers=H("p")).json()
    assert r["detail"] == "daily_limit" and r["limit"] == 2 and r["resets_at"]
    # Free gets the locked teaser and is never counted
    assert client.get(f"/products/{rows[0]['id']}/creators", headers=H("f")).status_code == 200


# ---------------------------------------------------------------- 5. Cloudflare IP trust
class _Req:
    def __init__(self, peer, **headers):
        self.client = types.SimpleNamespace(host=peer) if peer else None
        self.headers = {k.replace("_", "-").lower(): v for k, v in headers.items()}


def test_cf_header_trusted_only_from_cloudflare(monkeypatch):
    monkeypatch.delenv("TRUSTED_PROXY_CIDRS", raising=False)
    cf_edge, attacker = "172.70.1.2", "203.0.113.9"
    assert security.client_ip(_Req(cf_edge, cf_connecting_ip="198.51.100.7")) == "198.51.100.7"
    assert security.client_ip(_Req(attacker, cf_connecting_ip="198.51.100.7")) == attacker      # spoof ignored
    # behind Render's internal proxy: the LAST X-Forwarded-For hop is the real peer
    assert security.client_ip(_Req("10.1.2.3", cf_connecting_ip="1.2.3.4",
                                   x_forwarded_for=f"9.9.9.9, {cf_edge}")) == "1.2.3.4"
    assert security.client_ip(_Req("10.1.2.3", cf_connecting_ip="1.2.3.4",
                                   x_forwarded_for=f"{cf_edge}, {attacker}")) == attacker
    assert security.client_ip(_Req("2606:4700::1", cf_connecting_ip="2001:db8::5")) == "2001:db8::5"
    assert security.client_ip(_Req(cf_edge, cf_connecting_ip="not-an-ip")) == cf_edge
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "203.0.113.0/24")
    assert security.client_ip(_Req(attacker, cf_connecting_ip="198.51.100.7")) == "198.51.100.7"
    assert security.client_ip(_Req(cf_edge, cf_connecting_ip="198.51.100.7")) == cf_edge       # override replaces


def test_spoofed_cf_header_does_not_dodge_the_rate_limit(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "173.245.48.0/20")     # the test client (127.0.0.1) is not trusted
    spoof = TestClientFromPublicIP()
    codes = [spoof.get("/stats", headers={"X-API-Key": "test-api-key", "CF-Connecting-IP": f"5.5.5.{i}"}).status_code
             for i in range(62)]
    assert codes[-1] == 429


def TestClientFromPublicIP():
    from fastapi.testclient import TestClient
    return TestClient(main.app, raise_server_exceptions=False, client=("203.0.113.50", 1234))


# ---------------------------------------------------------------- 6. /track
def _track(body, token=None):
    return client.post("/track", json=body, headers=H(token))


def test_track_rejects_server_only_events_and_ignores_body_email():
    for ev in ("payment_success", "checkout_start", "checkout_failed", "checkout_anything"):
        assert _track({"anon_id": "a", "event": ev}).status_code == 400, ev
    assert _track({"anon_id": "a", "event": "page_view", "user_email": "victim@example.com"}).json() == {"ok": True}
    DB.add_user("t", "real@example.com")
    _track({"anon_id": "b", "event": "login", "user_email": "victim@example.com"}, token="t")
    emails = [e["user_email"] for e in DB.tables["user_events"]]
    assert emails == [None, "real@example.com"] and "victim@example.com" not in emails


def test_track_props_cap_and_rate_limit():
    assert _track({"anon_id": "a", "event": "page_view", "props": {"x": "y" * 3000}}).status_code == 413
    assert _track({"anon_id": "a", "event": "page_view", "props": {"x": "y" * 100}}).status_code == 200
    ip = "198.18.0.1"
    codes = [client.post("/track", json={"anon_id": "a", "event": "page_view"}, headers=H(ip=ip)).status_code
             for _ in range(121)]
    assert codes[0] == 200 and codes[-1] == 429


# ---------------------------------------------------------------- 7. webhooks
def test_webhook_claim_is_insert_or_ignore_and_released_on_failure(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "_process_webhook", lambda p: calls.append(1) or {"status": "ok"})
    payload = {"meta": {"event_name": "subscription_updated"}, "data": {"type": "subscriptions", "id": "9",
                                                                         "attributes": {"updated_at": "2026-12-01T00:00:00Z"}}}
    assert main._handle_webhook(payload) == {"status": "ok"}
    assert main._handle_webhook(payload) == {"status": "ok", "duplicate": True}
    assert len(calls) == 1 and ("webhook_events", "id", True) in DB.upserts

    def boom(p):
        raise main.WebhookRetry("db down")
    monkeypatch.setattr(main, "_process_webhook", boom)
    p2 = dict(payload, data=dict(payload["data"], id="10"))
    with pytest.raises(main.WebhookRetry):
        main._handle_webhook(p2)
    assert [e["id"] for e in DB.tables["webhook_events"]] == [main._event_key(payload)]   # claim released
    monkeypatch.setattr(main, "_process_webhook", lambda p: calls.append(2) or {"status": "ok"})
    assert main._handle_webhook(p2) == {"status": "ok"} and calls[-1] == 2              # the retry runs


def _unlock_order(u, pid, quantity=1, order_id="ord1", created="2026-12-02T10:00:00Z"):
    custom = {"kind": "unlock", "product_id": pid, "unlock_sig": main._unlock_sig(u.id, pid),
              "user_id": u.id, "email": u.email, "sig": main._checkout_sig(u.id)}
    return tc._post({"meta": {"event_name": "order_created", "custom_data": custom},
                     "data": {"type": "orders", "id": order_id,
                              "attributes": {"status": "paid", "user_email": u.email, "created_at": created,
                                             "first_order_item": {"variant_id": 999, "quantity": quantity}}}})


def test_unlock_replay_never_unclaims_and_quantity_multiplies(monkeypatch):
    tc.on(monkeypatch)
    monkeypatch.setenv("UNLOCK_PACK_SIZE", "3")
    rows = tc.seed()
    u = DB.add_user("f", "free@example.com")
    assert _unlock_order(u, rows[4]["id"], quantity=2).status_code == 200
    ul = DB.tables["product_unlocks"]
    assert len(ul) == 6 and sorted(r["slot"] for r in ul) == list(range(6))
    assert client.post(f"/products/{rows[5]['id']}/unlock/claim", headers=H("f")).json()["success"]
    claimed = {r["slot"]: r["product_id"] for r in ul}
    # a replay with a NEW updated/created stamp is a new event key: it must still not reset claimed slots
    assert _unlock_order(u, rows[4]["id"], quantity=2, created="2026-12-02T11:00:00Z").status_code == 200
    assert {r["slot"]: r["product_id"] for r in DB.tables["product_unlocks"]} == claimed
    assert ("product_unlocks", "order_id,slot", True) in DB.upserts


def _sub(event, status, ends_at=None, updated="2026-12-01T00:00:00Z", u=None):
    attrs = {"status": status, "variant_id": 111, "user_email": u.email, "updated_at": updated}
    if ends_at is not None:
        attrs["ends_at"] = ends_at
    custom = {"user_id": u.id, "email": u.email, "sig": main._checkout_sig(u.id)}
    return tc._post({"meta": {"event_name": event, "custom_data": custom},
                     "data": {"type": "subscriptions", "id": "sub-1", "attributes": attrs}})


def test_cancelled_subscription_keeps_pro_only_until_ends_at():
    u = DB.add_user("t", "c@example.com")
    _sub("subscription_created", "active", u=u)
    assert ts.plans()["c@example.com"] == "pro"
    _sub("subscription_cancelled", "cancelled", ends_at="2099-01-01T00:00:00Z", updated="2026-12-02T00:00:00Z", u=u)
    assert ts.plans()["c@example.com"] == "pro"
    assert DB.tables["subscriptions"][0]["ends_at"] == "2099-01-01T00:00:00Z"
    _sub("subscription_updated", "cancelled", ends_at="2026-01-01T00:00:00Z", updated="2026-12-03T00:00:00Z", u=u)
    assert ts.plans()["c@example.com"] == "free"                       # ends_at passed, no expired event needed
    _sub("subscription_resumed", "active", updated="2026-12-04T00:00:00Z", u=u)
    assert ts.plans()["c@example.com"] == "pro" and DB.tables["subscriptions"][0]["ends_at"] is None


# ---------------------------------------------------------------- 8. CSV import, image-less row
def test_rehost_with_a_row_without_image_does_not_crash(monkeypatch):
    db = tia.FakeProd(columns={"tiktok_products": tia.PROD_PRODUCT_COLS}, v1_check=True)
    monkeypatch.setattr(tia.k, "create_client", lambda *a, **kw: db)
    monkeypatch.setenv("SUPABASE_URL", "https://stub.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "stub")
    monkeypatch.setattr(tia.k, "load_rows", lambda paths, log=print: [
        tia.fm_row("1000000000000000001"),                                          # no image at all
        tia.fm_row("1000000000000000002", **{"Product Image": "https://img.example/b.webp"})])
    rehosted = []
    monkeypatch.setattr(tia.k, "rehost_image", lambda sb, pid, url, log=print: rehosted.append(pid) or f"https://new/{pid}.jpg")
    out = tia.k.import_products(["x.xlsx"], rehost=True, log=lambda m: None)
    got = tia.products(db)
    assert out["products"] == 2 and rehosted == ["1000000000000000002"]
    assert got["1000000000000000002"]["image_storage_url"] == "https://new/1000000000000000002.jpg"


# ---------------------------------------------------------------- 9. autopilot
def test_autopilot_imports_and_uses_env_model(monkeypatch):
    sys.modules.pop("autopilot", None)
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    ap = importlib.import_module("autopilot")
    assert ap.GROQ_MODEL == "openai/gpt-oss-120b"
    body = ap.groq_payload("hi")
    assert body["model"] == "openai/gpt-oss-120b" and body["reasoning_effort"] == "low"
    monkeypatch.setenv("GROQ_MODEL", "some/other-model")
    ap = importlib.reload(ap)
    assert ap.GROQ_MODEL == "some/other-model" and "reasoning_effort" not in ap.groq_payload("hi")


# ---------------------------------------------------------------- 10. Apify run status / retry / deadline
def _apify_client(status_sequence, items=None, fail_first=0):
    state = {"polls": 0, "post_fail": fail_first, "dataset_reads": 0}

    def handler(request):
        p = request.url.path
        if p.endswith("/runs") and request.method == "POST":
            if state["post_fail"]:
                state["post_fail"] -= 1
                return httpx.Response(503, text="busy")
            return httpx.Response(201, json={"data": {"id": "r1", "status": "RUNNING", "defaultDatasetId": "d1"}})
        if "/actor-runs/" in p and p.endswith("/abort"):
            return httpx.Response(200, json={"data": {}})
        if "/actor-runs/" in p:
            st = status_sequence[min(state["polls"], len(status_sequence) - 1)]
            state["polls"] += 1
            return httpx.Response(200, json={"data": {"id": "r1", "status": st, "defaultDatasetId": "d1"}})
        if "/datasets/" in p:
            state["dataset_reads"] += 1
            return httpx.Response(200, json=items or [])
        raise AssertionError(p)
    return httpx.Client(transport=httpx.MockTransport(handler)), state


def test_run_actor_checks_status_and_retries():
    c, st = _apify_client(["RUNNING", "SUCCEEDED"], items=tc.ACTOR_ITEMS, fail_first=2)
    out = fpc.run_actor("tok", ["1001"], 10, 1.0, log=lambda *a: None, client=c, sleep=lambda s: None)
    assert out["run"]["status"] == "SUCCEEDED" and len(out["items"]) == len(tc.ACTOR_ITEMS)
    c, st = _apify_client(["ABORTED"])
    out = fpc.run_actor("tok", ["1001"], 10, 1.0, log=lambda *a: None, client=c, sleep=lambda s: None)
    assert out["run"]["status"] == "ABORTED" and out["items"] == [] and st["dataset_reads"] == 0


def test_run_actor_deadline_aborts():
    c, st = _apify_client(["RUNNING"])
    out = fpc.run_actor("tok", ["1001"], 10, 1.0, log=lambda *a: None, client=c, sleep=lambda s: None,
                        deadline_minutes=0.0005)
    assert out["run"]["status"] == "TIMED-OUT" and out["items"] == [] and st["dataset_reads"] == 0


def test_main_never_writes_a_failed_run(monkeypatch, tmp_path):
    monkeypatch.setenv("APIFY_TOKEN", "tok")
    writes = []
    monkeypatch.setattr(fpc, "write_db", lambda *a, **k: writes.append(1))
    monkeypatch.setattr(fpc, "sb_client", lambda: object())
    for status in ("ABORTED", "TIMED-OUT", "FAILED"):
        monkeypatch.setattr(fpc, "run_actor", lambda *a, status=status, **k: {
            "run": {"id": "r", "status": status}, "input_product_ids": ["1001"], "items": tc.ACTOR_ITEMS})
        assert fpc.main(["--product-ids", "1001", "--write", "--out", str(tmp_path / status)]) == 2
    assert writes == []
    monkeypatch.setattr(fpc, "run_actor", lambda *a, **k: {
        "run": {"id": "r", "status": "SUCCEEDED"}, "input_product_ids": ["1001"], "items": tc.ACTOR_ITEMS})
    assert fpc.main(["--product-ids", "1001", "--write", "--out", str(tmp_path / "ok")]) == 0 and writes == [1]

    def unreachable(*a, **k):
        raise fpc.ApifyError("gave up")
    monkeypatch.setattr(fpc, "run_actor", unreachable)
    assert fpc.main(["--product-ids", "1001", "--write", "--out", str(tmp_path / "x")]) == 3


def test_write_db_is_bulk(monkeypatch):
    DB.tables["creators"] = [{"tiktok_handle": "bob", "followers": 777, "contact_email": None}]
    rows = fpc.top_per_product(fpc.creator_rows(tc.ACTOR_ITEMS, wanted={"1001"}), 10)
    calls = []
    real_table = main.supabase.table

    def spy(name):
        q = real_table(name)
        real_upsert, real_update = q.upsert, q.update
        q.upsert = lambda rows, **k: calls.append(("upsert", name, len(rows) if isinstance(rows, list) else 1)) or real_upsert(rows, **k)
        q.update = lambda vals: calls.append(("update", name)) or real_update(vals)
        return q
    monkeypatch.setattr(main.supabase, "table", spy)
    out = fpc.write_db(main.supabase, rows, "2026-12-03T00:00:00Z", log=lambda *a: None)
    assert out == {"new_creators": 2, "updated_creators": 1, "product_creators": 3}
    assert not any(c[0] == "update" for c in calls)                          # no per-row updates
    key_sets = 3                    # alice (with email), nomail (no email), bob (fill-nulls only)
    assert sum(1 for c in calls if c[1] == "creators") <= key_sets           # one bulk upsert per key set
    bob = next(c for c in DB.tables["creators"] if c["tiktok_handle"] == "bob")
    assert bob["followers"] == 777 and bob["contact_email"] == "bob@agency.co"


# ---------------------------------------------------------------- 11. Groq -> OpenAI fallback
class _FakeGroq:
    def __init__(self, status, body=None):
        self.status, self.body, self.sent = status, body or {}, []

    def __call__(self, *a, **k):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, headers=None, json=None):
        self.sent.append(json)
        return httpx.Response(self.status, json=self.body, request=httpx.Request("POST", url))


def _openai(content='{"title": "from openai"}'):
    from types import SimpleNamespace as N

    class O:
        class chat:
            class completions:
                @staticmethod
                def create(**k):
                    return N(choices=[N(message=N(content=content))])
    return O


def test_listing_uses_groq_text_model_then_falls_back(monkeypatch):
    DB.add_user("p", "pro@example.com", plan="pro")
    monkeypatch.setattr(main, "GROQ_API_KEY", "g")
    ok = _FakeGroq(200, {"choices": [{"message": {"content": '{"title": "from groq"}'}}]})
    monkeypatch.setattr(main.httpx, "Client", ok)
    monkeypatch.setattr(main, "openai_sync_client", None)
    body = {"product_name": "Heated blanket", "price": 30}
    assert client.post("/generate-listing", json=body, headers=H("p")).json() == {"title": "from groq"}
    sent = ok.sent[0]
    assert sent["model"] == "openai/gpt-oss-120b" and sent["response_format"] == {"type": "json_object"}
    assert all(isinstance(m["content"], str) for m in sent["messages"])     # text only
    monkeypatch.setattr(main.httpx, "Client", _FakeGroq(503, {"error": "down"}))
    monkeypatch.setattr(main, "openai_sync_client", _openai())
    assert client.post("/generate-listing", json=body, headers=H("p")).json() == {"title": "from openai"}
    monkeypatch.setattr(main.httpx, "Client", _FakeGroq(400, {"error": "model_decommissioned"}))
    monkeypatch.setattr(main, "openai_sync_client", None)
    r = client.post("/generate-listing", json=body, headers=H("p"))
    assert r.status_code == 502 and "groq" not in r.text.lower()


def test_blog_route_falls_back_or_502(monkeypatch):
    monkeypatch.setattr(main, "ENABLE_LEGACY_ENDPOINTS", True)
    monkeypatch.setattr(main, "ADMIN_SECRET", "adm")
    monkeypatch.setattr(main, "GROQ_API_KEY", "g")
    hdr = {"X-Admin-Secret": "adm"}
    monkeypatch.setattr(main.httpx, "Client", _FakeGroq(500))
    monkeypatch.setattr(main, "openai_sync_client", _openai("# Post"))
    r = client.post("/generate-blog-post", json={"prompt": "write"}, headers=hdr)
    assert r.status_code == 200 and r.json()["content"] == "# Post" and r.json()["provider"] == "openai"
    assert r.json()["choices"][0]["message"]["content"] == "# Post"
    monkeypatch.setattr(main, "openai_sync_client", None)
    assert client.post("/generate-blog-post", json={"prompt": "write"}, headers=hdr).status_code == 502
