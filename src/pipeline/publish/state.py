"""Working-database lifecycle for the scheduled job: compact, back up, restore.

The job's SQLite file travels between runs in the GitHub Actions cache. Two things
follow: it must stay small, and losing the cache must not lose history.

- ``compact`` rebuilds the file with only the rows inside the retention window.
  raw_items is append-only (I2, enforced by triggers), so nothing is ever deleted in
  place; a fresh file is written and swapped in.
- ``save_backup`` / ``restore_backup`` keep the history that cannot be re-fetched (the
  ledger, attention rollup, panels, ...) in Atlas GridFS. The raw news family is left
  out: it is the bulk of the file and only covers a couple of weeks anyway.
"""

from __future__ import annotations

import logging
import lzma
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

from pipeline.common.db import make_engine
from pipeline.common.models import Base

log = logging.getLogger("pipeline.publish.state")

NEWS_DAYS = 14
# A cluster's members can trail its origin by the 72h clustering window, and enrichment
# re-clusters anything ingested in the last 7 days that it cannot find in a cluster.
# Dropping an origin sooner than 7 + 3 days would therefore resurrect its members.
MIN_NEWS_DAYS = 11
LEDGER_DETAIL_DAYS = 90
ATTENTION_DAYS = 400
BACKUP_MAX_MB = 100
BACKUPS_KEPT = 2

_RAW_FAMILY = ("raw_items", "clusters", "cluster_entities", "cluster_scores", "unmapped_mentions")
_NOT_BACKED_UP = {*_RAW_FAMILY, "signal_observations"}
_BUCKET = "state_backup"


class StateError(RuntimeError):
    """The working database or its backup is unusable; the run must not continue."""


def news_cutoff(now: datetime, days: int = NEWS_DAYS) -> datetime:
    """Start (00:00 UTC) of the oldest day kept. Whole days only, so the attention
    rollup never sees a half-pruned day."""
    if days < MIN_NEWS_DAYS:
        raise ValueError(f"news retention must be >= {MIN_NEWS_DAYS} days, got {days}")
    return datetime.combine((now - timedelta(days=days)).date(), time(0), tzinfo=UTC)


def _sql_ts(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def quick_check(path: Path) -> bool:
    """True when ``path`` is a readable, uncorrupted SQLite database."""
    try:
        with closing(sqlite3.connect(path)) as c:
            return c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    except sqlite3.DatabaseError:
        return False


def _rules(now: datetime, news_days: int) -> dict[str, tuple[str, dict[str, str]]]:
    """table -> (WHERE clause, {column: replacement expression}) for the copy."""
    cutoff = _sql_ts(news_cutoff(now, news_days))
    detail = _sql_ts(now - timedelta(days=LEDGER_DETAIL_DAYS))
    kept = (
        "cluster_id IN (SELECT c.cluster_id FROM src.clusters c JOIN src.raw_items r "
        f"ON r.id = c.origin_item_id WHERE r.published_at >= '{cutoff}')"
    )
    old_graded = f"status = 'graded' AND issued_at < '{detail}'"
    old_pred = f"prediction_id IN (SELECT prediction_id FROM src.predictions WHERE {old_graded})"
    month = (now - timedelta(days=30)).date().isoformat()
    return {
        "raw_items": (f"published_at >= '{cutoff}'", {}),
        "clusters": (kept, {}),
        "cluster_entities": (kept, {}),
        "cluster_scores": (kept, {}),
        "unmapped_mentions": (kept, {}),
        # The ledger keeps every row, so the metrics stay exact forever; only the bulky
        # evidence/headline detail of old graded rows is dropped.
        "predictions": (
            "1",
            {"evidence_json": f"CASE WHEN {old_graded} THEN '{{}}' ELSE evidence_json END"},
        ),
        "prediction_context": (
            "1",
            {c: f"CASE WHEN {old_pred} THEN NULL ELSE {c} END" for c in ("headline", "url")},
        ),
        "attention_daily": (f"date >= '{(now - timedelta(days=ATTENTION_DAYS)).date()}'", {}),
        "fundamentals_snapshots": (
            "as_of IN (SELECT DISTINCT as_of FROM src.fundamentals_snapshots "
            "ORDER BY as_of DESC LIMIT 3)",
            {},
        ),
        "universe_snapshots": (
            f"snapshot_date >= '{month}' OR snapshot_date = (SELECT MAX(snapshot_date) "
            "FROM src.universe_snapshots WHERE status = 'applied')",
            {},
        ),
    }


def copy_retained(
    src: Path, dst: Path, *, now: datetime, news_days: int = NEWS_DAYS, durable_only: bool = False
) -> dict[str, int]:
    """Write the retained rows of ``src`` into a new database at ``dst``."""
    for suffix in ("", "-wal", "-shm"):
        Path(f"{dst}{suffix}").unlink(missing_ok=True)
    engine = make_engine(f"sqlite:///{dst}")
    Base.metadata.create_all(engine)
    engine.dispose()
    rules = _rules(now, news_days)
    counts: dict[str, int] = {}
    with closing(sqlite3.connect(dst)) as c:
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("ATTACH DATABASE ? AS src", (str(src),))
        for table in Base.metadata.sorted_tables:
            name = table.name
            if durable_only and name in _NOT_BACKED_UP:
                continue
            have = {r[1] for r in c.execute(f'PRAGMA src.table_info("{name}")')}
            cols = [col.name for col in table.columns if col.name in have]
            if not cols:
                continue  # table added since the file was written
            where, exprs = rules.get(name, ("1", {}))
            names = ", ".join(f'"{col}"' for col in cols)
            values = ", ".join(exprs.get(col, f'"{col}"') for col in cols)
            cur = c.execute(
                f'INSERT INTO main."{name}" ({names}) SELECT {values} FROM src."{name}" WHERE {where}'
            )
            counts[name] = cur.rowcount
        c.commit()
        c.execute("DETACH DATABASE src")
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if not quick_check(dst):
        raise StateError(f"copied database {dst} failed its integrity check")
    return counts


def compact(path: Path, *, now: datetime, news_days: int = NEWS_DAYS) -> dict[str, int]:
    """Swap ``path`` for a copy holding only retained rows. Dispose engines first."""
    tmp = path.with_suffix(".compact")
    counts = copy_retained(path, tmp, now=now, news_days=news_days)
    for suffix in ("-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
        Path(f"{tmp}{suffix}").unlink(missing_ok=True)
    os.replace(tmp, path)
    return counts


def checkpoint(path: Path) -> None:
    """Fold the WAL into the main file so the single .db file is complete."""
    with closing(sqlite3.connect(path)) as c:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def save_backup(db: Any, path: Path, *, now: datetime) -> int:
    """Upload the durable tables to GridFS; returns the compressed size in bytes."""
    import gridfs

    tmp = path.with_suffix(".backup")
    try:
        copy_retained(path, tmp, now=now, durable_only=True)
        blob = lzma.compress(tmp.read_bytes(), preset=3)
    finally:
        for suffix in ("", "-wal", "-shm"):
            Path(f"{tmp}{suffix}").unlink(missing_ok=True)
    if len(blob) > BACKUP_MAX_MB * 1_000_000:
        raise StateError(f"backup is {len(blob) / 1e6:.0f} MB, over the {BACKUP_MAX_MB} MB budget")
    fs = gridfs.GridFS(db, collection=_BUCKET)
    fs.put(blob, filename="pipeline.db.xz", saved_at=now)
    # Old copies go only after the new one is stored.
    for old in list(fs.find({}).sort("uploadDate", -1))[BACKUPS_KEPT:]:
        fs.delete(old._id)
    return len(blob)


def restore_backup(db: Any, path: Path) -> bool:
    """Restore the newest usable backup to ``path``. False when none was ever saved.

    Raises StateError when backups exist but none is usable: starting over from an empty
    database then would publish that emptiness over the real history."""
    import gridfs

    files = list(gridfs.GridFS(db, collection=_BUCKET).find({}).sort("uploadDate", -1))
    if not files:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".restore")
    for f in files:
        try:
            tmp.write_bytes(lzma.decompress(f.read()))
        except (lzma.LZMAError, gridfs.errors.CorruptGridFile) as exc:
            log.warning("backup %s unreadable: %r", f._id, exc)
            continue
        if quick_check(tmp):
            os.replace(tmp, path)
            return True
    tmp.unlink(missing_ok=True)
    raise StateError("backups exist in Atlas but none could be restored")
