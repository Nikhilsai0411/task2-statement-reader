"""SQLite persistence layer with content-based deduplication for normalized statements."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .validator import NormalizedStatement


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path: str | Path) -> None:
    """Create statements and normalized statement_rows tables if absent."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS statements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                file_hash TEXT NOT NULL UNIQUE,
                content_hash TEXT NOT NULL UNIQUE,
                headers_json TEXT NOT NULL,
                mapping_json TEXT NOT NULL,
                attempts_used INTEGER NOT NULL,
                detected_order TEXT NOT NULL,
                row_count INTEGER NOT NULL,
                uploaded_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS statement_rows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                statement_id INTEGER NOT NULL REFERENCES statements(id) ON DELETE CASCADE,
                row_order INTEGER NOT NULL,
                txn_date TEXT NOT NULL,
                value_date TEXT,
                narration TEXT NOT NULL,
                reference TEXT,
                debit TEXT NOT NULL,
                credit TEXT NOT NULL,
                balance TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_statement_rows_order
                ON statement_rows (statement_id, row_order);
            """
        )


def find_duplicate_statement(
    db_path: str | Path,
    *,
    file_hash: str,
    content_hash: str | None = None,
) -> dict[str, object] | None:
    """Check if an identical statement (by file bytes or normalized content) was already saved."""
    init_db(db_path)
    with _connect(db_path) as conn:
        if content_hash:
            row = conn.execute(
                """
                SELECT id, filename, row_count, uploaded_at
                FROM statements
                WHERE file_hash = ? OR content_hash = ?
                LIMIT 1
                """,
                (file_hash, content_hash),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT id, filename, row_count, uploaded_at
                FROM statements
                WHERE file_hash = ?
                LIMIT 1
                """,
                (file_hash,),
            ).fetchone()
    return dict(row) if row is not None else None


def save_statement(db_path: str | Path, statement: NormalizedStatement) -> tuple[int, bool, dict[str, object] | None]:
    """Persist a validated statement unless an identical one already exists.

    Returns ``(statement_id, is_duplicate, existing_meta)``.
    """
    init_db(db_path)
    duplicate = find_duplicate_statement(
        db_path,
        file_hash=statement.file_hash,
        content_hash=statement.content_hash,
    )
    if duplicate is not None:
        return int(duplicate["id"]), True, duplicate

    uploaded_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO statements (
                filename, file_hash, content_hash, headers_json, mapping_json,
                attempts_used, detected_order, row_count, uploaded_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                statement.filename,
                statement.file_hash,
                statement.content_hash,
                json.dumps(statement.headers),
                json.dumps(statement.mapping),
                statement.attempts_used,
                statement.detected_order,
                len(statement.transactions),
                uploaded_at,
            ),
        )
        statement_id = int(cursor.lastrowid)

        conn.executemany(
            """
            INSERT INTO statement_rows (
                statement_id, row_order, txn_date, value_date,
                narration, reference, debit, credit, balance
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    statement_id,
                    txn.row_order,
                    txn.txn_date,
                    txn.value_date,
                    txn.narration,
                    txn.reference,
                    f"{txn.debit:.2f}",
                    f"{txn.credit:.2f}",
                    f"{txn.balance:.2f}" if txn.balance is not None else None,
                )
                for txn in statement.transactions
            ],
        )
        conn.commit()
    return statement_id, False, None


def list_statements(db_path: str | Path) -> list[dict[str, object]]:
    """Return metadata for all successfully stored statements, newest upload first."""
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, filename, file_hash, content_hash, headers_json, mapping_json,
                   attempts_used, detected_order, row_count, uploaded_at
            FROM statements
            ORDER BY id DESC
            """
        ).fetchall()

    results: list[dict[str, object]] = []
    for row in rows:
        item = dict(row)
        item["headers"] = json.loads(item.pop("headers_json"))
        item["mapping"] = json.loads(item.pop("mapping_json"))
        results.append(item)
    return results


def get_statement_with_rows(db_path: str | Path, statement_id: int) -> dict[str, object] | None:
    """Return one stored statement and its ordered normalized rows."""
    init_db(db_path)
    with _connect(db_path) as conn:
        meta = conn.execute(
            """
            SELECT id, filename, file_hash, content_hash, headers_json, mapping_json,
                   attempts_used, detected_order, row_count, uploaded_at
            FROM statements
            WHERE id = ?
            """,
            (statement_id,),
        ).fetchone()
        if meta is None:
            return None

        txns = conn.execute(
            """
            SELECT row_order, txn_date, value_date, narration, reference,
                   debit, credit, balance
            FROM statement_rows
            WHERE statement_id = ?
            ORDER BY row_order ASC
            """,
            (statement_id,),
        ).fetchall()

    data = dict(meta)
    data["headers"] = json.loads(data.pop("headers_json"))
    data["mapping"] = json.loads(data.pop("mapping_json"))
    data["rows"] = [dict(r) for r in txns]
    return data


def list_all_rows(db_path: str | Path) -> list[dict[str, object]]:
    """Return all rows stored across all statements in the common table."""
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT r.id, r.statement_id, s.filename, r.row_order,
                   r.txn_date, r.value_date, r.narration, r.reference,
                   r.debit, r.credit, r.balance
            FROM statement_rows r
            JOIN statements s ON s.id = r.statement_id
            ORDER BY r.statement_id ASC, r.row_order ASC
            """
        ).fetchall()
    return [dict(r) for r in rows]
