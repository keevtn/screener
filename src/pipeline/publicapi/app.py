"""GET-only FastAPI app over the Atlas read model.

Same paths and response shapes as pipeline.api for everything the public site uses.
Not carried over: every write, LLM runs, the live trader, intraday candles and push
streams. They need a live process, or credentials a public server must not hold.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from pymongo import MongoClient
from pymongo.errors import PyMongoError

log = logging.getLogger("pipeline.publicapi")

# Data changes when the scheduled job publishes, so a few minutes at the edge costs no
# real freshness and keeps nearly all traffic off this instance.
CACHE_CONTROL = "public, max-age=60, s-maxage=300, stale-while-revalidate=3600"
VIEW_TTL_S = 60.0
_NEWS_FIELDS = {"p": 0, "day": 0, "source_class": 0, "members": 0, "materiality": 0, "called_at": 0}
_UNIVERSE_SORTS = {
    "market_cap", "price", "change_pct", "avg_volume", "short_float", "inst_own", "beta", "ticker",
}  # fmt: skip


def _news_item(d: dict[str, Any]) -> dict[str, Any]:
    score = d.get("finbert")
    return {
        "id": d["_id"],
        "published_at": d["published_at"],
        "source": d["source"],
        "source_type": d["source_type"],
        "title": d["title"],
        "url": d["url"],
        "tickers": d.get("tickers", []),
        "sentiment": {"score": score} if score is not None else None,
        "catalyst_type": d.get("catalyst_type"),
        "high_alert": d.get("high_alert", False),
    }


def _date_label(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.strftime('%a %b')} {d.day}"


def _connect() -> Any:
    uri = os.environ.get("MONGODB_URI")
    if not uri:
        raise RuntimeError("MONGODB_URI is not set")
    client = MongoClient(uri, serverSelectionTimeoutMS=10_000, maxPoolSize=10)
    return client[os.environ.get("MONGODB_DB") or "screener"]


def create_app(db: Any = None) -> FastAPI:
    db = db if db is not None else _connect()
    app = FastAPI(
        title="Financial News Screener (public)", docs_url=None, redoc_url=None, openapi_url=None
    )

    @app.middleware("http")
    async def _headers(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        ok = response.status_code in (200, 304)
        response.headers.setdefault("cache-control", CACHE_CONTROL if ok else "no-store")
        return response

    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
    origins = [o.strip() for o in os.environ.get("API_CORS_ORIGINS", "*").split(",") if o.strip()]
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET"])

    @app.exception_handler(PyMongoError)
    async def _db_down(_: Request, exc: PyMongoError) -> JSONResponse:
        log.error("database error: %r", exc)  # detail stays in the log: it names hosts
        return JSONResponse(
            {"detail": "database unavailable"}, 503, headers={"cache-control": "no-store"}
        )

    cache: dict[str, tuple[float, bytes | None]] = {}

    def view_bytes(key: str) -> bytes:
        hit = cache.get(key)
        if hit is None or time.monotonic() - hit[0] > VIEW_TTL_S:
            doc = db["views"].find_one({"_id": key})
            if len(cache) > 64:  # keys come from query strings; stay bounded
                cache.clear()
            hit = cache[key] = (time.monotonic(), bytes(doc["gz"]) if doc else None)
        if hit[1] is None:
            raise HTTPException(404, "not published")
        return hit[1]

    def view(key: str) -> Any:
        return json.loads(gzip.decompress(view_bytes(key)))

    def send(request: Request, key: str) -> Response:
        """Serve a stored view as is; it is already gzipped JSON."""
        body = view_bytes(key)
        headers = {"vary": "Accept-Encoding"}
        if "gzip" in request.headers.get("accept-encoding", ""):
            headers["content-encoding"] = "gzip"
        else:
            body = gzip.decompress(body)
        return Response(body, media_type="application/json", headers=headers)

    def sliced(key: str, field: str, limit: int) -> dict[str, Any]:
        body = view(key)
        body[field] = body[field][:limit]
        body["count"] = len(body[field])
        return body

    # --- status ----------------------------------------------------------------
    @app.get("/healthz")
    def healthz() -> dict[str, bool]:
        """Liveness only; must not depend on the database."""
        return {"ok": True}

    @app.get("/health")
    def health() -> dict[str, Any]:
        now = datetime.now(UTC)
        status = db["meta"].find_one({"_id": "status"}, {"_id": 0}) or {}
        last = status.get("last_ingested_at")
        age = (now - datetime.fromisoformat(last)).total_seconds() if last else None
        return {"now": now.isoformat(), "staleness_seconds": age, **status}

    # --- stored views ------------------------------------------------------------
    for path in (
        "/buzz/latest", "/metrics", "/presets", "/universe/facets", "/config/current",
        "/config/versions", "/agents/proposals", "/agents/spend",
    ):  # fmt: skip
        app.add_api_route(path, _bind(send, path), methods=["GET"])

    @app.get("/config/versions/{version}")
    def config_version(version: str, request: Request) -> Response:
        return send(request, f"/config/versions/{version}")

    @app.get("/screener/rows")
    def screener_rows(request: Request, hours: int = 48) -> Response:
        return send(request, f"/screener/rows?hours={hours}")

    @app.get("/catalysts/fired")
    def fired(
        limit: int = Query(50, ge=1, le=500),
        window_days: int = 7,
        order: str = Query("rank", pattern="^(recent|rank)$"),
    ) -> dict[str, Any]:
        return sliced(f"/catalysts/fired?window_days={window_days}&order={order}", "items", limit)

    @app.get("/catalysts/scheduled")
    def scheduled(limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
        return sliced("/catalysts/scheduled", "items", limit)

    @app.get("/catalysts/premarket")
    def premarket(request: Request, live: int = Query(0, ge=0, le=1)) -> Response:
        return send(request, "/catalysts/premarket" + ("?live=1" if live else ""))

    @app.get("/extended/movers")
    def movers(
        day: date | None = Query(None, alias="date"), limit: int = Query(50, ge=1, le=200)
    ) -> Any:
        return sliced("/extended/movers" + (f"?date={day}" if day else ""), "movers", limit)

    # --- news --------------------------------------------------------------------
    @app.get("/api/news")
    def news(
        limit: int = Query(200, ge=1, le=1000),
        source_type: str | None = Query(None, pattern="^(rss|sec|fda|social|structured)$"),
        ticker: str | None = None,
    ) -> dict[str, Any]:
        q: dict[str, Any] = {}
        if source_type in ("social", "structured"):
            q["source_class"] = source_type
        elif source_type:
            q["source_type"] = source_type
        if ticker:
            q["tickers"] = ticker.upper()
        items = [_news_item(d) for d in db["news"].find(q, _NEWS_FIELDS).sort("p", -1).limit(limit)]
        return {"count": len(items), "limit": limit, "items": items}

    @app.get("/news/dates")
    def news_dates() -> dict[str, Any]:
        days = sorted(db["news"].distinct("day"), reverse=True)
        return {"count": len(days), "dates": [{"date": d, "label": _date_label(d)} for d in days]}

    @app.get("/news/archive")
    def news_archive(
        day: date = Query(alias="date"),
        lane: str | None = Query(None, pattern="^(structured|social)$"),
        ticker: str | None = None,
        source: str | None = None,
        q: str | None = Query(None, max_length=100),
        limit: int = Query(300, ge=1, le=1000),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        cond: dict[str, Any] = {"day": day.isoformat()}
        if lane:
            cond["source_class"] = lane
        if source:
            cond["source"] = source
        if ticker:
            cond["tickers"] = ticker.upper()
        if q:
            cond["title"] = {"$regex": re.escape(q), "$options": "i"}
        rows = db["news"].find(cond, _NEWS_FIELDS).sort("p", -1).skip(offset).limit(limit)
        return {
            "date": day.isoformat(),
            "lane": lane,
            "count": db["news"].count_documents(cond),
            "limit": limit,
            "offset": offset,
            "items": [_news_item(d) for d in rows],
        }

    # --- ledger --------------------------------------------------------------------
    @app.get("/predictions")
    def predictions(
        ticker: str | None = None,
        config_version: str | None = None,
        status: str | None = None,
        outcome: str | None = None,
        source_class: str | None = Query(None, pattern="^(structured|social|mixed)$"),
        kind: str | None = Query(None, pattern="^(real|baseline)$"),
        limit: int = Query(50, ge=1, le=1000),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        given = {
            "ticker": ticker,
            "config_version": config_version,
            "status": status,
            "outcome": outcome,
            "source_class": source_class,
        }
        q: dict[str, Any] = {k: v for k, v in given.items() if v}
        if kind:
            q["is_baseline"] = kind == "baseline"
        rows = db["predictions"].find(q, {"i": 0}).sort("i", -1).skip(offset).limit(limit)
        items = [{"prediction_id": d.pop("_id"), **d, "evidence": {}} for d in rows]
        return {"count": db["predictions"].count_documents(q), "items": items}

    # --- universe + per-ticker ---------------------------------------------------------
    def split(tickers: str, cap: int = 500) -> list[str]:
        return [t.strip().upper() for t in tickers.split(",") if t.strip()][:cap]

    @app.get("/universe/screen")
    def universe_screen(
        q: str | None = Query(None, max_length=100),
        sector: str | None = None,
        industry: str | None = None,
        mcap_min: float | None = None,
        mcap_max: float | None = None,
        price_min: float | None = None,
        price_max: float | None = None,
        avgvol_min: float | None = None,
        short_min: float | None = None,
        short_max: float | None = None,
        inst_min: float | None = None,
        insider_min: float | None = None,
        beta_min: float | None = None,
        beta_max: float | None = None,
        change_min: float | None = None,
        change_max: float | None = None,
        has_signal: bool = False,
        earnings_within: int | None = Query(None, ge=0, le=3650),
        sort: str = "market_cap",
        order: str = "desc",
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        cond: dict[str, Any] = {"uni": {"$exists": True}}
        needle = (q or "").strip()
        if needle:
            cond["$or"] = [
                {"_id": {"$regex": "^" + re.escape(needle.upper())}},
                {"name": {"$regex": re.escape(needle), "$options": "i"}},
            ]
        if sector:
            cond["uni.sector"] = sector
        if industry:
            cond["uni.industry"] = industry
        ranges = {
            "market_cap": (mcap_min, mcap_max),
            "price": (price_min, price_max),
            "avg_volume": (avgvol_min, None),
            "short_float": (short_min, short_max),
            "inst_own": (inst_min, None),
            "insider_own": (insider_min, None),
            "beta": (beta_min, beta_max),
            "change_pct": (change_min, change_max),
        }
        for field, (lo, hi) in ranges.items():
            bounds = {op: v for op, v in (("$gte", lo), ("$lte", hi)) if v is not None}
            if bounds:
                cond[f"uni.{field}"] = bounds
        if has_signal:
            cond["uni.signal"] = {"$ne": None}
        if earnings_within is not None:
            today = datetime.now(UTC).date()
            cond["next_event"] = {"$lte": (today + timedelta(days=earnings_within)).isoformat()}
        coll = db["tickers"]
        total = coll.count_documents(cond)
        field = sort if sort in _UNIVERSE_SORTS else "market_cap"
        by = [("_id" if field == "ticker" else f"uni.{field}", -1 if order == "desc" else 1)]
        if field != "ticker":
            by.append(("_id", 1))
        # An exact symbol match leads whatever the sort is.
        exact = coll.find_one({**cond, "_id": needle.upper()}) if needle else None
        rows: list[dict[str, Any]] = []
        skip, take = offset, limit
        if exact is not None:
            cond = {"$and": [cond, {"_id": {"$ne": exact["_id"]}}]}
            if offset == 0:
                rows, take = [exact], limit - 1
            else:
                skip = offset - 1
        if take:
            rows += list(coll.find(cond, {"uni": 1}).sort(by).skip(skip).limit(take))
        return {"count": total, "limit": limit, "offset": offset, "items": [d["uni"] for d in rows]}

    @app.get("/screener/stats")
    def screener_stats(tickers: str) -> dict[str, Any]:
        rows = db["tickers"].find({"_id": {"$in": split(tickers)}}, {"stats": 1})
        stats = {d["_id"]: d["stats"] for d in rows if d.get("stats")}
        return {"count": len(stats), "stats": stats}

    @app.get("/marketdata/prices")
    def prices(request: Request, tickers: str) -> Any:
        if tickers == "*":  # one shared, cacheable response for the screener
            return send(request, "/marketdata/prices")
        rows = db["tickers"].find({"_id": {"$in": split(tickers)}}, {"quote": 1})
        out = {d["_id"]: d["quote"] for d in rows if d.get("quote")}
        return {"count": len(out), "prices": out}

    @app.get("/fundamentals")
    def fundamentals(tickers: str) -> dict[str, Any]:
        keys = ("name", "sector", "industry", "market_cap", "avg_volume", "short_float", "beta")
        rows = db["tickers"].find(
            {"_id": {"$in": split(tickers)}, "uni": {"$exists": True}}, {"uni": 1}
        )
        out = {d["_id"]: {k: d["uni"][k] for k in keys} for d in rows}
        return {"count": len(out), "fundamentals": out}

    @app.get("/tickers/{ticker}/series")
    def series(ticker: str, days: int = Query(120, ge=5, le=730)) -> dict[str, Any]:
        t = ticker.upper()
        cutoff = (datetime.now(UTC).date() - timedelta(days=days)).isoformat()
        base = (db["tickers"].find_one({"_id": t}, {"baseline": 1}) or {}).get("baseline")
        bars = db["bars"].find_one({"_id": t})
        attention = []
        for m in db["attention"].find({"t": t, "m": {"$gte": cutoff[:7]}}).sort("m", 1):
            for dom, struct, social, sentiment in m["rows"]:
                day = f"{m['m']}-{dom:02d}"
                if day < cutoff:
                    continue
                z = round((social - base["mean"]) / max(base["std"], 1.0), 2) if base else None
                attention.append(
                    {
                        "date": day,
                        "struct": struct,
                        "social": social,
                        "sentiment": sentiment,
                        "buzz_z": z,
                    }
                )
        price = json.loads(gzip.decompress(bars["gz"]))[-days:] if bars else []
        return {"ticker": t, "baseline": base, "price": price, "attention": attention}

    @app.get("/tickers/{ticker}/clusters")
    def clusters(ticker: str, limit: int = Query(30, ge=1, le=100)) -> dict[str, Any]:
        t = ticker.upper()
        items = [
            {
                "cluster_id": d["_id"],  # a cluster is keyed by its origin item
                "title": d["title"],
                "source": d["source"],
                "source_class": d["source_class"],
                "url": d["url"],
                "published_at": d["published_at"],
                "member_count": d.get("members", 1),
                "catalyst_type": d.get("catalyst_type"),
                "finbert_score": round(d["finbert"], 3) if d.get("finbert") is not None else None,
                "materiality": d.get("materiality"),
                "high_alert": d.get("high_alert", False),
                "called_at": d.get("called_at"),
            }
            for d in db["news"].find({"tickers": t}).sort("p", -1).limit(limit)
        ]
        return {"ticker": t, "count": len(items), "items": items}

    @app.get("/tickers/{ticker}/extended")
    def extended(ticker: str, days: int = Query(30, ge=1, le=60)) -> dict[str, Any]:
        t = ticker.upper()
        body = (db["tickers"].find_one({"_id": t}, {"extended": 1}) or {}).get("extended")
        if body is None:
            return {
                "ticker": t,
                "count": 0,
                "premarket_streak": {"direction": None, "count": 0},
                "rows": [],
            }
        body["rows"] = body["rows"][:days]
        body["count"] = len(body["rows"])
        return body

    return app


def _bind(send: Any, key: str) -> Any:
    def endpoint(request: Request) -> Response:
        return send(request, key)

    return endpoint
