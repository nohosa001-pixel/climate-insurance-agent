"""
Lightweight Thread-Safe SQLite Persistence for Trade Climate Oracle Subsystem.
Preserves circuit breaker state, security audit logs, and cryptographic oracle proofs across restarts.
"""

import json
import os
import sqlite3
import threading
from typing import Any, Dict, List, Optional


class OracleStateStore:
    """Thread-safe SQLite store for operational durability."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            data_dir = os.path.join(base_dir, "data")
            os.makedirs(data_dir, exist_ok=True)
            db_path = os.path.join(data_dir, "trade_oracle.db")
        elif db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)

        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS circuit_breaker (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    active INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    tripped_at TEXT
                )
                """
            )
            cur.execute(
                """
                INSERT OR IGNORE INTO circuit_breaker (id, active, reason, tripped_at)
                VALUES (1, 0, '', NULL)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    audit_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    is_approved INTEGER NOT NULL,
                    risk_score REAL NOT NULL,
                    verdict TEXT NOT NULL,
                    details_json TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS oracle_proofs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    proof_hash TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    asset_type TEXT NOT NULL,
                    commodity TEXT NOT NULL,
                    hazard_type TEXT NOT NULL,
                    severity_score REAL NOT NULL,
                    trade_action TEXT NOT NULL,
                    eudr_compliant INTEGER NOT NULL,
                    bft_verified INTEGER NOT NULL,
                    source_mode TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    def load_circuit_breaker(self) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT active, reason, tripped_at FROM circuit_breaker WHERE id = 1"
            ).fetchone()
            if not row:
                return {"active": False, "reason": "", "tripped_at": None}
            return {
                "active": bool(row["active"]),
                "reason": row["reason"],
                "tripped_at": row["tripped_at"],
            }

    def save_circuit_breaker(self, active: bool, reason: str, tripped_at: Optional[str]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE circuit_breaker SET active = ?, reason = ?, tripped_at = ? WHERE id = 1",
                (1 if active else 0, reason, tripped_at),
            )
            self._conn.commit()

    def record_audit_log(self, record: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO audit_logs
                (audit_id, timestamp, action_type, is_approved, risk_score, verdict, details_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["audit_id"],
                    record["timestamp"],
                    record["action_type"],
                    1 if record["is_approved"] else 0,
                    float(record["risk_score"]),
                    record["verdict"],
                    json.dumps(record.get("details", {}), default=str),
                ),
            )
            self._conn.commit()

    def get_recent_audit_logs(self, limit: int = 40) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT audit_id, timestamp, action_type, is_approved, risk_score, verdict, details_json
                FROM audit_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [
                {
                    "audit_id": r["audit_id"],
                    "timestamp": r["timestamp"],
                    "action_type": r["action_type"],
                    "is_approved": bool(r["is_approved"]),
                    "risk_score": r["risk_score"],
                    "verdict": r["verdict"],
                    "details": json.loads(r["details_json"]),
                }
                for r in rows
            ]

    def record_oracle_proof(self, assessment: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO oracle_proofs
                (proof_hash, asset_id, asset_type, commodity, hazard_type, severity_score,
                 trade_action, eudr_compliant, bft_verified, source_mode, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    assessment["oracle_proof"],
                    assessment["asset_id"],
                    assessment["asset_type"],
                    assessment["commodity"],
                    assessment["hazard_type"],
                    float(assessment["severity_score"]),
                    assessment["trade_action"],
                    1 if assessment["eudr_compliant"] else 0,
                    1 if assessment["bft_verified"] else 0,
                    assessment["source_mode"],
                    assessment["timestamp"],
                ),
            )
            self._conn.commit()

    def get_recent_proofs(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT proof_hash, asset_id, asset_type, commodity, hazard_type, severity_score,
                       trade_action, eudr_compliant, bft_verified, source_mode, timestamp
                FROM oracle_proofs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [
                {
                    "oracle_proof": r["proof_hash"],
                    "asset_id": r["asset_id"],
                    "asset_type": r["asset_type"],
                    "commodity": r["commodity"],
                    "hazard_type": r["hazard_type"],
                    "severity_score": r["severity_score"],
                    "trade_action": r["trade_action"],
                    "eudr_compliant": bool(r["eudr_compliant"]),
                    "bft_verified": bool(r["bft_verified"]),
                    "source_mode": r["source_mode"],
                    "timestamp": r["timestamp"],
                }
                for r in rows
            ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
