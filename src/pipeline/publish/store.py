"""Atlas writer that only sends what changed.

M0 throttles past 10 GB in per week and 100 operations a second, while a sweep changes
a small part of the read model. ``Publisher.sync`` keeps a hash per published document
in a local SQLite file (cached between runs next to the working database) and writes
only documents whose hash moved.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

DEFAULT_DB_NAME = "screener"
_BATCH = 500


def connect(uri: str | None = None) -> Any:
    """The Atlas database named by $MONGODB_URI / $MONGODB_DB."""
    from pymongo import MongoClient

    uri = uri or os.environ.get("MONGODB_URI")
    if not uri:
        raise RuntimeError("MONGODB_URI is not set")
    client = MongoClient(uri, serverSelectionTimeoutMS=20_000, retryWrites=True)
    return client[os.environ.get("MONGODB_DB") or DEFAULT_DB_NAME]


def pack(body: Any) -> bytes:
    """JSON, gzipped reproducibly (equal bodies give equal bytes)."""
    raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
    return gzip.compress(raw, 6, mtime=0)


def _digest(doc: dict[str, Any]) -> str:
    def default(v: Any) -> str:
        return hashlib.sha256(v).hexdigest() if isinstance(v, bytes) else str(v)

    return hashlib.sha256(json.dumps(doc, sort_keys=True, default=default).encode()).hexdigest()


class Publisher:
    def __init__(self, db: Any, state_path: Path) -> None:
        self.db = db
        state_path.parent.mkdir(parents=True, exist_ok=True)
        self._side = sqlite3.connect(state_path)
        self._side.execute(
            "CREATE TABLE IF NOT EXISTS docs (coll TEXT, id TEXT, hash TEXT, PRIMARY KEY (coll, id))"
        )
        self._side.commit()
        self._pair_with_target()

    def _pair_with_target(self) -> None:
        """Forget the recorded hashes unless they describe this very database.

        After switching clusters, wiping one, or restoring an old cache, they would claim
        documents exist that don't. A random token stored on both sides pairs them."""
        self._side.execute("CREATE TABLE IF NOT EXISTS pairing (token TEXT)")
        row = self._side.execute("SELECT token FROM pairing").fetchone()
        there = self.db["meta"].find_one({"_id": "publisher"})
        if row and there and row[0] == there["token"]:
            return
        token = uuid4().hex
        self._side.execute("DELETE FROM docs")
        self._side.execute("DELETE FROM pairing")
        self._side.execute("INSERT INTO pairing VALUES (?)", (token,))
        self._side.commit()
        self.db["meta"].replace_one({"_id": "publisher"}, {"token": token}, upsert=True)

    def close(self) -> None:
        self._side.close()

    def sync(
        self, coll: str, docs: Iterable[dict[str, Any]], *, delete_missing: bool = True
    ) -> dict[str, int]:
        """Make ``coll`` hold ``docs`` (string _ids). With ``delete_missing=False``,
        documents absent from ``docs`` are left alone."""
        from pymongo import ReplaceOne

        target = self.db[coll]
        known = dict(self._side.execute("SELECT id, hash FROM docs WHERE coll = ?", (coll,)))
        if not known and delete_missing:
            # No local record (first run or lost cache): learn what is there, so stale
            # documents still get removed.
            known = {d["_id"]: "" for d in target.find({}, {"_id": 1})}
        seen: set[str] = set()
        batch: list[tuple[str, str, dict[str, Any]]] = []
        written = 0

        def flush() -> None:
            nonlocal written
            if not batch:
                return
            target.bulk_write(
                [ReplaceOne({"_id": i}, d, upsert=True) for i, _, d in batch], ordered=False
            )
            # Recorded only after the write succeeded, so a failure is retried next run.
            self._side.executemany(
                "INSERT OR REPLACE INTO docs VALUES (?, ?, ?)", [(coll, i, h) for i, h, _ in batch]
            )
            self._side.commit()
            written += len(batch)
            batch.clear()

        for doc in docs:
            seen.add(doc["_id"])
            digest = _digest(doc)
            if known.get(doc["_id"]) != digest:
                batch.append((doc["_id"], digest, doc))
                if len(batch) >= _BATCH:
                    flush()
        flush()

        gone = [i for i in known if i not in seen]
        if gone:
            for start in range(0, len(gone), _BATCH):
                chunk = gone[start : start + _BATCH]
                if delete_missing:
                    target.delete_many({"_id": {"$in": chunk}})
                self._side.executemany(
                    "DELETE FROM docs WHERE coll = ? AND id = ?", [(coll, i) for i in chunk]
                )
            self._side.commit()
        return {
            "written": written,
            "total": len(seen),
            "removed": len(gone) if delete_missing else 0,
        }


def used_mb(db: Any) -> float:
    """Data + index size, the figure Atlas counts against the M0 cap."""
    s = db.command("dbStats")
    return (s["dataSize"] + s["indexSize"]) / 1e6


def drop_news_before(db: Any, cutoff: datetime) -> int:
    return db["news"].delete_many({"p": {"$lt": cutoff}}).deleted_count
