"""
Journey tracking + admin endpoints.
Wire in main.py (after `supabase` and `verify_api_key` exist):

    from journey import build_router, log_event
    app.include_router(build_router(supabase, verify_api_key))

Env var needed on Render: ADMIN_KEY (long random string, never put it in the frontend bundle).
"""
import hmac
import json
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel

logger = logging.getLogger("tikprofitpro.journey")

# (label, event name). Order = funnel order.
STEPS = [
    ("Visited",           "page_view"),
    ("Signed up",         "signup"),
    ("Viewed a product",  "product_view"),
    ("Searched suppliers", "supplier_search"),
    ("Hit credit limit",  "credits_exhausted"),
    ("Clicked upgrade",   "upgrade_click"),
    ("Started checkout",  "checkout_start"),
    ("Paid",              "payment_success"),
]
EXTRA_EVENTS = {"login", "profit_calc", "checkout_failed"}
ALLOWED = {e for _, e in STEPS} | EXTRA_EVENTS
MAX_ROWS = 20000
# Written only by the server (webhook / checkout routes via log_event). A client sending them is refused,
# so nobody can fake payments or checkouts in the funnel.
SERVER_ONLY_EVENTS = {"payment_success", "payment_test"}
SERVER_ONLY_PREFIXES = ("checkout_",)
MAX_PROPS_BYTES = 2048
TRACK_LIMIT = os.getenv("RATE_LIMIT_TRACK", "120/minute")


# ── traffic source naming ────────────────────────────────────────────────────
# Raw first-touch sources arrive as hostnames (l.instagram.com), app ids (com.linkedin.android),
# or utm_source values (li, fb, linkedin). Fold them into one name per platform.
_DOMAINS = {
    "linkedin": ["linkedin.com", "lnkd.in"],
    "facebook": ["facebook.com", "fb.com", "fb.me", "messenger.com"],
    "instagram": ["instagram.com"],
    "tiktok": ["tiktok.com"],
    "x": ["twitter.com", "x.com", "t.co"],
    "reddit": ["reddit.com", "redd.it"],
    "youtube": ["youtube.com", "youtu.be"],
    "discord": ["discord.com", "discordapp.com", "discord.gg"],
    "whatsapp": ["whatsapp.com", "wa.me"],
    "pinterest": ["pinterest.com", "pin.it"],
    "telegram": ["t.me", "telegram.org"],
    "threads": ["threads.net"],
    "snapchat": ["snapchat.com"],
    "quora": ["quora.com"],
    "bing": ["bing.com"],
    "duckduckgo": ["duckduckgo.com"],
    "ecosia": ["ecosia.org"],
    "brave": ["search.brave.com"],
}
_APPS = {
    "com.linkedin.android": "linkedin", "com.facebook.katana": "facebook", "com.facebook.orca": "facebook",
    "com.instagram.android": "instagram", "com.zhiliaoapp.musically": "tiktok", "com.ss.android.ugc.trill": "tiktok",
    "com.reddit.frontpage": "reddit", "com.twitter.android": "x", "com.google.android.youtube": "youtube",
    "com.whatsapp": "whatsapp", "org.telegram.messenger": "telegram", "com.discord": "discord",
}
_ALIASES = {"li": "linkedin", "fb": "facebook", "meta": "facebook", "ig": "instagram", "tt": "tiktok",
            "tw": "x", "twitter": "x", "yt": "youtube"}
SOCIAL = {"linkedin", "facebook", "instagram", "tiktok", "x", "reddit", "youtube", "discord", "whatsapp",
          "pinterest", "telegram", "threads", "snapchat", "quora"}
SEARCH = {"google", "bing", "duckduckgo", "yahoo", "ecosia", "brave", "baidu", "yandex"}
PAID_MEDIUMS = {"cpc", "ppc", "paid", "paidsocial", "paid_social", "paid-social", "ads", "display"}


def normalize_source(raw) -> str:
    s = (str(raw or "")).strip().lower()
    if not s or s in ("(direct)", "direct", "(none)", "none"):
        return "direct"
    if s == "unknown":
        return "unknown"
    s = re.sub(r"^[a-z][a-z0-9+.-]*://", "", s).split("/")[0].split("?")[0]
    if s in _APPS:
        return _APPS[s]
    if s in _ALIASES:
        return _ALIASES[s]
    if s in SOCIAL or s in SEARCH:
        return s
    if "google" in s.split("."):                    # google.com, www.google.com.pk, google.co.uk
        return "google"
    if "yahoo" in s.split("."):
        return "yahoo"
    for name, domains in _DOMAINS.items():
        if any(s == d or s.endswith("." + d) for d in domains):
            return name
    return s


def channel_for(source: str, med=None) -> str:
    if (med or "").lower() in PAID_MEDIUMS:
        return "Paid"
    if source == "direct":
        return "Direct"
    if source == "unknown":
        return "Unknown"
    if source in SOCIAL:
        return "Social"
    if source in SEARCH:
        return "Search"
    return "Referral"


def is_server_only(event: str) -> bool:
    e = (event or "").strip().lower()
    return e in SERVER_ONLY_EVENTS or e.startswith(SERVER_ONLY_PREFIXES)


class TrackIn(BaseModel):
    anon_id: str
    event: str
    user_email: Optional[str] = None     # ignored: the email comes only from the verified bearer token
    path: Optional[str] = None
    props: dict = {}


def log_event(supabase, event, user_email=None, anon_id="server", path=None, props=None):
    """Use from backend code, e.g. webhook -> log_event(supabase, 'payment_success', email)."""
    try:
        supabase.table("user_events").insert({
            "anon_id": anon_id, "user_email": user_email, "event": event,
            "path": path, "props": props or {},
        }).execute()
    except Exception as e:
        logger.warning("log_event failed: %s", type(e).__name__)


def _fetch_rows(supabase, since_iso):
    rows, start = [], 0
    while start < MAX_ROWS:
        res = (supabase.table("user_events")
               .select("created_at, anon_id, user_email, event, path, props")
               .gte("created_at", since_iso)
               .order("created_at", desc=False)
               .range(start, start + 999)
               .execute())
        batch = res.data or []
        rows.extend(batch)
        if len(batch) < 1000:
            break
        start += 1000
    return rows


def build_router(supabase, verify_api_key, limiter=None, user_from_request=None):
    """limiter: the app's slowapi Limiter (keyed by user id, else IP). user_from_request: returns the
    verified user (with .email) for the request's bearer token, or None."""
    r = APIRouter()

    def _track(request: Request, body: TrackIn, _=Depends(verify_api_key)):
        if is_server_only(body.event):
            raise HTTPException(status_code=400, detail="This event can only be recorded by the server")
        if body.event not in ALLOWED or not body.anon_id:
            return {"ok": False}
        try:
            size = len(json.dumps(body.props or {}, default=str).encode())
        except (TypeError, ValueError):
            size = MAX_PROPS_BYTES + 1
        if size > MAX_PROPS_BYTES:
            raise HTTPException(status_code=413, detail=f"props must be at most {MAX_PROPS_BYTES} bytes")
        user = user_from_request(request) if user_from_request else None
        email = (getattr(user, "email", None) or "").lower() or None     # never the request body
        log_event(supabase, body.event, email, body.anon_id[:64], (body.path or "")[:200], body.props)
        return {"ok": True}

    track = limiter.limit(TRACK_LIMIT)(_track) if limiter is not None else _track
    r.add_api_route("/track", track, methods=["POST"])

    @r.get("/admin/journey")
    def journey(days: int = 30, x_admin_key: str = Header(default="")):
        expected = os.getenv("ADMIN_KEY", "")
        if not expected or not hmac.compare_digest(x_admin_key, expected):
            raise HTTPException(status_code=403, detail="Forbidden")

        days = max(1, min(days, 180))
        since = datetime.now(timezone.utc) - timedelta(days=days)
        rows = _fetch_rows(supabase, since.isoformat())

        # Stitch anonymous visits to the email they later signed up with.
        anon_to_email = {}
        for row in rows:
            if row["user_email"]:
                anon_to_email[row["anon_id"]] = row["user_email"]
        for row in rows:
            row["actor"] = row["user_email"] or anon_to_email.get(row["anon_id"]) or row["anon_id"]

        step_index = {ev: i for i, (_, ev) in enumerate(STEPS)}

        # Funnel: distinct people per step.
        funnel_sets = {ev: set() for _, ev in STEPS}
        for row in rows:
            if row["event"] in funnel_sets:
                funnel_sets[row["event"]].add(row["actor"])
        funnel, prev = [], None
        for label, ev in STEPS:
            n = len(funnel_sets[ev])
            funnel.append({
                "label": label, "event": ev, "count": n,
                "pct_of_prev": None if prev in (None, 0) else round(n / prev * 100, 1),
            })
            prev = n

        # Conversion by acquisition source. Every event carries the visitor's first-touch source (props.src)
        # and medium (props.med); raw hostnames and utm values are folded into one name per platform.
        actor_touch = {}
        for row in rows:
            props = row.get("props") or {}
            if props.get("src") and row["actor"] not in actor_touch:
                name = normalize_source(props["src"])
                actor_touch[row["actor"]] = (name, channel_for(name, props.get("med")))
        src_counts, ch_counts = {}, {}
        for key, ev in (("visited", "page_view"), ("signed_up", "signup"), ("paid", "payment_success")):
            for actor in funnel_sets[ev]:
                source, channel = actor_touch.get(actor, ("unknown", "Unknown"))
                src_counts.setdefault((source, channel), {"visited": 0, "signed_up": 0, "paid": 0})[key] += 1
                ch_counts.setdefault(channel, {"visited": 0, "signed_up": 0, "paid": 0})[key] += 1
        by_source = [{"source": sname, "channel": ch, **v}
                     for (sname, ch), v in sorted(src_counts.items(), key=lambda kv: -kv[1]["visited"])][:20]
        by_channel = [{"channel": ch, **v} for ch, v in sorted(ch_counts.items(), key=lambda kv: -kv[1]["visited"])]

        # Daily visits and signups.
        daily = defaultdict(lambda: {"visits": set(), "signups": set()})
        for row in rows:
            day = row["created_at"][:10]
            if row["event"] == "page_view":
                daily[day]["visits"].add(row["actor"])
            elif row["event"] == "signup":
                daily[day]["signups"].add(row["actor"])
        daily_out = [{"day": d, "visits": len(v["visits"]), "signups": len(v["signups"])}
                     for d, v in sorted(daily.items())]

        # Per-user journey (known emails only).
        users = {}
        for row in rows:
            email = row["user_email"] or anon_to_email.get(row["anon_id"])
            if not email:
                continue
            u = users.setdefault(email, {"email": email, "first_seen": row["created_at"],
                                         "last_seen": row["created_at"], "events": 0,
                                         "furthest": -1, "last_event": row["event"]})
            u["last_seen"] = row["created_at"]
            u["last_event"] = row["event"]
            u["events"] += 1
            if row["event"] in step_index:
                u["furthest"] = max(u["furthest"], step_index[row["event"]])
        users_out = []
        for u in users.values():
            f = u.pop("furthest")
            u["furthest_step"] = STEPS[f][0] if f >= 0 else "Visited"
            u["paid"] = f == len(STEPS) - 1
            users_out.append(u)
        users_out.sort(key=lambda x: x["last_seen"], reverse=True)

        recent = [{"created_at": x["created_at"], "actor": x["actor"], "event": x["event"],
                   "path": x["path"], "props": x["props"]} for x in rows[-100:]][::-1]

        return {"days": days, "total_events": len(rows), "truncated": len(rows) >= MAX_ROWS,
                "funnel": funnel, "by_source": by_source, "by_channel": by_channel, "daily": daily_out, "users": users_out, "recent": recent}

    return r
