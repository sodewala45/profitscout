"""RomeoSEO webhook -> blog_posts drafts. Offline (fake Supabase)."""
from __future__ import annotations

import pytest

import test_security as ts  # noqa: F401
from test_security import DB, client, main

SECRET = "s3cret-test-value"
BODY = " ".join(["TikTok Shop sellers need clear numbers before they launch a product."] * 12)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    DB.reset()
    main.limiter.reset()
    monkeypatch.setenv("ROMEO_WEBHOOK_SECRET", SECRET)
    yield


def post(payload, headers=None, params=None):
    h = {"Authorization": f"Bearer {SECRET}"} if headers is None else headers
    return client.post("/webhooks/romeoseo", json=payload, headers=h, params=params or {})


def html_article(**kw):
    a = {"title": "TikTok Shop Return Rates Explained", "slug": "tiktok-shop-return-rates",
         "content": f"<h1>TikTok Shop Return Rates Explained</h1><p>{BODY}</p>"
                    f"<h2>Why it matters</h2><p>Text with <img src='https://cdn.x.com/a.webp' alt='chart'> inline.</p>"
                    "<ul><li>One</li><li>Two</li></ul><script>alert(1)</script>",
         "meta_description": "What TikTok Shop return rates look like.",
         "main_image_url": "https://cdn.x.com/cover.webp", "keyword": "tiktok shop return rate"}
    a.update(kw)
    return {"event": "article.published", "article": a}


def test_off_without_secret(monkeypatch):
    monkeypatch.delenv("ROMEO_WEBHOOK_SECRET")
    assert post(html_article()).status_code == 503


def test_rejects_bad_secret():
    assert post(html_article(), headers={"Authorization": "Bearer nope"}).status_code == 401
    assert post(html_article(), headers={}).status_code == 401


def test_saves_html_as_markdown_draft():
    r = post(html_article())
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "draft" and j["slug"] == "tiktok-shop-return-rates" and j["action"] == "created"
    row = DB.tables["blog_posts"][0]
    assert row["status"] == "draft" and row["source"] == "romeoseo"
    md = row["content_markdown"]
    assert not md.startswith("# ") and "## Why it matters" in md
    assert "\n![chart](https://cdn.x.com/a.webp)\n" in md
    assert "- One" in md and "<script" not in md and "alert(1)" not in md
    assert row["feature_image"] == "https://cdn.x.com/cover.webp"
    assert row["target_keyword"] == "tiktok shop return rate"
    assert row["word_count"] > 100


def test_other_auth_styles_and_flat_markdown():
    p = {"title": "Flat Post", "markdown": f"## Intro\n\n{BODY}"}
    assert post(p, headers={"X-Webhook-Secret": SECRET}).status_code == 200
    assert post({**p, "title": "Flat Two"}, headers={}, params={"key": SECRET}).status_code == 200
    slugs = sorted(r["slug"] for r in DB.tables["blog_posts"])
    assert slugs == ["flat-post", "flat-two"]


def test_test_ping_saves_nothing():
    r = post({"event": "article.test", "article": {"title": "x"}})
    assert r.status_code == 200 and r.json()["saved"] is False
    assert not DB.tables.get("blog_posts")


def test_never_overwrites_published_post():
    DB.tables["blog_posts"] = [{"slug": "tiktok-shop-return-rates", "title": "Live", "status": "published",
                                "source": "manual", "content_markdown": "live"}]
    r = post(html_article())
    assert r.json()["slug"] == "tiktok-shop-return-rates-2"
    assert DB.tables["blog_posts"][0]["content_markdown"] == "live"


def test_updates_own_draft():
    post(html_article())
    r = post(html_article(title="New Title"))
    assert r.json()["action"] == "updated"
    assert len(DB.tables["blog_posts"]) == 1 and DB.tables["blog_posts"][0]["title"] == "New Title"


def test_rejects_short_or_empty():
    assert post({"title": "x", "content": "<p>too short</p>"}).status_code == 422
    assert post({"content": f"<p>{BODY}</p>"}).status_code == 422
