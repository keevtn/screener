"""Build the public read model from the working database.

Whole-response documents ("views") are produced by calling the existing local API in
process, so the public API returns exactly what the local one would. Collections that
the site filters or pages through are published row by row:

  views        one gzipped JSON response per path
  news         one document per raw item, enriched from the cluster it originates
  predictions  ledger rows (real 90 days, baselines 14)
  tickers      fundamentals, stats, quote, extended-session history per ticker
  attention    daily news volume, one document per ticker-month
  bars         gzipped daily bars per ticker
  meta         status of the last run
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from pipeline.aggregate.news import _source_type
from pipeline.aggregate.screener import ticker_stats
from pipeline.common.models import (
    AttentionDaily,
    BuzzBaseline,
    Cluster,
    ClusterEntity,
    ClusterScore,
    Entity,
    ExtendedSessionDaily,
    FundamentalsSnapshot,
    Prediction,
    PredictionContext,
    RawItem,
    ScheduledEvent,
)
from pipeline.publish.state import news_cutoff
from pipeline.publish.store import Publisher, drop_news_before, pack, used_mb

log = logging.getLogger("pipeline.publish")

ET = ZoneInfo("America/New_York")
REAL_PREDICTION_DAYS = 90
BASELINE_PREDICTION_DAYS = 14
BAR_ROWS = 370  # a year of calendar rows for the 1Y chart
ACTIVE_DAYS = 30  # tickers without fundamentals are published while they have news
EXTENDED_DATES = 20
SCREENER_HOURS = (24, 48)
FIRED_WINDOWS = ((1, "rank"), (2, "rank"), (7, "rank"), (7, "recent"))
# Atlas M0 rejects writes at 512 MB, so trim well before and refuse to publish near it.
SOFT_LIMIT_MB = 400.0

INDEXES: dict[str, list[list[tuple[str, int]]]] = {
    "news": [
        [("p", -1)],
        [("day", 1), ("p", -1)],
        [("tickers", 1), ("p", -1)],
        [("source_class", 1), ("p", -1)],
    ],
    "predictions": [[("i", -1)], [("is_baseline", 1), ("i", -1)]],
    "tickers": [[("uni.market_cap", -1)]],
    "attention": [[("t", 1), ("m", 1)]],
}


class StorageFull(RuntimeError):
    """The cluster is over budget even with the shortest news window."""


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _r3(v: float | None) -> float | None:
    return round(v, 3) if v is not None else None


def _local_api(engine: Engine) -> Any:
    from fastapi.testclient import TestClient

    from pipeline.api import create_app

    client = TestClient(create_app(engine))

    def get(path: str) -> Any:
        r = client.get(path)
        r.raise_for_status()
        return r.json()

    return get


def view_docs(get: Any) -> Iterator[dict[str, Any]]:
    paths = {
        "/buzz/latest": "/buzz/latest",
        "/metrics": "/metrics",
        "/presets": "/presets",
        "/universe/facets": "/universe/facets",
        "/catalysts/scheduled": "/catalysts/scheduled?limit=500",
        "/catalysts/premarket": "/catalysts/premarket",
        "/catalysts/premarket?live=1": "/catalysts/premarket?live=1",
        "/config/current": "/config/current",
        "/config/versions": "/config/versions",
        "/agents/proposals": "/agents/proposals",
        "/agents/spend": "/agents/spend",
    }
    for days, order in FIRED_WINDOWS:
        key = f"/catalysts/fired?window_days={days}&order={order}"
        paths[key] = f"{key}&limit=500"
    for hours in SCREENER_HOURS:
        paths[f"/screener/rows?hours={hours}"] = f"/screener/rows?hours={hours}"
    movers = get("/extended/movers?limit=200")
    yield {"_id": "/extended/movers", "gz": pack(movers)}
    for d in movers["available_dates"][:EXTENDED_DATES]:
        key = f"/extended/movers?date={d['date']}"
        paths[key] = f"{key}&limit=200"
    for v in get("/config/versions"):
        key = f"/config/versions/{v['config_version']}"
        paths[key] = key
    for key, path in paths.items():
        yield {"_id": key, "gz": pack(get(path))}


def news_docs(s: Session, *, cutoff: datetime) -> Iterator[dict[str, Any]]:
    tickers: dict[str, set[str]] = defaultdict(set)
    for cid, t in s.execute(select(ClusterEntity.cluster_id, ClusterEntity.ticker)):
        tickers[cid].add(t)
    rows = s.execute(
        select(RawItem, Cluster, ClusterScore)
        .outerjoin(Cluster, Cluster.origin_item_id == RawItem.id)
        .outerjoin(ClusterScore, ClusterScore.cluster_id == Cluster.cluster_id)
        .where(RawItem.published_at >= cutoff)
        .execution_options(yield_per=2000)
    )
    for r, cl, cs in rows:
        payload = r.payload_json or {}
        doc: dict[str, Any] = {
            "_id": r.id,
            "p": r.published_at,  # BSON dates are ms; the exact string is served
            "published_at": r.published_at.isoformat(),
            "day": r.published_at.astimezone(ET).date().isoformat(),
            "source": r.source,
            "source_class": r.source_class,
            "source_type": _source_type(r.source, r.source_class),
            "title": payload.get("title") or "",
            "url": r.url or payload.get("url"),
        }
        if cl is not None:
            doc["tickers"] = sorted(tickers.get(cl.cluster_id, ()))
            doc["members"] = cl.member_count
        if cs is not None:
            doc |= {
                "finbert": cs.finbert_score,
                "catalyst_type": cs.catalyst_type,
                "materiality": _r3(cs.materiality),
                "high_alert": bool(cs.high_alert),
                "called_at": _iso(cs.created_at),
            }
        yield doc


def prediction_docs(s: Session, *, now: datetime) -> Iterator[dict[str, Any]]:
    from pipeline.api.app import _baseline_configs, _prediction_out

    kinds = _baseline_configs(s)
    rows = s.execute(
        select(Prediction, PredictionContext)
        .outerjoin(PredictionContext, PredictionContext.prediction_id == Prediction.prediction_id)
        .where(Prediction.issued_at >= now - timedelta(days=REAL_PREDICTION_DAYS))
        .execution_options(yield_per=2000)
    )
    baseline_from = now - timedelta(days=BASELINE_PREDICTION_DAYS)
    for p, ctx in rows:
        kind = kinds.get(p.config_version)
        if kind is not None and p.issued_at < baseline_from:
            continue
        doc = _prediction_out(p, ctx, kind).model_dump(mode="json")
        doc.pop("evidence")  # bulky cluster-id lists nothing on the site reads
        yield {"_id": doc.pop("prediction_id"), "i": p.issued_at, **doc}


def ticker_docs(
    s: Session, get: Any, *, now: datetime, quotes: dict[str, Any]
) -> Iterator[dict[str, Any]]:
    uni: dict[str, dict[str, Any]] = {}
    offset, total = 0, 1
    while offset < total:
        page = get(f"/universe/screen?sort=ticker&order=asc&limit=200&offset={offset}")
        total = page["count"]
        offset += 200
        uni |= {row["ticker"]: row for row in page["items"]}

    next_event: dict[str, str] = {}
    for t, d in s.execute(
        select(ScheduledEvent.ticker, func.min(ScheduledEvent.event_date))
        .where(ScheduledEvent.status == "upcoming")
        .group_by(ScheduledEvent.ticker)
    ):
        next_event[t] = d.isoformat()
    names = dict(s.execute(select(Entity.ticker, Entity.canonical_name)).all())
    baselines = {b.ticker: b for b in s.execute(select(BuzzBaseline)).scalars()}
    since = now.date() - timedelta(days=ACTIVE_DAYS)
    active = set(
        s.execute(
            select(AttentionDaily.ticker).where(AttentionDaily.date >= since).distinct()
        ).scalars()
    )
    ext = set(
        s.execute(
            select(ExtendedSessionDaily.ticker)
            .where(ExtendedSessionDaily.session_date >= since)
            .distinct()
        ).scalars()
    )
    everything = set(uni) | active | ext | set(quotes)
    seen = set(s.execute(select(AttentionDaily.ticker).distinct()).scalars())
    stats = ticker_stats(s, seen & everything, now=now)
    for t in sorted(everything):
        b = baselines.get(t)
        doc: dict[str, Any] = {"_id": t, "name": names.get(t)}
        if t in uni:
            doc["uni"] = uni[t]
        if t in next_event:
            doc["next_event"] = next_event[t]
        if t in stats:
            doc["stats"] = stats[t]
        if b is not None:
            doc["baseline"] = {"mean": b.mean, "std": b.std, "n_days": b.n_days, "source": b.source}
        if t in quotes:
            doc["quote"] = quotes[t]
        if t in ext:
            doc["extended"] = get(f"/tickers/{t}/extended?days={EXTENDED_DATES}")
        yield doc


def attention_docs(s: Session) -> list[dict[str, Any]]:
    """One document per ticker-month: [day of month, structured, social, sentiment]."""
    months: dict[tuple[str, str], list[list[Any]]] = defaultdict(list)
    for a in s.execute(select(AttentionDaily).order_by(AttentionDaily.date)).scalars():
        d: date = a.date
        months[(a.ticker, d.strftime("%Y-%m"))].append(
            [d.day, a.struct_count, a.social_count, _r3(a.sentiment_mean)]
        )
    return [{"_id": f"{t}|{m}", "t": t, "m": m, "rows": rows} for (t, m), rows in months.items()]


def price_docs(provider: Any, tickers: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    bars, quotes = [], {}
    for t in tickers:
        rows = provider.cached_bars(t, days=BAR_ROWS)
        if not rows:
            continue
        bars.append({"_id": t, "gz": pack(rows)})
        q = provider.cached_quote(t)
        if q is not None:
            quotes[t] = q
    return bars, quotes


def _tickers_with_bars(s: Session, provider: Any, *, now: datetime) -> list[str]:
    """Cached tickers that are still in play; the cache itself only ever grows."""
    since = now - timedelta(days=ACTIVE_DAYS)
    active = set(
        s.execute(
            select(AttentionDaily.ticker).where(AttentionDaily.date >= since.date()).distinct()
        ).scalars()
    ) | set(
        s.execute(
            select(Prediction.ticker).where(Prediction.issued_at >= since).distinct()
        ).scalars()
    )
    cached = {p.stem for p in provider.cache_dir.glob("*.parquet")}
    return sorted(cached & active)


def _make_room(pub: Publisher, now: datetime) -> float:
    """Shorten the published news window until the cluster is under budget."""
    size = used_mb(pub.db)
    for days in (11, 7, 4):
        if size <= SOFT_LIMIT_MB:
            return size
        gone = drop_news_before(pub.db, now - timedelta(days=days))
        size = used_mb(pub.db)
        log.warning(
            "Atlas over budget: dropped %d news items older than %dd -> %.0f MB", gone, days, size
        )
    if size > SOFT_LIMIT_MB:
        raise StorageFull(f"Atlas holds {size:.0f} MB, over the {SOFT_LIMIT_MB:.0f} MB budget")
    return size


def publish(
    engine: Engine,
    pub: Publisher,
    provider: Any,
    *,
    now: datetime,
    run: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bring Atlas up to date with the working database. Returns a summary."""
    for coll, specs in INDEXES.items():
        for spec in specs:
            pub.db[coll].create_index(spec)
    cutoff = news_cutoff(now)
    drop_news_before(pub.db, cutoff)
    size = _make_room(pub, now)
    oldest = (
        pub.db["news"].find_one(sort=[("p", 1)], projection={"p": 1})
        if size > SOFT_LIMIT_MB * 0.9
        else None
    )
    if oldest:  # near the cap: don't re-upload what _make_room just trimmed
        from datetime import UTC

        cutoff = max(cutoff, oldest["p"].replace(tzinfo=UTC))

    get = _local_api(engine)
    summary: dict[str, Any] = {}
    with Session(engine) as s:
        # News is never deleted by absence: after a lost cache the working database no
        # longer holds items the site should keep showing. Age alone removes them.
        summary["news"] = pub.sync("news", news_docs(s, cutoff=cutoff), delete_missing=False)
        summary["predictions"] = pub.sync("predictions", prediction_docs(s, now=now))
        bars, quotes = price_docs(provider, _tickers_with_bars(s, provider, now=now))
        summary["bars"] = pub.sync("bars", bars)
        summary["tickers"] = pub.sync("tickers", ticker_docs(s, get, now=now, quotes=quotes))
        summary["attention"] = pub.sync("attention", attention_docs(s))
        views = [
            *view_docs(get),
            {"_id": "/marketdata/prices", "gz": pack({"count": len(quotes), "prices": quotes})},
        ]
        summary["views"] = pub.sync("views", views)
        last = {
            cls: s.execute(
                select(func.max(RawItem.ingested_at)).where(RawItem.source_class == cls)
            ).scalar_one()
            for cls in ("structured", "social")
        }
        recent = (
            s.execute(
                select(ClusterScore.finbert_score)
                .order_by(ClusterScore.created_at.desc())
                .limit(200)
            )
            .scalars()
            .all()
        )
        status = {
            "published_at": now.isoformat(),
            "raw_items": s.execute(select(func.count()).select_from(RawItem)).scalar_one(),
            "clusters": s.execute(select(func.count()).select_from(Cluster)).scalar_one(),
            "predictions": s.execute(select(func.count()).select_from(Prediction)).scalar_one(),
            "universe": s.execute(
                select(func.count(func.distinct(FundamentalsSnapshot.ticker)))
            ).scalar_one(),
            "last_ingested_at": _iso(max((v for v in last.values() if v), default=None)),
            "per_source_class": {k: _iso(v) for k, v in last.items()},
            "finbert_scores_recent": sum(1 for v in recent if v is not None),
            "cluster_scores_recent": len(recent),
            "run": run or {},
        }
    size = used_mb(pub.db)
    status["storage_mb"] = round(size, 1)
    pub.db["meta"].replace_one({"_id": "status"}, status, upsert=True)
    summary["storage_mb"] = round(size, 1)
    return summary
