"""Daily fundamentals + earnings dates from Yahoo, for running without Finviz.

    python scripts/snapshot_yahoo.py [--url DATABASE_URL]

Fundamentals go to fundamentals_snapshots and earnings to scheduled_events, the tables
the Finviz scripts fill. Either part failing exits non-zero but keeps the other.
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import select
from sqlalchemy.orm import Session

from pipeline.common.db import make_engine
from pipeline.common.models import Entity, FundamentalsSnapshot
from pipeline.common.timeutil import utcnow
from pipeline.marketdata.yahoo import fetch_yahoo_earnings, fetch_yahoo_fundamentals
from pipeline.panel import upsert_scheduled_event


def snapshot_fundamentals(session: Session) -> int:
    now = utcnow()
    rows = fetch_yahoo_fundamentals()
    for r in rows:
        session.merge(
            FundamentalsSnapshot(
                ticker=r.ticker,
                as_of=now.date(),
                provider="yahoo",
                market_cap=r.market_cap,
                avg_volume=r.avg_volume,
                sector=r.sector,
                price=r.price,
                change_pct=r.change_pct,
                created_at=now,
            )
        )
    session.commit()
    return len(rows)


def snapshot_earnings(session: Session) -> int:
    now = utcnow()
    known = set(session.execute(select(Entity.ticker)).scalars())
    dates = {t: d for t, d in fetch_yahoo_earnings(ref=now.date()).items() if t in known}
    for ticker, day in dates.items():
        upsert_scheduled_event(
            session,
            ticker,
            "earnings_results",
            day,
            source="yahoo",
            meta={"approximate": True},
            now=now,
        )
    return len(dates)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=None)
    args = parser.parse_args()
    failed = False
    with Session(make_engine(args.url)) as session:
        for name, step in (
            ("fundamentals", snapshot_fundamentals),
            ("earnings", snapshot_earnings),
        ):
            try:
                print(f"yahoo {name}: {step(session)} tickers")
            except Exception as exc:  # noqa: BLE001 -- an unofficial API; report and carry on
                session.rollback()
                failed = True
                print(f"yahoo {name} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
