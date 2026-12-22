"""Regressions behind the move to a scheduled job (attention, grading, write guard)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from pipeline.aggregate.attention import build_attention_daily
from pipeline.api import create_app
from pipeline.common.config import get_or_create_config
from pipeline.common.models import (
    AttentionDaily,
    Cluster,
    ClusterEntity,
    Prediction,
    RawItem,
)
from pipeline.common.timeutil import utcnow
from pipeline.grade.job import grade_open_predictions
from pipeline.ingest.raw_items_sink import RawItemHandler
from scripts import cron_sweep


def _story(s, iid, when, *, ingested):
    s.add(
        RawItem(
            id=iid,
            source="FDA",
            source_class="structured",
            published_at=when,
            ingested_at=ingested,
            payload_json={"title": iid},
        )
    )
    s.flush()
    s.add(Cluster(cluster_id=iid, origin_item_id=iid, member_count=1, created_at=when))
    s.flush()
    s.add(ClusterEntity(cluster_id=iid, ticker="AAA", match_method="t", created_at=when))


def _attention(s):
    rows = s.execute(select(AttentionDaily).order_by(AttentionDaily.date)).scalars()
    return {r.date.isoformat(): r.struct_count for r in rows}


def test_attention_history_older_than_the_archive_survives(engine):
    start = datetime(2026, 7, 10, 12, tzinfo=UTC)
    with Session(engine, expire_on_commit=False) as s:
        for day, n in ((date(2026, 6, 1), 40), (date(2026, 7, 9), 9), (date(2026, 7, 11), 77)):
            s.add(
                AttentionDaily(
                    ticker="AAA", date=day, struct_count=n, social_count=0, updated_at=start
                )
            )
        _story(s, "late", datetime(2026, 7, 9, 23, tzinfo=UTC), ingested=start)
        _story(s, "a", start, ingested=start)
        _story(s, "b", start + timedelta(days=1), ingested=start + timedelta(days=1))
        s.commit()
        for _ in range(2):  # idempotent
            build_attention_daily(s, [engine])
            assert _attention(s) == {
                "2026-06-01": 40,  # before the archive: untouched
                "2026-07-09": 9,  # partial archive day: never lowered
                "2026-07-10": 1,
                "2026-07-11": 1,  # fully covered day: rebuilt
            }


def test_attention_with_an_empty_archive_keeps_everything(engine):
    with Session(engine) as s:
        s.add(
            AttentionDaily(
                ticker="AAA",
                date=date(2026, 7, 1),
                struct_count=3,
                social_count=0,
                updated_at=utcnow(),
            )
        )
        s.commit()
        assert build_attention_daily(s, [engine]) == 0
        assert _attention(s) == {"2026-07-01": 3}


def test_grading_skips_predictions_that_cannot_be_due(engine):
    class NoCalls:
        def __getattr__(self, name):
            raise AssertionError(f"price provider used: {name}")

    with Session(engine) as s:
        cfg = get_or_create_config(s)
        s.add(
            Prediction(
                ticker="AAA",
                direction="bullish",
                confidence=0.5,
                horizon_trading_days=5,
                threshold=0.02,
                issued_at=utcnow() - timedelta(days=2),
                config_version=cfg.config_version,
                evidence_json={},
                status="open",
            )
        )
        s.commit()
        grade_open_predictions(s, NoCalls())


def test_sink_drops_items_older_than_retention(engine):
    now = utcnow()
    sink = RawItemHandler(engine, min_published=now - timedelta(days=14))
    item = {"source": "FDA", "source_type": "fda", "title": "t"}
    old = SimpleNamespace(**item, url="https://x/old", published_at=now - timedelta(days=15))
    new = SimpleNamespace(**item, url="https://x/new", published_at=now)
    assert sink.write(old) is False
    assert sink.write(new) is True
    with Session(engine) as s:
        assert len(s.execute(select(RawItem)).scalars().all()) == 1


def _remote(engine):
    return TestClient(create_app(engine), client=("203.0.113.9", 1234))


def test_writes_need_loopback_or_the_admin_token(engine, monkeypatch):
    monkeypatch.delenv("API_ADMIN_TOKEN", raising=False)
    remote, local = _remote(engine), TestClient(create_app(engine), client=("127.0.0.1", 1))
    pin = {"json": {"ticker": "AAA"}}
    assert remote.post("/trader/watchlist", **pin).status_code == 403
    assert remote.delete("/trader/watchlist/AAA").status_code == 403
    assert remote.get("/presets").status_code == 200
    # A reverse proxy on the same machine is not a local user.
    proxied = {"x-forwarded-for": "203.0.113.9"}
    assert local.post("/trader/watchlist", **pin, headers=proxied).status_code == 403
    assert local.post("/trader/watchlist", **pin).status_code != 403
    # An unset token must not match an empty header.
    assert remote.post("/trader/watchlist", **pin, headers={"x-admin-token": ""}).status_code == 403
    monkeypatch.setenv("API_ADMIN_TOKEN", "s3cret")
    ok = remote.post("/trader/watchlist", **pin, headers={"x-admin-token": "s3cret"})
    assert ok.status_code != 403


@pytest.mark.parametrize(
    ("utc", "expected"),
    [
        ("2026-12-22T22:00", "2026-12-22"),  # Tue 17:00 ET: settled
        ("2026-12-22T21:00", "2026-12-21"),  # Tue 16:00 ET: not yet
        ("2026-12-21T12:00", "2026-12-18"),  # Mon morning: Friday
        ("2026-12-20T23:00", "2026-12-18"),  # Sunday
    ],
)
def test_last_session(utc, expected):
    now = datetime.fromisoformat(utc).replace(tzinfo=UTC)
    assert cron_sweep.last_session(now).isoformat() == expected


def test_once_a_day_jobs_are_tracked_by_date(tmp_path):
    jobs = cron_sweep.Jobs(tmp_path / "j.db")
    day = date(2026, 12, 21)
    assert jobs.due("x", day)
    jobs.done("x", day)
    assert not jobs.due("x", day)
    assert jobs.due("x", day + timedelta(days=1))
    jobs.close()
