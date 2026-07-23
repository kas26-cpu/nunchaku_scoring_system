"""SQLite audit trail and optional raw-packet recorder."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .scoring import Decision, ScoringConfig


class AuditStore:
    """Small, dependency-free persistent store.

    Scoring decisions are written to SQLite; high-rate raw sensor packets are
    optionally saved to a newline-delimited JSON recording instead, avoiding a
    database transaction per IMU frame.
    """

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.recording_dir = self.base_dir / "recordings"
        self.recording_dir.mkdir(exist_ok=True)
        self.export_dir = self.base_dir / "exports"
        self.export_dir.mkdir(exist_ok=True)
        self._lock = threading.RLock()
        self.connection = sqlite3.connect(self.base_dir / "nunchaku.sqlite3", check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self._create_schema()
        self.match_id = self.start_match(ScoringConfig())
        self._raw_file = None
        self.record_raw = False

    def _create_schema(self) -> None:
        with self.connection:
            self.connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS matches (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    ended_at TEXT,
                    config_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS decisions (
                    id TEXT PRIMARY KEY,
                    match_id TEXT NOT NULL,
                    at_ms REAL NOT NULL,
                    kind TEXT NOT NULL,
                    team INTEGER,
                    points INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    authority TEXT NOT NULL,
                    exchange_id TEXT,
                    evidence_json TEXT NOT NULL,
                    undone INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(match_id) REFERENCES matches(id)
                );
                CREATE INDEX IF NOT EXISTS idx_decisions_match ON decisions(match_id, at_ms);
                """
            )

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def start_match(self, config: ScoringConfig) -> str:
        match_id = uuid.uuid4().hex
        with self._lock, self.connection:
            self.connection.execute(
                "INSERT INTO matches (id, created_at, config_json) VALUES (?, ?, ?)",
                (match_id, self._utc_now(), json.dumps(asdict(config), ensure_ascii=False)),
            )
        self.match_id = match_id
        return match_id

    def mark_started(self, config: ScoringConfig) -> None:
        with self._lock, self.connection:
            self.connection.execute(
                "UPDATE matches SET started_at = COALESCE(started_at, ?), config_json = ? WHERE id = ?",
                (self._utc_now(), json.dumps(asdict(config), ensure_ascii=False), self.match_id),
            )

    def update_match_config(self, config: ScoringConfig) -> None:
        with self._lock, self.connection:
            self.connection.execute(
                "UPDATE matches SET config_json = ? WHERE id = ?",
                (json.dumps(asdict(config), ensure_ascii=False), self.match_id),
            )

    def mark_finished(self) -> None:
        with self._lock, self.connection:
            self.connection.execute("UPDATE matches SET ended_at = ? WHERE id = ?", (self._utc_now(), self.match_id))

    def record_decision(self, decision: Decision) -> None:
        with self._lock, self.connection:
            self.connection.execute(
                """
                INSERT OR REPLACE INTO decisions
                (id, match_id, at_ms, kind, team, points, reason, authority, exchange_id, evidence_json, undone)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision.id,
                    self.match_id,
                    decision.at_ms,
                    decision.kind,
                    int(decision.team) if decision.team is not None else None,
                    decision.points,
                    decision.reason,
                    decision.authority,
                    decision.exchange_id,
                    json.dumps(decision.evidence, ensure_ascii=False),
                    int(decision.undone),
                ),
            )

    def update_undo(self, decision: Decision) -> None:
        with self._lock, self.connection:
            self.connection.execute("UPDATE decisions SET undone = ? WHERE id = ?", (int(decision.undone), decision.id))

    def set_raw_recording(self, enabled: bool) -> bool:
        with self._lock:
            if enabled and self._raw_file is None:
                path = self.recording_dir / f"{self.match_id}.ndjson"
                self._raw_file = path.open("a", encoding="utf-8", buffering=1)
            elif not enabled and self._raw_file is not None:
                self._raw_file.close()
                self._raw_file = None
            self.record_raw = enabled
            return self.record_raw

    def record_packet(self, record: dict[str, Any]) -> None:
        with self._lock:
            if self._raw_file is not None:
                self._raw_file.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")

    def export_current_match(self) -> Path:
        with self._lock:
            match = self.connection.execute("SELECT * FROM matches WHERE id = ?", (self.match_id,)).fetchone()
            rows = self.connection.execute(
                "SELECT * FROM decisions WHERE match_id = ? ORDER BY at_ms", (self.match_id,)
            ).fetchall()
            export = {
                "match": dict(match) if match else {},
                "decisions": [
                    {
                        **dict(row),
                        "evidence": json.loads(row["evidence_json"]),
                    }
                    for row in rows
                ],
            }
            path = self.export_dir / f"match-{self.match_id[:10]}.json"
            path.write_text(json.dumps(export, ensure_ascii=False, indent=2), encoding="utf-8")
            return path

    def close(self) -> None:
        with self._lock:
            if self._raw_file is not None:
                self._raw_file.close()
            self.connection.close()
