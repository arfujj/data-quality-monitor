from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any


UPLOAD_METADATA_DB = Path("upload_metadata.db")


def init_upload_metadata_db() -> None:
    with sqlite3.connect(UPLOAD_METADATA_DB) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_filename TEXT NOT NULL,
                dataset_name TEXT NOT NULL,
                table_name TEXT NOT NULL,
                row_count INTEGER NOT NULL,
                columns_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                deleted_at TEXT NULL,
                delete_reason TEXT NULL
            )
            """
        )
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(uploads)").fetchall()
        }
        if "status" not in columns:
            conn.execute("ALTER TABLE uploads ADD COLUMN status TEXT NOT NULL DEFAULT 'ACTIVE'")
        if "deleted_at" not in columns:
            conn.execute("ALTER TABLE uploads ADD COLUMN deleted_at TEXT NULL")
        if "delete_reason" not in columns:
            conn.execute("ALTER TABLE uploads ADD COLUMN delete_reason TEXT NULL")
        conn.commit()


def create_upload_record(
    *,
    original_filename: str,
    dataset_name: str,
    table_name: str,
    row_count: int,
    columns_json: str,
) -> int:
    created_at = datetime.utcnow().isoformat()
    with sqlite3.connect(UPLOAD_METADATA_DB) as conn:
        cursor = conn.execute(
            """
            INSERT INTO uploads (
                original_filename,
                dataset_name,
                table_name,
                row_count,
                columns_json,
                created_at,
                status
            ) VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE')
            """,
            (
                original_filename,
                dataset_name,
                table_name,
                row_count,
                columns_json,
                created_at,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def get_upload_record(upload_id: int) -> dict[str, Any] | None:
    with sqlite3.connect(UPLOAD_METADATA_DB) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, original_filename, dataset_name, table_name, row_count, columns_json, created_at, status, deleted_at, delete_reason FROM uploads WHERE id = ?",
            (upload_id,),
        ).fetchone()
        if row is None:
            return None
        return dict(row)


def list_upload_records(status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    with sqlite3.connect(UPLOAD_METADATA_DB) as conn:
        conn.row_factory = sqlite3.Row
        if status is None:
            rows = conn.execute(
                """
                SELECT id, original_filename, dataset_name, table_name, row_count,
                       columns_json, created_at, status, deleted_at, delete_reason
                FROM uploads
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, original_filename, dataset_name, table_name, row_count,
                       columns_json, created_at, status, deleted_at, delete_reason
                FROM uploads
                WHERE status = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (status, limit),
            ).fetchall()
        return [dict(row) for row in rows]


def list_expired_uploads(cutoff_iso: str) -> list[dict[str, Any]]:
    with sqlite3.connect(UPLOAD_METADATA_DB) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT id, original_filename, dataset_name, table_name, row_count,
                   columns_json, created_at, status, deleted_at, delete_reason
            FROM uploads
            WHERE status = 'ACTIVE' AND created_at < ?
            ORDER BY created_at ASC
            """,
            (cutoff_iso,),
        ).fetchall()
        return [dict(row) for row in rows]


def mark_upload_deleted(upload_id: int, reason: str) -> None:
    deleted_at = datetime.utcnow().isoformat()
    with sqlite3.connect(UPLOAD_METADATA_DB) as conn:
        conn.execute(
            """
            UPDATE uploads
            SET status = 'DELETED', deleted_at = ?, delete_reason = ?
            WHERE id = ?
            """,
            (deleted_at, reason, upload_id),
        )
        conn.commit()
