"""
RomeoSEO (or any AI writer) -> blog_posts, as DRAFTS only.

    POST /webhooks/romeoseo

RomeoSEO's "send to your own code" option posts each finished article as JSON to a URL. Its exact
field names are not published, so this receiver accepts the common shapes AI-writer webhooks use:
the article at the top level or under "article" / "post" / "data" / "page", with the body as HTML
or Markdown under any of the usual names (content, html, content_html, body_html, markdown, body...).

Auth: set ROMEO_WEBHOOK_SECRET on Render. The sender must send it as one of
    Authorization: Bearer <secret>   |   X-Webhook-Secret: <secret>   |   X-Api-Key: <secret>
    or ?key=<secret> on the URL (for tools that only take a URL).
With no ROMEO_WEBHOOK_SECRET set the endpoint answers 503 (switched off).

Safety:
  * Every article is saved with status 'draft' and source 'romeoseo'. Nothing goes live until the
    owner sets status = 'published' (and published_at) in Supabase, then redeploys the site.
  * A slug that already belongs to a published or hand-written post is never overwritten; the draft
    gets a new slug ending in -2, -3, ... instead. A RomeoSEO draft with the same slug is updated.
  * Test pings ("test": true, or an event name containing "test") store nothing and answer 200.
  * HTML is converted to the site's Markdown (the blog renderer escapes raw HTML), images are put
    on their own line, and a leading H1 that repeats the title is dropped (the page prints the title).
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import unicodedata
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request

logger = logging.getLogger("tikprofitpro.romeo_webhook")

MAX_BODY = 3_000_000  # bytes
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

CONTAINERS = ("article", "post", "data", "page", "content_item", "item", "payload")
TITLE_KEYS = ("title", "name", "headline", "h1")
SLUG_KEYS = ("slug", "url_slug", "handle", "permalink", "path")
HTML_KEYS = ("content_html", "html", "body_html", "contentHtml", "bodyHtml", "html_content", "htmlContent")
MD_KEYS = ("content_markdown", "markdown", "body_markdown", "contentMarkdown", "bodyMarkdown", "md")
ANY_BODY_KEYS = ("content", "body", "text", "article_body", "articleBody")
META_KEYS = ("meta_description", "metaDescription", "seo_description", "seoDescription", "description",
             "excerpt", "summary")
KEYWORD_KEYS = ("keyword", "target_keyword", "targetKeyword", "primary_keyword", "primaryKeyword",
                "focus_keyword", "focusKeyword", "main_keyword")
IMAGE_KEYS = ("feature_image", "featured_image", "featuredImage", "main_image_url", "mainImageUrl",
              "image_url", "imageUrl", "cover_image", "coverImage", "og_image", "image", "main_image",
              "thumbnail")


def _secret() -> str:
    return os.getenv("ROMEO_WEBHOOK_SECRET", "").strip()


def _given_secret(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    for h in ("x-webhook-secret", "x-api-key", "x-romeo-secret"):
        if request.headers.get(h):
            return request.headers[h].strip()
    return (request.query_params.get("key") or "").strip()


def _first(d: dict, keys) -> object:
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return None


def _text(v) -> str:
    if isinstance(v, dict):  # {"rendered": "..."} / {"url": ...} / {"html": ...}
        v = _first(v, ("rendered", "html", "markdown", "text", "value", "url", "src"))
    return v.strip() if isinstance(v, str) else ""


def find_article(payload: dict) -> dict:
    """The dict holding the article: the payload itself, or one nested container down."""
    for key in CONTAINERS:
        inner = payload.get(key)
        if isinstance(inner, dict) and (_first(inner, TITLE_KEYS) or _first(inner, HTML_KEYS + MD_KEYS + ANY_BODY_KEYS)):
            return inner
    return payload


def is_test(payload: dict, article: dict) -> bool:
    if payload.get("test") is True or article.get("test") is True:
        return True
    event = str(payload.get("event") or payload.get("type") or "").lower()
    return "test" in event or "ping" in event


def slugify(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = s.strip().lower().rstrip("/").split("/")[-1]
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:90].rstrip("-")


def looks_like_html(s: str) -> bool:
    return bool(re.search(r"<(p|h[1-6]|div|ul|ol|li|img|table|article|section|br|strong|a)\b", s, re.I))


def html_to_markdown(html: str) -> str:
    from bs4 import BeautifulSoup
    from markdownify import markdownify as md

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "iframe", "form", "button", "svg"]):
        tag.decompose()
    # <figure><img><figcaption> -> keep the image, use the caption as alt when alt is empty.
    for fig in soup.find_all("figure"):
        img = fig.find("img")
        cap = fig.find("figcaption")
        if img is not None and cap is not None and not img.get("alt"):
            img["alt"] = cap.get_text(" ", strip=True)
        if cap is not None:
            cap.decompose()
    for img in soup.find_all("img"):  # lazy-loaded images
        if not img.get("src") and img.get("data-src"):
            img["src"] = img["data-src"]
    out = md(str(soup), heading_style="ATX", bullets="-", strip=["span"])
    return out


def tidy_markdown(text: str, title: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    # Images on their own line (the site's renderer only turns a lone ![alt](url) line into a figure).
    text = re.sub(r"[ \t]*(!\[[^\]]*\]\([^)\s]+(?:\s+\"[^\"]*\")?\))[ \t]*", r"\n\n\1\n\n", text)
    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\s+\"[^\"]*\"\)", r"![\1](\2)", text)  # drop image titles
    # Linked images [![a](u)](link) -> plain image.
    text = re.sub(r"\[\s*(!\[[^\]]*\]\([^)]+\))\s*\]\([^)]+\)", r"\1", text)
    lines = [l.rstrip() for l in text.split("\n")]
    # Drop a leading H1 (the page already prints the title as its H1); demote any other H1 to H2.
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and re.match(r"^#\s+", lines[0]):
        lines.pop(0)
    lines = [re.sub(r"^#\s+", "## ", l) for l in lines]
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return out + "\n" if out else ""


def word_count(md: str) -> int:
    plain = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", md)
    plain = re.sub(r"\]\([^)]*\)", " ", plain)
    return len(re.findall(r"[A-Za-z0-9][A-Za-z0-9'’-]*", plain))


def clean_image(url: str) -> str | None:
    u = (url or "").strip()
    if re.match(r"^https://[^\s\"'<>]+$", u, re.I) or (u.startswith("/") and not u.startswith("//")):
        return u[:1000]
    return None


def parse_article(payload: dict) -> dict:
    """Map any common webhook shape to blog_posts columns. Raises ValueError when unusable."""
    art = find_article(payload)
    title = _text(_first(art, TITLE_KEYS)) or _text(_first(payload, TITLE_KEYS))
    title = re.sub(r"<[^>]+>", "", title).strip()
    if not title:
        raise ValueError("no title")

    html = _text(_first(art, HTML_KEYS))
    mdown = _text(_first(art, MD_KEYS))
    anybody = _text(_first(art, ANY_BODY_KEYS))
    fmt = str(art.get("format") or payload.get("format") or "").lower()
    if mdown:
        body_md = mdown
    elif html:
        body_md = html_to_markdown(html)
    elif anybody:
        body_md = html_to_markdown(anybody) if (fmt == "html" or (fmt != "markdown" and looks_like_html(anybody))) else anybody
    else:
        raise ValueError("no article body")
    body_md = tidy_markdown(body_md, title)
    if word_count(body_md) < 50:
        raise ValueError("article body too short")

    raw_slug = _text(_first(art, SLUG_KEYS)) or title
    slug = slugify(raw_slug) or slugify(title)
    if not SLUG_RE.match(slug or ""):
        raise ValueError("could not make a slug")

    seo = art.get("seo") if isinstance(art.get("seo"), dict) else {}
    meta = _text(_first(seo, META_KEYS)) or _text(_first(art, META_KEYS))
    meta = re.sub(r"<[^>]+>", "", meta).strip()[:300] or None
    keyword = _text(_first(seo, KEYWORD_KEYS)) or _text(_first(art, KEYWORD_KEYS))
    if not keyword and isinstance(art.get("keywords"), list) and art["keywords"]:
        keyword = _text(art["keywords"][0])
    image = _first(art, IMAGE_KEYS) or _first(payload, ("main_image", "featured_image", "image"))
    image = clean_image(_text(image))

    return {
        "slug": slug,
        "title": title[:200],
        "meta_description": meta,
        "target_keyword": (keyword or "")[:120] or None,
        "content_markdown": body_md,
        "feature_image": image,
        "word_count": word_count(body_md),
    }


def build_romeo_router(supabase, limiter=None, key_func=None) -> APIRouter:
    r = APIRouter()

    async def romeoseo_webhook(request: Request):
        secret = _secret()
        if not secret:
            raise HTTPException(status_code=503, detail="Webhook is switched off (ROMEO_WEBHOOK_SECRET not set)")
        if not hmac.compare_digest(_given_secret(request).encode(), secret.encode()):
            raise HTTPException(status_code=401, detail="Wrong or missing webhook secret")

        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise HTTPException(status_code=413, detail="Article too large")
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HTTPException(status_code=400, detail="Body must be JSON")
        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            payload = payload[0]
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Body must be a JSON object")

        art = find_article(payload)
        logger.info("romeoseo webhook: top keys=%s article keys=%s", sorted(payload)[:30], sorted(art)[:40])
        if is_test(payload, art):
            return {"ok": True, "test": True, "saved": False}

        try:
            row = parse_article(payload)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=f"Could not read the article: {e}")

        now = datetime.now(timezone.utc).isoformat()
        base = row["slug"]
        try:
            slug, action = base, "created"
            for n in range(1, 30):
                slug = base if n == 1 else f"{base[:85]}-{n}"
                found = (supabase.table("blog_posts").select("id,slug,status,source")
                         .eq("slug", slug).limit(1).execute().data or [])
                if not found:
                    action = "created"
                    break
                ex = found[0]
                if ex.get("source") == "romeoseo" and ex.get("status") == "draft":
                    action = "updated"
                    break
            else:
                raise HTTPException(status_code=409, detail="Too many posts with this slug")

            row = {**row, "slug": slug, "status": "draft", "source": "romeoseo", "updated_at": now}
            if action == "updated":
                supabase.table("blog_posts").update(row).eq("slug", slug).execute()
            else:
                supabase.table("blog_posts").insert({**row, "faq_json": []}).execute()
        except HTTPException:
            raise
        except Exception:
            logger.exception("romeoseo webhook: saving draft %s failed", base)
            raise HTTPException(status_code=503, detail="Could not save the draft right now")

        logger.info("romeoseo webhook: %s draft %s (%d words)", action, slug, row["word_count"])
        return {"ok": True, "saved": True, "action": action, "status": "draft", "slug": slug,
                "words": row["word_count"],
                "url_after_publish": f"https://tikprofitpro.shop/blog/{slug}/"}

    if limiter is not None:
        kw = {"key_func": key_func} if key_func else {}
        romeoseo_webhook = limiter.limit("60/hour", **kw)(romeoseo_webhook)

    r.add_api_route("/webhooks/romeoseo", romeoseo_webhook, methods=["POST"], include_in_schema=False)
    return r
