"""
GA4 + Google Search Console data for the admin journey dashboard.

Wire in main.py, at the very bottom, right after the journey router line:

    from traffic import build_traffic_router
    app.include_router(build_traffic_router(limiter=limiter))

requirements.txt: add one line    google-auth

Render environment variables:
    GOOGLE_SERVICE_ACCOUNT_JSON   the whole service-account key file, pasted as the value
    GA4_PROPERTY_ID               numeric property id (Admin > Property details), NOT the G-XXXX id
    GSC_SITE_URL                  exactly as in Search Console: sc-domain:tikprofitpro.shop
                                  or https://tikprofitpro.shop/  (URL-prefix property)
    ADMIN_KEY                     already set for /admin/journey
"""
import hmac
import json
import os
import threading
import time
from datetime import date, timedelta
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Header, HTTPException, Request

from journey import channel_for, normalize_source

SCOPES = [
    "https://www.googleapis.com/auth/analytics.readonly",
    "https://www.googleapis.com/auth/webmasters.readonly",
]
CACHE_SECONDS = 900          # 15 minutes: keeps Google quotas safe and the page fast
_cache = {}                  # days -> (timestamp, payload)
_cache_lock = threading.Lock()
_creds = None
_creds_lock = threading.Lock()


def _check_admin(x_admin_key: str):
    expected = os.getenv("ADMIN_KEY", "")
    if not expected or not hmac.compare_digest(x_admin_key, expected):
        raise HTTPException(status_code=403, detail="Forbidden")


def _token() -> str:
    global _creds
    from google.auth.transport.requests import Request as GoogleRequest
    from google.oauth2 import service_account

    with _creds_lock:
        if _creds is None:
            raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
            if not raw:
                raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is not set")
            _creds = service_account.Credentials.from_service_account_info(json.loads(raw), scopes=SCOPES)
        if not _creds.valid:
            _creds.refresh(GoogleRequest())
        return _creds.token


def _google_error(r: httpx.Response) -> str:
    try:
        msg = r.json().get("error", {}).get("message") or r.text
    except Exception:
        msg = r.text
    return f"Google API {r.status_code}: {str(msg)[:300]}"


def _post(url: str, body: dict) -> dict:
    r = httpx.post(url, json=body, headers={"Authorization": f"Bearer {_token()}"}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(_google_error(r))
    return r.json()


# ── GA4 ──────────────────────────────────────────────────────────────────────

def _ga_rows(report: dict) -> list:
    out = []
    for row in report.get("rows") or []:
        out.append([d["value"] for d in row.get("dimensionValues", [])]
                   + [float(m["value"]) for m in row.get("metricValues", [])])
    return out


def _ga4(days: int) -> dict:
    prop = os.getenv("GA4_PROPERTY_ID", "").strip()
    if not prop:
        raise RuntimeError("GA4_PROPERTY_ID is not set")
    rng = [{"startDate": f"{days}daysAgo", "endDate": "today"}]
    by_sessions = [{"metric": {"metricName": "sessions"}, "desc": True}]
    body = {"requests": [
        {"dateRanges": rng, "dimensions": [{"name": "date"}],
         "metrics": [{"name": "activeUsers"}, {"name": "sessions"}, {"name": "newUsers"}, {"name": "engagementRate"}],
         "orderBys": [{"dimension": {"dimensionName": "date"}}], "metricAggregations": ["TOTAL"]},
        {"dateRanges": rng, "dimensions": [{"name": "sessionDefaultChannelGroup"}],
         "metrics": [{"name": "sessions"}, {"name": "engagementRate"}], "orderBys": by_sessions, "limit": 8},
        {"dateRanges": rng, "dimensions": [{"name": "landingPage"}],
         "metrics": [{"name": "sessions"}, {"name": "engagementRate"}, {"name": "newUsers"}],
         "orderBys": by_sessions, "limit": 10},
        {"dateRanges": rng, "dimensions": [{"name": "country"}],
         "metrics": [{"name": "sessions"}], "orderBys": by_sessions, "limit": 6},
        {"dateRanges": rng, "dimensions": [{"name": "sessionSource"}, {"name": "sessionMedium"}],
         "metrics": [{"name": "sessions"}, {"name": "engagementRate"}], "orderBys": by_sessions, "limit": 40},
    ]}
    data = _post(f"https://analyticsdata.googleapis.com/v1beta/properties/{prop}:batchRunReports", body)
    reports = data.get("reports") or []
    while len(reports) < 5:
        reports.append({})

    daily = [{"day": f"{r[0][:4]}-{r[0][4:6]}-{r[0][6:8]}", "users": int(r[1]), "sessions": int(r[2])}
             for r in _ga_rows(reports[0])]
    tot = ((reports[0].get("totals") or [{}])[0].get("metricValues")) or []
    totals = ({"users": int(float(tot[0]["value"])), "sessions": int(float(tot[1]["value"])),
               "new_users": int(float(tot[2]["value"])), "engagement_rate": round(float(tot[3]["value"]) * 100, 1)}
              if len(tot) >= 4 else {"users": 0, "sessions": 0, "new_users": 0, "engagement_rate": 0})
    channels = [{"channel": r[0], "sessions": int(r[1]), "engagement_rate": round(r[2] * 100, 1)}
                for r in _ga_rows(reports[1])]
    landing = [{"page": r[0], "sessions": int(r[1]), "engagement_rate": round(r[2] * 100, 1), "new_users": int(r[3])}
               for r in _ga_rows(reports[2])]
    countries = [{"country": r[0], "sessions": int(r[1])} for r in _ga_rows(reports[3])]
    # Fold raw GA4 sources (l.instagram.com, linkedin.com, t.co ...) into one row per platform.
    folded = {}
    for r in _ga_rows(reports[4]):                      # [source, medium, sessions, engagementRate]
        name = normalize_source(r[0])
        d = folded.setdefault((name, channel_for(name, r[1])), {"sessions": 0.0, "engaged": 0.0})
        d["sessions"] += r[2]
        d["engaged"] += r[3] * r[2]
    sources = sorted(
        [{"source": k[0], "channel": k[1], "sessions": int(v["sessions"]),
          "engagement_rate": round(v["engaged"] / v["sessions"] * 100, 1) if v["sessions"] else 0}
         for k, v in folded.items()], key=lambda x: -x["sessions"])[:12]
    return {"totals": totals, "daily": daily, "channels": channels, "landing": landing,
            "countries": countries, "sources": sources}


# ── Search Console ───────────────────────────────────────────────────────────

def _gsc(days: int) -> dict:
    site = os.getenv("GSC_SITE_URL", "").strip()
    if not site:
        raise RuntimeError("GSC_SITE_URL is not set")
    end = date.today() - timedelta(days=2)               # Search Console data lags about 2 days
    start = end - timedelta(days=days - 1)
    url = f"https://www.googleapis.com/webmasters/v3/sites/{quote(site, safe='')}/searchAnalytics/query"

    def query(dims, limit):
        body = {"startDate": start.isoformat(), "endDate": end.isoformat(), "rowLimit": limit}
        if dims:
            body["dimensions"] = dims
        return _post(url, body).get("rows") or []

    def clean(row, keyname):
        return {keyname: row["keys"][0], "clicks": int(row["clicks"]), "impressions": int(row["impressions"]),
                "ctr": round(row["ctr"] * 100, 1), "position": round(row["position"], 1)}

    total_rows = query([], 1)
    t = total_rows[0] if total_rows else {"clicks": 0, "impressions": 0, "ctr": 0, "position": 0}
    totals = {"clicks": int(t["clicks"]), "impressions": int(t["impressions"]),
              "ctr": round(t["ctr"] * 100, 1), "position": round(t["position"], 1)}

    daily = [{"day": r["keys"][0], "clicks": int(r["clicks"]), "impressions": int(r["impressions"])}
             for r in sorted(query(["date"], days + 5), key=lambda x: x["keys"][0])]

    all_queries = [clean(r, "query") for r in query(["query"], 250)]
    # Queries that already rank on page 2 with real impressions: the cheapest traffic to win.
    opportunities = sorted([q for q in all_queries if 8 <= q["position"] <= 20 and q["impressions"] >= 20],
                           key=lambda q: q["impressions"], reverse=True)[:10]
    pages = [clean(r, "page") for r in query(["page"], 10)]
    countries = [clean(r, "country") for r in query(["country"], 5)]

    return {"range": {"start": start.isoformat(), "end": end.isoformat()}, "totals": totals, "daily": daily,
            "queries": all_queries[:15], "opportunities": opportunities, "pages": pages, "countries": countries}


def _safe(fn, days: int) -> dict:
    try:
        return {"ok": True, **fn(days)}
    except Exception as e:                 # one failing source must not break the other
        return {"ok": False, "error": str(e)[:400]}


def build_traffic_router(limiter=None):
    """limiter: the app's slowapi Limiter (the same one passed to the journey router), or None."""
    r = APIRouter()

    def _traffic(request: Request, days: int = 28, refresh: int = 0, x_admin_key: str = Header(default="")):
        _check_admin(x_admin_key)
        days = max(7, min(days, 90))
        now = time.time()
        with _cache_lock:
            hit = _cache.get(days)
        if hit and not refresh and now - hit[0] < CACHE_SECONDS:
            return hit[1]
        out = {"days": days, "generated_at": int(now), "ga4": _safe(_ga4, days), "gsc": _safe(_gsc, days)}
        if out["ga4"]["ok"] or out["gsc"]["ok"]:      # never cache a double failure
            with _cache_lock:
                _cache[days] = (now, out)
        return out

    handler = limiter.limit(os.getenv("RATE_LIMIT_ADMIN_TRAFFIC", "20/minute"))(_traffic) if limiter is not None else _traffic
    r.add_api_route("/admin/traffic", handler, methods=["GET"])
    return r
