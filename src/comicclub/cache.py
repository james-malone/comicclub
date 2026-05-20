"""SQLite cache for scan results.

Keyed on (abs_path, size, mtime_ns). Stores the full ComicReport as JSON
so the schema can evolve without migrations — bump SCHEMA_VERSION and the
cache repopulates lazily.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from .analyze import ComicReport, analyze_archive

SCHEMA_VERSION = 4


class ReportCache:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the CLI uses a ThreadPoolExecutor for
        # parallel scans. We serialize all access through _lock.
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS reports (
                    path        TEXT PRIMARY KEY,
                    size        INTEGER NOT NULL,
                    mtime_ns    INTEGER NOT NULL,
                    schema_ver  INTEGER NOT NULL,
                    report_json TEXT    NOT NULL
                )
            """)
            self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def get(self, path: Path) -> ComicReport | None:
        stat = path.stat()
        with self._lock:
            row = self._conn.execute(
                "SELECT size, mtime_ns, schema_ver, report_json FROM reports WHERE path = ?",
                (str(path.resolve()),),
            ).fetchone()
        if row is None:
            return None
        size, mtime_ns, schema_ver, report_json = row
        if size != stat.st_size or mtime_ns != stat.st_mtime_ns or schema_ver != SCHEMA_VERSION:
            return None
        return ComicReport(**json.loads(report_json))

    def put(self, path: Path, report: ComicReport) -> None:
        stat = path.stat()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO reports VALUES (?, ?, ?, ?, ?)",
                (
                    str(path.resolve()),
                    stat.st_size,
                    stat.st_mtime_ns,
                    SCHEMA_VERSION,
                    json.dumps(report.to_dict()),
                ),
            )
            self._conn.commit()

    def all_reports(self) -> list[ComicReport]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT report_json FROM reports WHERE schema_ver = ?",
                (SCHEMA_VERSION,),
            ).fetchall()
        return [ComicReport(**json.loads(r[0])) for r in rows]

    def prune_missing(self) -> int:
        """Remove cache entries whose underlying file no longer exists."""
        with self._lock:
            rows = self._conn.execute("SELECT path FROM reports").fetchall()
            removed = 0
            for (p,) in rows:
                if not Path(p).exists():
                    self._conn.execute("DELETE FROM reports WHERE path = ?", (p,))
                    removed += 1
            if removed:
                self._conn.commit()
        return removed

    def get_or_compute(self, path: Path, *, include_pages: bool = True) -> tuple[ComicReport, bool]:
        """Return (report, was_cached)."""
        cached = self.get(path)
        if cached is not None:
            return cached, True
        report = analyze_archive(path, include_pages=include_pages)
        self.put(path, report)
        return report, False
