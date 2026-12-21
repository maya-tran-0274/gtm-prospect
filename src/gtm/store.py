"""Run store: SQLite per run plus a page-text cache (ARCHITECTURE.md §3.2).

Local state is the source of truth; Google Sheets is a downstream sink.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS queries (
    id INTEGER PRIMARY KEY, text TEXT, dims TEXT, allowed INTEGER, blocked_term TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS search_results (
    query_id INTEGER PRIMARY KEY, provider TEXT, payload TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS candidates (
    domain TEXT PRIMARY KEY, payload TEXT, status TEXT, note TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS pages (
    url TEXT PRIMARY KEY, domain TEXT, final_url TEXT, text_sha256 TEXT, fetched_at TEXT);
CREATE TABLE IF NOT EXISTS prospects (
    prospect_id TEXT PRIMARY KEY, domain TEXT, status TEXT, payload TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, stage TEXT, level TEXT, message TEXT, data TEXT, created_at TEXT);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RunStore:
    def __init__(self, run_dir: Path):
        self.run_dir = run_dir
        self.pages_dir = run_dir / "pages"
        self.pages_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(run_dir / "store.sqlite")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    # -- meta / events
    def set_meta(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value)))
        self.db.commit()

    def get_meta(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def log(self, stage: str, message: str, level: str = "info", **data) -> None:
        self.db.execute(
            "INSERT INTO events (stage, level, message, data, created_at) VALUES (?,?,?,?,?)",
            (stage, level, message, json.dumps(data, default=str), now()),
        )
        self.db.commit()
        print(f"[{stage}] {level.upper() if level != 'info' else ''}{' ' if level != 'info' else ''}{message}")

    def events(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM events ORDER BY id")]

    # -- queries
    def add_query(self, text: str, dims: dict, allowed: bool, blocked_term: str = "") -> int:
        cur = self.db.execute(
            "INSERT INTO queries (text, dims, allowed, blocked_term, created_at) VALUES (?,?,?,?,?)",
            (text, json.dumps(dims), int(allowed), blocked_term, now()),
        )
        self.db.commit()
        return cur.lastrowid

    def queries(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM queries ORDER BY id")]

    def save_search_result(self, query_id: int, provider: str, payload: BaseModel) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO search_results VALUES (?,?,?,?)",
            (query_id, provider, payload.model_dump_json(), now()),
        )
        self.db.commit()

    def search_result(self, query_id: int) -> str | None:
        row = self.db.execute("SELECT payload FROM search_results WHERE query_id=?", (query_id,)).fetchone()
        return row["payload"] if row else None

    # -- candidates
    def has_candidate(self, domain: str) -> bool:
        return self.db.execute("SELECT 1 FROM candidates WHERE domain=?", (domain,)).fetchone() is not None

    def add_candidate(self, domain: str, payload: BaseModel) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO candidates VALUES (?,?,?,?,?)",
            (domain, payload.model_dump_json(), "new", "", now()),
        )
        self.db.commit()

    def set_candidate_status(self, domain: str, status: str, note: str = "") -> None:
        self.db.execute("UPDATE candidates SET status=?, note=? WHERE domain=?", (status, note, domain))
        self.db.commit()

    def candidates(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self.db.execute("SELECT * FROM candidates WHERE status=? ORDER BY created_at", (status,))
        else:
            rows = self.db.execute("SELECT * FROM candidates ORDER BY created_at")
        return [dict(r) for r in rows]

    # -- pages (content-addressed cache)
    def save_page(self, url: str, domain: str, final_url: str, text: str) -> str:
        sha = hashlib.sha256(text.encode()).hexdigest()
        (self.pages_dir / f"{sha}.txt").write_text(text)
        self.db.execute("INSERT OR REPLACE INTO pages VALUES (?,?,?,?,?)", (url, domain, final_url, sha, now()))
        self.db.commit()
        return sha

    def page_text(self, url: str) -> str | None:
        row = self.db.execute(
            "SELECT text_sha256 FROM pages WHERE url=? OR final_url=?", (url, url)
        ).fetchone()
        if not row:
            return None
        return (self.pages_dir / f"{row['text_sha256']}.txt").read_text()

    def pages_for_domain(self, domain: str) -> dict[str, str]:
        rows = self.db.execute("SELECT final_url, text_sha256 FROM pages WHERE domain=?", (domain,))
        return {r["final_url"]: (self.pages_dir / f"{r['text_sha256']}.txt").read_text() for r in rows}

    # -- prospects
    def save_prospect(self, prospect: BaseModel, prospect_id: str, domain: str, status: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO prospects VALUES (?,?,?,?,?)",
            (prospect_id, domain, status, prospect.model_dump_json(), now()),
        )
        self.db.commit()

    def prospects(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM prospects ORDER BY created_at")]
