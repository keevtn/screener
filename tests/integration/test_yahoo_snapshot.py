"""Yahoo fundamentals/earnings stand-in: paging, units, sanity floor, job wiring."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from pipeline.common.models import Entity, FundamentalsSnapshot, ScheduledEvent
from pipeline.common.timeutil import utcnow
from pipeline.marketdata import yahoo
from scripts import cron_sweep, snapshot_yahoo


def _page(sector, offset, total=400):
    n = min(250, total - offset)
    base = yahoo.SECTORS.index(sector) * 1000 + offset
    return {
        "total": total,
        "quotes": [
            {
                "symbol": f"T{base + i}",
                "marketCap": 5_000_000,
                "averageDailyVolume3Month": 1200,
                "regularMarketPrice": 12.5,
                "regularMarketChangePercent": -2.5,
            }
            for i in range(n)
        ],
    }


def test_fundamentals_page_through_every_sector():
    rows = yahoo.fetch_yahoo_fundamentals(page=_page, pause_s=0)
    assert len(rows) == 400 * len(yahoo.SECTORS)
    r = rows[0]
    assert (r.sector, r.market_cap, r.price) == ("Basic Materials", 5e6, 12.5)
    assert r.change_pct == pytest.approx(-0.025)  # a fraction, like Finviz rows
    assert r.beta is None


def test_a_thin_answer_is_refused():
    with pytest.raises(yahoo.YahooIncompleteError):
        yahoo.fetch_yahoo_fundamentals(page=lambda s, o: _page(s, o, total=3), pause_s=0)


def test_real_query_is_valid_for_the_installed_yfinance(monkeypatch):
    import yfinance as yf

    sent = {}
    monkeypatch.setattr(yf, "screen", lambda q, **k: sent.update(k, q=q.to_dict()) or {})
    for sector in yahoo.SECTORS:  # yfinance validates field names and values itself
        yahoo._screen_page(sector, 250)
    assert (sent["offset"], sent["size"]) == (250, 250)


def test_earnings_take_the_earliest_date_and_skip_weekends():
    ref = date(2026, 12, 25)  # a Friday
    asked = []

    def page(day, offset):
        asked.append(day)
        if day == ref:
            return [(f"X{i}", day) for i in range(offset, min(offset + 100, 150))]
        return [("X1", day), ("LATE", day), ("MIDNIGHT", day + timedelta(days=1))]

    out = yahoo.fetch_yahoo_earnings(ref=ref, days=5, page=page, pause_s=0)
    assert out["X1"] == out["X149"] == ref
    assert out["LATE"] == date(2026, 12, 28)
    assert out["MIDNIGHT"] == date(2026, 12, 29)
    assert not any(d.weekday() >= 5 for d in asked)


def test_calendar_page_reads_the_installed_yfinance_frame(monkeypatch):
    import pandas as pd
    import yfinance as yf

    frame = pd.DataFrame(
        {"Event Start Date": pd.to_datetime(["2026-12-29T21:00Z", None], utc=True)},
        index=pd.Index(["AAA", "BBB"], name="Symbol"),
    )
    monkeypatch.setattr(yf.Calendars, "get_earnings_calendar", lambda self, **k: frame)
    assert yahoo._calendar_page(date(2026, 12, 29), 0) == [("AAA", date(2026, 12, 29))]


def test_script_keeps_fundamentals_when_earnings_fail(engine, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["snapshot_yahoo.py", "--url", str(engine.url)])
    monkeypatch.setattr(
        snapshot_yahoo,
        "fetch_yahoo_fundamentals",
        lambda: yahoo.fetch_yahoo_fundamentals(page=_page, pause_s=0),
    )

    def boom(**_):
        raise ConnectionError("blocked")

    monkeypatch.setattr(snapshot_yahoo, "fetch_yahoo_earnings", boom)
    assert snapshot_yahoo.main() == 1
    assert "blocked" in capsys.readouterr().err
    day = utcnow().date() + timedelta(days=2)
    with Session(engine) as s:
        assert s.get(FundamentalsSnapshot, ("T0", utcnow().date())).provider == "yahoo"
        s.add(Entity(ticker="T0", canonical_name="T", aliases_json=[], active=True))
        s.commit()
    monkeypatch.setattr(
        snapshot_yahoo, "fetch_yahoo_earnings", lambda ref: {"T0": day, "UNKNOWN": day}
    )
    assert snapshot_yahoo.main() == 0
    with Session(engine) as s:
        events = s.execute(select(ScheduledEvent)).scalars().all()
        assert [(e.ticker, e.event_date, e.source) for e in events] == [("T0", day, "yahoo")]


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("", ["snapshot_yahoo.py"]),
        ("t", ["snapshot_universe.py", "snapshot_fundamentals.py", "snapshot_events.py"]),
    ],
)
def test_job_uses_yahoo_only_without_a_finviz_token(engine, tmp_path, monkeypatch, token, expected):
    ran = []
    monkeypatch.setenv("FINVIZ_AUTH_TOKEN", token)
    monkeypatch.setattr(cron_sweep, "run_script", lambda n, *a, **k: ran.append(n) or True)
    monkeypatch.setattr(cron_sweep, "ensure_screen_universe", lambda *a: None)
    jobs, today = cron_sweep.Jobs(tmp_path / "j.db"), utcnow().date()
    jobs.done("entities", today)
    with Session(engine) as s:
        s.add(Entity(ticker="A", canonical_name="A", aliases_json=[], active=True))
        s.commit()
    cron_sweep.reference_data(engine, jobs, today)
    assert ran == expected
    assert not jobs.due("universe", today)
    jobs.close()
