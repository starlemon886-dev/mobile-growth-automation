from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import List, Set

from .models import OptimizationAction


class AuditStore:
    """SQLite persistence for automated API audit trails, cooldown tracking, and Kill Switch."""

    def __init__(self, db_path: str):
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.db_path = db_path
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS control_flags (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS action_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    platform TEXT NOT NULL,
                    campaign_id TEXT NOT NULL,
                    campaign_name TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    executed INTEGER NOT NULL,
                    dry_run INTEGER NOT NULL,
                    snapshot_json TEXT NOT NULL
                )
                """
            )

    def is_killed(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM control_flags WHERE key = 'kill_switch'").fetchone()
            return bool(row and row[0] == "1")

    def set_killed(self, killed: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO control_flags (key, value, updated_at) VALUES ('kill_switch', ?, ?)",
                ("1" if killed else "0", time.time()),
            )

    def get_flag(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM control_flags WHERE key = ?", (key,)).fetchone()
            return row[0] if row else default

    def set_flag(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO control_flags (key, value, updated_at) VALUES (?, ?, ?)",
                (key, value, time.time()),
            )

    def save_snapshot(self, payload: dict) -> None:
        self.set_flag("latest_snapshot", json.dumps(payload, ensure_ascii=False))

    def load_snapshot(self) -> dict:
        raw = self.get_flag("latest_snapshot", "")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def save_config_overrides(self, overrides: dict) -> None:
        self.set_flag("runtime_config_overrides", json.dumps(overrides, ensure_ascii=False))

    def load_config_overrides(self) -> dict:
        raw = self.get_flag("runtime_config_overrides", "")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def clear_config_overrides(self) -> None:
        self.set_flag("runtime_config_overrides", "{}")

    def record_action(self, action: OptimizationAction, executed: bool, dry_run: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO action_audit
                (created_at, platform, campaign_id, campaign_name, action_type, severity, reason, executed, dry_run, snapshot_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(),
                    action.platform,
                    action.campaign_id,
                    action.campaign_name,
                    action.action_type,
                    action.severity,
                    action.reason,
                    1 if executed else 0,
                    1 if dry_run else 0,
                    json.dumps(action.metrics_snapshot, ensure_ascii=False),
                ),
            )

    def campaigns_in_cooldown(self, cooldown_hours: int) -> Set[str]:
        cutoff = time.time() - cooldown_hours * 3600
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT campaign_id
                FROM action_audit
                WHERE created_at >= ?
                  AND executed = 1
                  AND action_type IN ('ADJUST_BUDGET', 'ADJUST_BID', 'PAUSE_CAMPAIGN')
                """,
                (cutoff,),
            ).fetchall()
            return {r[0] for r in rows}

    def recent_actions(self, limit: int = 10) -> List[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT created_at, platform, campaign_id, campaign_name, action_type, severity, reason, dry_run
                FROM action_audit
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "created_at": r[0],
                "platform": r[1],
                "campaign_id": r[2],
                "campaign_name": r[3],
                "action_type": r[4],
                "severity": r[5],
                "reason": r[6],
                "dry_run": bool(r[7]),
            }
            for r in rows
        ]
