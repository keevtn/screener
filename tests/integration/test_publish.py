"""Atlas publishing: the public API must answer like the local one, state must survive.

Needs a real MongoDB: set TEST_MONGODB_URI (CI starts one), otherwise these skip.
Each test uses its own throwaway database, never the one a real deployment uses.
"""

from __future__ import annotations

import os
import random
import uuid
from contextlib import contextmanager
from datetime import timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from pipeline.aggregate.attention import build_attention_daily, compute_buzz_baselines
from pipeline.api import create_app
from pipeline.common.config import get_or_create_config
from pipeline.common.db import make_engine
from pipeline.common.models import (
    AttentionDaily,
    Base,
    Cluster,
    ClusterEntity,
    ClusterScore,
    Config,
    Entity,
    ExtendedSessionDaily,
    FundamentalsSnapshot,
    Prediction,
    PredictionContext,
    RawItem,
    ScheduledEvent,
)
from pipeline.common.timeutil import utcnow
from pipeline.marketdata import BAR_COLUMNS, MarketDataProvider
from pipeline.publicapi.app import create_app as create_public_app
from pipeline.publish import exporter, state, store

TICKERS = ["AAA", "BBB", "CCC", "DDD", "A"]


MONGO = os.environ.get("TEST_MONGODB_URI")
pytestmark = pytest.mark.skipif(not MONGO, reason="TEST_MONGODB_URI not set")


@contextmanager
def _database():
    from pymongo import MongoClient

    client = MongoClient(MONGO, serverSelectionTimeoutMS=5000)
    name = f"test_{uuid.uuid4().hex[:12]}"
    try:
        yield client[name]
    finally:
        client.drop_database(name)
        client.close()


@pytest.fixture
def mongo_db():
    with _database() as db:
        yield db


def _seed(engine, now):
    rnd = random.Random(7)
    with Session(engine) as s:
        cfg = get_or_create_config(s)
        s.add(
            Config(
                config_version="base-up",
                params_hash="test-base-up",
                params_json={"baseline": "always_up"},
                created_at=now,
            )
        )
        for i, t in enumerate(TICKERS):
            s.add(Entity(ticker=t, canonical_name=f"{t} Holdings", aliases_json=[], active=True))
            s.add(
                FundamentalsSnapshot(
                    ticker=t,
                    as_of=now.date(),
                    provider="finviz",
                    sector="Tech" if i % 2 else "Energy",
                    industry=f"I{i}",
                    market_cap=1e9 * (i + 1),
                    price=10.0 + i,
                    avg_volume=1e6,
                    beta=1.0 + i / 10,
                    created_at=now,
                )
            )
        s.add(
            ScheduledEvent(
                ticker="AAA",
                catalyst_type="earnings_results",
                event_date=now.date() + timedelta(days=3),
                source="finviz",
                status="upcoming",
                meta_json={},
                created_at=now,
            )
        )
        for n in range(240):
            when = now - timedelta(hours=n, minutes=n % 7, microseconds=n)
            social = n % 3 == 0
            iid = f"item{n}"
            s.add(
                RawItem(
                    id=iid,
                    source="Bluesky" if social else ["SEC EDGAR", "FDA", "PR Newswire"][n % 3],
                    source_class="social" if social else "structured",
                    url=None if n % 5 == 4 else f"https://x/{n}",
                    published_at=when,
                    ingested_at=when + timedelta(minutes=1),
                    payload_json={"title": f"Héadline {n} (50% off)", "url": f"https://p/{n}"},
                )
            )
            if n % 5 == 4:
                continue  # an unclustered item
            s.flush()
            s.add(
                Cluster(cluster_id=iid, origin_item_id=iid, member_count=1 + n % 3, created_at=when)
            )
            s.flush()
            for t in rnd.sample(TICKERS, n % 3):
                s.add(ClusterEntity(cluster_id=iid, ticker=t, match_method="t", created_at=when))
            if n % 7:
                s.add(
                    ClusterScore(
                        cluster_id=iid,
                        lm_score=0.1,
                        finbert_score=None if n % 13 == 0 else rnd.uniform(-1, 1),
                        catalyst_type="merger" if n % 4 == 0 else None,
                        event_stage="announced",
                        materiality=rnd.random(),
                        high_alert=n % 8 == 0,
                        created_at=when,
                    )
                )
        for n in range(30):
            pid = f"p{n}"
            s.add(
                Prediction(
                    prediction_id=pid,
                    ticker=TICKERS[n % 5],
                    direction="bullish" if n % 2 else "bearish",
                    confidence=0.6,
                    horizon_trading_days=5,
                    threshold=0.02,
                    issued_at=now - timedelta(hours=n * 9, microseconds=n),
                    config_version="base-up" if n % 3 == 0 else cfg.config_version,
                    evidence_json={"clusters": ["x"]},
                    status="graded" if n > 15 else "open",
                    outcome="correct" if n > 15 else None,
                )
            )
            s.flush()
            s.add(
                PredictionContext(
                    prediction_id=pid,
                    source_class="structured",
                    headline=f"h{n}",
                    url="https://x",
                    source="FDA",
                    created_at=now,
                )
            )
        for back in range(4):
            for i, t in enumerate(TICKERS[:3]):
                s.add(
                    ExtendedSessionDaily(
                        ticker=t,
                        session_date=now.date() - timedelta(days=back),
                        prior_close=10.0,
                        pm_last=10.0 + i,
                        pm_pct=i / 10,
                        source="t",
                        created_at=now,
                        updated_at=now,
                    )
                )
        s.commit()
        build_attention_daily(s, [engine], now=now)
        compute_buzz_baselines(s)


@contextmanager
def _world(tmp_path):
    """A seeded working database, published, with both APIs over it."""
    now = utcnow()
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    _seed(engine, now)
    dates = pd.bdate_range(end=now.date(), periods=40)

    def download(ticker, start, end):
        if ticker not in ("AAA", "BBB"):
            return pd.DataFrame(columns=BAR_COLUMNS)
        return pd.DataFrame(
            {"date": dates, "open": 9.0, "high": 11.0, "low": 8.0, "volume": 1000.0}
            | {"adj_close": [10.0 + i / 7 for i in range(len(dates))]}
        )

    with pytest.MonkeyPatch.context() as mp, _database() as db:
        mp.chdir(tmp_path)  # the local API reads bars from ./data/bars
        mp.setattr("pipeline.marketdata.provider._yfinance_download", download)  # no network
        provider = MarketDataProvider(downloader=download)
        for t in ("AAA", "BBB"):
            provider.get_daily_bars(t, now.date() - timedelta(days=50), now.date())
        pub = store.Publisher(db, tmp_path / "publish.db")
        exporter.publish(engine, pub, provider, now=now)
        yield {
            "engine": engine,
            "db": db,
            "pub": pub,
            "provider": provider,
            "now": now,
            "local": TestClient(create_app(engine)),
            "public": TestClient(create_public_app(db)),
        }
        pub.close()
        engine.dispose()


@pytest.fixture
def world(tmp_path):
    with _world(tmp_path) as w:
        yield w


@pytest.fixture(scope="module")
def shared(tmp_path_factory):
    """One published world for the tests that only read it."""
    with _world(tmp_path_factory.mktemp("shared")) as w:
        yield w


PARITY = [
    "/api/news?limit=1000",
    "/api/news?limit=50&source_type=structured",
    "/api/news?limit=50&source_type=social",
    "/api/news?limit=20&source_type=sec",
    "/api/news?limit=500&ticker=aaa",
    "/news/dates",
    "/predictions?limit=300&kind=real",
    "/predictions?limit=5&offset=3",
    "/predictions?status=graded&outcome=correct&source_class=structured&ticker=AAA",
    "/metrics",
    "/buzz/latest",
    "/presets",
    "/universe/facets",
    "/catalysts/scheduled?limit=100",
    "/catalysts/fired?limit=10&window_days=1&order=rank",
    "/catalysts/fired?limit=200&window_days=7",
    "/catalysts/fired?limit=50&window_days=7&order=recent",
    "/catalysts/premarket",
    "/extended/movers?limit=2",
    "/tickers/AAA/extended?days=20",
    "/tickers/ZZZ/extended?days=2",
    "/screener/rows?hours=24",
    "/screener/rows?hours=48",
    "/screener/stats?tickers=AAA,BBB",
    "/fundamentals?tickers=AAA,ZZZ",
    "/marketdata/prices?tickers=AAA,BBB,CCC",
    "/tickers/AAA/series?days=120",
    "/tickers/ZZZ/series?days=30",
    "/tickers/BBB/clusters?limit=40",
    "/config/current",
    "/config/versions",
    "/config/versions/base-up",
    "/agents/proposals",
    "/agents/spend",
    "/universe/screen",
    "/universe/screen?q=a&sort=market_cap",
    "/universe/screen?q=A&limit=2&offset=1",
    "/universe/screen?q=holdings&sort=price&order=asc",
    "/universe/screen?sector=Tech&mcap_min=2000000000&beta_max=1.3",
    "/universe/screen?has_signal=true&sort=ticker&order=asc",
    "/universe/screen?earnings_within=7",
    "/universe/screen?earnings_within=1",
]


def _normalise(body):
    """Drop what legitimately differs: request-time clocks and decays, and evidence."""
    if isinstance(body, dict):
        skip = {"evidence", "rank", "as_of", "computed_at", "generated_at", "now"}
        return {k: _normalise(v) for k, v in body.items() if k not in skip}
    if isinstance(body, list):
        return [_normalise(v) for v in body]
    return round(body, 6) if isinstance(body, float) else body


@pytest.mark.parametrize("path", PARITY)
def test_public_api_matches_local(shared, path):
    local, public = shared["local"].get(path), shared["public"].get(path)
    assert (local.status_code, public.status_code) == (200, 200), public.text
    assert _normalise(public.json()) == _normalise(local.json())


def test_archive_parity_for_every_day_and_filter(shared):
    for d in shared["local"].get("/news/dates").json()["dates"]:
        for extra in (
            "",
            "&lane=social",
            "&ticker=AAA",
            "&q=(50%25",
            "&source=FDA&limit=3&offset=1",
        ):
            path = f"/news/archive?date={d['date']}{extra}"
            assert shared["public"].get(path).json() == shared["local"].get(path).json(), path


def test_public_api_is_read_only_and_leaks_nothing(shared):
    app = shared["public"].app
    methods = {m for r in app.routes for m in getattr(r, "methods", ()) or ()}
    assert methods <= {"GET", "HEAD"}
    for path in ("/trader/watchlist", "/agents/rank/run", "/tickers/AAA/analyze"):
        assert shared["public"].post(path, json={}).status_code in (404, 405)
    body = shared["public"].get("/health")
    assert body.json()["raw_items"] == 240
    assert "sqlite" not in body.text and "mongodb" not in body.text


def test_responses_are_cacheable_and_errors_are_not(shared):
    ok = shared["public"].get("/screener/rows?hours=48")
    assert "s-maxage" in ok.headers["cache-control"]
    assert ok.headers["content-encoding"] == "gzip"
    plain = shared["public"].get("/metrics", headers={"accept-encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.json() is not None
    missing = shared["public"].get("/screener/rows?hours=7")
    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "no-store"


def test_republish_sends_only_changes(world):
    again = exporter.publish(world["engine"], world["pub"], world["provider"], now=world["now"])
    for coll in ("news", "predictions", "attention", "bars", "tickers"):
        assert again[coll]["written"] == 0, coll
    with Session(world["engine"]) as s:
        s.get(ClusterScore, "item1").finbert_score = 0.123
        s.commit()
    third = exporter.publish(world["engine"], world["pub"], world["provider"], now=world["now"])
    assert third["news"]["written"] == 1
    assert world["db"]["news"].find_one({"_id": "item1"})["finbert"] == 0.123


def test_lost_publish_state_still_removes_stale_documents(world, tmp_path):
    world["db"]["predictions"].insert_one({"_id": "ghost", "i": world["now"]})
    fresh = store.Publisher(world["db"], tmp_path / "other.db")
    out = exporter.publish(world["engine"], fresh, world["provider"], now=world["now"])
    fresh.close()
    assert out["predictions"]["removed"] == 1
    assert world["db"]["predictions"].find_one({"_id": "ghost"}) is None


def test_switching_clusters_republishes_everything(world, tmp_path):
    """The local hashes describe one database; they must not vouch for another."""
    with _database() as other:
        moved = store.Publisher(other, tmp_path / "publish.db")
        out = exporter.publish(world["engine"], moved, world["provider"], now=world["now"])
        moved.close()
        assert out["news"]["written"] == 240
        assert other["predictions"].count_documents({}) == 30


def test_empty_working_database_keeps_published_news(world, tmp_path):
    """After a restore from backup there are no raw items; the feed must not go blank."""
    empty = make_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    Base.metadata.create_all(empty)
    exporter.publish(empty, world["pub"], world["provider"], now=world["now"])
    empty.dispose()
    assert world["db"]["news"].count_documents({}) == 240


def test_publish_refuses_when_the_cluster_is_full(world, monkeypatch):
    monkeypatch.setattr(exporter, "used_mb", lambda db: 450.0)
    with pytest.raises(exporter.StorageFull):
        exporter.publish(world["engine"], world["pub"], world["provider"], now=world["now"])


# --- working database lifecycle -------------------------------------------------------


def _path(engine):
    from pathlib import Path

    return Path(engine.url.database)


def _count(path, table):
    eng = make_engine(f"sqlite:///{path}")
    with eng.connect() as c:
        n = c.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
    eng.dispose()
    return n


def test_compact_drops_old_news_and_nothing_else(world):
    engine, now = world["engine"], world["now"] + timedelta(days=9)
    cutoff = state.news_cutoff(now)
    with Session(engine) as s:
        attention = s.execute(select(func.sum(AttentionDaily.struct_count))).scalar_one()
        keep = s.execute(
            select(func.count()).select_from(RawItem).where(RawItem.published_at >= cutoff)
        ).scalar_one()
    assert 0 < keep < 240
    engine.dispose()
    counts = state.compact(_path(engine), now=now)
    assert counts["raw_items"] == keep
    assert counts["predictions"] == 30
    with Session(engine) as s:
        # The append-only guard survives the rebuild...
        with pytest.raises(Exception, match="append-only"):
            s.execute(delete(RawItem))
        s.rollback()
        # ...no orphan rows are left behind, and the rollup keeps pruned days.
        assert s.execute(text("PRAGMA foreign_key_check")).all() == []
        build_attention_daily(s, [engine], now=now)
        assert s.execute(select(func.sum(AttentionDaily.struct_count))).scalar_one() == attention


def test_backup_round_trip_without_raw_news(world, tmp_path):
    engine = world["engine"]
    engine.dispose()
    for _ in range(3):
        state.save_backup(world["db"], _path(engine), now=world["now"])
    assert world["db"]["state_backup.files"].count_documents({}) == state.BACKUPS_KEPT
    restored = tmp_path / "restored.db"
    assert state.restore_backup(world["db"], restored) is True
    assert _count(restored, "predictions") == 30
    assert _count(restored, "attention_daily") == _count(_path(engine), "attention_daily")
    assert _count(restored, "raw_items") == 0


def test_restore_distinguishes_no_backup_from_a_broken_one(mongo_db, tmp_path):
    target = tmp_path / "p.db"
    assert state.restore_backup(mongo_db, target) is False
    import gridfs

    gridfs.GridFS(mongo_db, collection="state_backup").put(b"garbage", filename="x")
    with pytest.raises(state.StateError):
        state.restore_backup(mongo_db, target)
    assert not target.exists()


def test_news_retention_cannot_go_below_the_enrichment_lookback():
    with pytest.raises(ValueError):
        state.news_cutoff(utcnow(), 5)
