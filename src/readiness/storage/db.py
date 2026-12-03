"""DuckDB storage. One file, opened per job run."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

import duckdb


class Database:
    def __init__(self, path: Path | str = ":memory:", read_only: bool = False) -> None:
        """read_only: for viewers such as the dashboard. Skips the schema update, so
        open the file once normally after upgrading (the morning job does)."""
        if read_only:
            self.con = duckdb.connect(str(path), read_only=True)
            return
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.con = duckdb.connect(str(path))
        self.con.execute(resources.files("readiness.storage").joinpath("schema.sql").read_text())

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- writes -------------------------------------------------------------

    def append_raw(self, athlete_id: str, source: str, endpoint: str, payload: object) -> None:
        self.con.execute(
            "INSERT INTO raw_payloads VALUES (?, ?, ?, ?, ?)",
            [athlete_id, source, endpoint, datetime.now(UTC), json.dumps(payload)],
        )

    def upsert(self, table: str, rows: Sequence[dict]) -> int:
        """Insert or replace rows by primary key. Columns come from the first row."""
        if not rows:
            return 0
        if not table.isidentifier():
            raise ValueError(f"bad table name {table!r}")
        cols = list(rows[0])
        placeholder = f"({', '.join('?' for _ in cols)})"
        # One multi-row statement per chunk: DuckDB's executemany runs row by row.
        for i in range(0, len(rows), 500):
            chunk = rows[i : i + 500]
            sql = (
                f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) "
                f"VALUES {', '.join(placeholder for _ in chunk)}"
            )
            self.con.execute(sql, [r[c] for r in chunk for c in cols])
        return len(rows)

    def set_sync_state(self, athlete_id: str, source: str, resource: str, at: datetime) -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO sync_state VALUES (?, ?, ?, ?)",
            [athlete_id, source, resource, at],
        )

    # --- reads --------------------------------------------------------------

    def last_sync(self, athlete_id: str, source: str, resource: str) -> datetime | None:
        row = self.con.execute(
            "SELECT last_success_at FROM sync_state "
            "WHERE athlete_id = ? AND source = ? AND resource = ?",
            [athlete_id, source, resource],
        ).fetchone()
        return row[0] if row else None

    def query(self, sql: str, params: Iterable | None = None) -> list[dict]:
        cur = self.con.execute(sql, list(params or []))
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]

    def count(self, table: str, athlete_id: str | None = None) -> int:
        if not table.isidentifier():
            raise ValueError(f"bad table name {table!r}")
        if athlete_id is None:
            return self.con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        return self.con.execute(
            f"SELECT count(*) FROM {table} WHERE athlete_id = ?", [athlete_id]
        ).fetchone()[0]
