"""One scheduled pipeline run: restore, sweep, publish (GitHub Actions).

    python scripts/cron_sweep.py              # needs MONGODB_URI
    python scripts/cron_sweep.py --no-publish # local dry run, touches no database but SQLite

Steps:
  1. Working database: the cached SQLite file, else the latest Atlas backup, else new.
  2. Reference data (entities, universe, earnings) once a day.
  3. One sweep: ingest, enrich, score, signal, attention.
  4. After each weekday close: price bars, baselines and grading.
  5. Daily: compact the working database.
  6. Publish changes to Atlas; daily, a backup of the history.

Once-a-day jobs are due by date, not by clock minute, so a late or dropped GitHub
schedule delays them instead of skipping them. Exits non-zero when the site would go
stale or silently degrade: nothing ingested for hours, FinBERT unavailable, or a failed
publish. The working database is still saved for the next run in those cases.
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "scripts"))

import run_pipeline as rp  # noqa: E402  (loads .env, sets up backend/ imports)
from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from pipeline.common.db import ensure_indexes, make_engine  # noqa: E402
from pipeline.common.models import (  # noqa: E402
    AttentionDaily,
    Base,
    Entity,
    FundamentalsSnapshot,
    Prediction,
    RawItem,
)
from pipeline.common.timeutil import utcnow  # noqa: E402
from pipeline.publish import state  # noqa: E402
from pipeline.publish.exporter import ET  # noqa: E402

log = logging.getLogger("cron")
# Request logs include full URLs, some with tokens, and Actions logs here are public.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("pipeline.ingest.raw_items").setLevel(logging.WARNING)  # a line per item

DATA = _REPO / "data"
DB_PATH = DATA / "pipeline.db"
SIDE_PATH = DATA / "publish_state.db"
MARKET_DONE_ET = dtime(16, 45)
STALE_AFTER = timedelta(hours=6)
BARS_TICKERS = 400
BARS_BUDGET_S = 300.0


class Jobs:
    """Which once-a-day jobs are done, and for which day. Lives beside the publish
    hashes in the cache: losing it merely re-runs idempotent jobs."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._c = sqlite3.connect(path)
        self._c.execute("CREATE TABLE IF NOT EXISTS jobs (name TEXT PRIMARY KEY, day TEXT)")
        self._c.commit()

    def due(self, name: str, day: date) -> bool:
        row = self._c.execute("SELECT day FROM jobs WHERE name = ?", (name,)).fetchone()
        return row is None or row[0] < day.isoformat()

    def done(self, name: str, day: date) -> None:
        self._c.execute("INSERT OR REPLACE INTO jobs VALUES (?, ?)", (name, day.isoformat()))
        self._c.commit()

    def close(self) -> None:
        self._c.close()


def last_session(now: datetime) -> date:
    """The latest weekday whose close has settled (a holiday just grades nothing)."""
    et = now.astimezone(ET)
    d = et.date() if et.time() >= MARKET_DONE_ET else et.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def prepare_database(mongo_db) -> str:
    """Make sure a usable working database exists; says where it came from."""
    if DB_PATH.exists():
        if state.quick_check(DB_PATH):
            return "cache"
        log.warning("cached working database is corrupt; discarding it")
    for p in (DB_PATH, Path(f"{DB_PATH}-wal"), Path(f"{DB_PATH}-shm")):
        p.unlink(missing_ok=True)
    if mongo_db is not None and state.restore_backup(mongo_db, DB_PATH):
        return "backup"
    return "new"


def run_script(name: str, *args: str, timeout: int = 300) -> bool:
    """Run a sibling script under a hard timeout; a failure is reported, not fatal."""
    try:
        subprocess.run(
            [sys.executable, str(_REPO / "scripts" / name), *args], check=True, timeout=timeout
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        log.warning("%s failed: %s", name, exc)
        rp.FAILED_STEPS.append(name)
        return False


def ensure_screen_universe(engine, today: date) -> None:
    """If neither Finviz nor Yahoo has answered lately, the screener, which is scoped to
    the fundamentals table, would be empty. Stand in the listed symbols we know, with every
    fundamental left null."""
    from pipeline.marketdata import SymbolDirectoryProvider

    with Session(engine) as s:
        latest = s.execute(select(func.max(FundamentalsSnapshot.as_of))).scalar_one()
        if latest is not None and (today - latest).days < 7:
            return
        listed = set(SymbolDirectoryProvider().fetch_symbols())
        known = set(s.execute(select(Entity.ticker)).scalars()) & listed
        s.add_all(
            FundamentalsSnapshot(
                ticker=t, as_of=today, provider="symbol_directory", created_at=utcnow()
            )
            for t in sorted(known)
        )
        s.commit()
        log.info("universe: %d listed symbols (no fundamentals provider)", len(known))


def reference_data(engine, jobs: Jobs, today: date) -> None:
    with Session(engine) as s:
        empty = s.execute(select(func.count()).select_from(Entity)).scalar_one() == 0
    if (empty or jobs.due("entities", today - timedelta(days=6))) and run_script(
        "seed_entities.py"
    ):
        jobs.done("entities", today)
    if jobs.due("universe", today):
        if os.environ.get("FINVIZ_AUTH_TOKEN", "").strip():
            ok = run_script("snapshot_universe.py")
            ok = run_script("snapshot_fundamentals.py") and ok
            # Looks up tickers Finviz lacks one at a time, so it may hit the timeout; what
            # it saved by then stands, and repeating it every run would gain nothing.
            run_script("snapshot_events.py")
        else:
            # Not snapshot_universe.py: it needs the token, and its listing fallback would
            # mark every ticker outside the watchlist inactive on a new database.
            ok = run_script("snapshot_yahoo.py")
        try:
            ensure_screen_universe(engine, today)
        except Exception as exc:  # noqa: BLE001 -- a listing outage must not stop the news
            log.warning("universe fallback failed: %r", exc)
            rp.FAILED_STEPS.append("universe")
            ok = False
        if ok:
            jobs.done("universe", today)


def refresh_bars(engine, provider, now: datetime) -> str:
    """Daily bars for the most-mentioned tickers, so their charts and quotes exist."""
    since = now.date() - timedelta(days=2)
    mentions = func.sum(AttentionDaily.struct_count + AttentionDaily.social_count)
    with Session(engine) as s:
        hot = s.execute(
            select(AttentionDaily.ticker)
            .join(FundamentalsSnapshot, FundamentalsSnapshot.ticker == AttentionDaily.ticker)
            .where(AttentionDaily.date >= since)
            .group_by(AttentionDaily.ticker)
            .order_by(mentions.desc())
            .limit(BARS_TICKERS)
        ).scalars().all()  # fmt: skip
    start, got, misses = time.monotonic(), 0, 0
    for t in hot:
        if time.monotonic() - start > BARS_BUDGET_S or misses >= 15:
            break
        if provider.get_daily_bars(t, now.date() - timedelta(days=370), now.date()).empty:
            misses += 1
        else:
            got, misses = got + 1, 0
    return f"{got}/{len(hot)} tickers"


def check_health(engine, now: datetime, *, expect_finbert: bool) -> list[str]:
    problems = []
    with Session(engine) as s:
        last = s.execute(
            select(func.max(RawItem.ingested_at)).where(RawItem.source_class == "structured")
        ).scalar_one()
    if last is None or now - last > STALE_AFTER:
        problems.append(f"no structured news ingested since {last or 'ever'}")
    if expect_finbert:
        problems.append(
            "SENTIMENT_MODE=onnx but FinBERT did not load; scored with the lexicon only"
        )
    return problems


def output(name: str, value: str) -> None:
    """Set a GitHub Actions step output (no-op elsewhere)."""
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--no-publish", action="store_true", help="skip Atlas entirely")
    parser.add_argument(
        "--no-market", action="store_true", help="skip everything that needs prices"
    )
    args = parser.parse_args()

    from pipeline.publish.exporter import publish
    from pipeline.publish.store import Publisher, connect

    started, now = time.monotonic(), utcnow()
    mongo_db = None if args.no_publish else connect()
    if mongo_db is not None:
        mongo_db.command("ping")  # a bad URI should fail in seconds, not after the sweep

    DATA.mkdir(exist_ok=True)
    os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"
    origin = prepare_database(mongo_db)
    log.info("working database: %s", origin)
    engine = make_engine(busy_timeout_ms=30_000)
    Base.metadata.create_all(engine)
    ensure_indexes(engine)
    jobs = Jobs(SIDE_PATH)
    problems: list[str] = []
    today, session = now.date(), last_session(now)

    try:
        reference_data(engine, jobs, today)

        provider = rp.MarketDataProvider()
        grading = not args.no_market and jobs.due("market", session)
        if grading:
            # Probe once: with prices unreachable, grading would retry every ticker.
            spy = provider.get_benchmark_bars(session - timedelta(days=30), session)
            if spy.empty or (session - spy["date"].max().date()).days > 5:
                problems.append("no current price data; grading postponed")
                grading = False
        finbert = rp.resolve_finbert()
        with Session(engine) as s:
            entities = s.execute(select(Entity)).scalars().all()
            resolver = rp.EntityResolver(entities)
        rp.run_cycle(
            engine,
            resolver=resolver,
            tiers=rp.load_source_tiers(),
            provider=provider,
            lm=rp.default_lm(),
            finbert=finbert,
            sources=rp.STRUCTURED_SOURCES + rp.SOCIAL_ARCHIVE_SOURCES,
            market=not args.no_market,
            grading=grading,
            lab=os.environ.get("LAB_ENABLED", "").lower() in ("1", "true", "yes"),
            min_published=state.news_cutoff(now),
        )
        if grading:
            log.info("bars: %s", refresh_bars(engine, provider, now))
            if not {"baselines", "grade"} & set(rp.FAILED_STEPS):
                jobs.done("market", session)

        wants_onnx = os.environ.get("SENTIMENT_MODE", "").strip().lower() == "onnx"
        problems += check_health(engine, now, expect_finbert=wants_onnx and finbert is None)
        with Session(engine) as s:
            n_pred = s.execute(select(func.count()).select_from(Prediction)).scalar_one()

        if jobs.due("compact", today):
            engine.dispose()
            log.info("compacted: %s", state.compact(DB_PATH, now=now))
            jobs.done("compact", today)

        if mongo_db is not None:
            publisher = Publisher(mongo_db, SIDE_PATH)
            try:
                run = {
                    "database": origin,
                    "failed_steps": list(rp.FAILED_STEPS),
                    "problems": problems,
                    "seconds": round(time.monotonic() - started),
                }
                log.info("published: %s", publish(engine, publisher, provider, now=now, run=run))
                if jobs.due("backup", today):
                    engine.dispose()
                    size = state.save_backup(mongo_db, DB_PATH, now=now)
                    log.info("backup: %.1f MB, %d predictions", size / 1e6, n_pred)
                    jobs.done("backup", today)
            except Exception as exc:  # noqa: BLE001 -- keep the sweep's work, fail the run
                log.exception("publish failed")
                problems.append(f"publish failed: {type(exc).__name__}")
            finally:
                publisher.close()
    finally:
        jobs.close()
        engine.dispose()
        state.checkpoint(DB_PATH)
        output("save_state", "true" if state.quick_check(DB_PATH) else "false")

    for step in dict.fromkeys(rp.FAILED_STEPS):
        print(f"::warning::step failed: {step}")
    for problem in problems:
        print(f"::error::{problem}")
    log.info("run finished in %.0fs", time.monotonic() - started)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
