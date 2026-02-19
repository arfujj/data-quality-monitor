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
                created_at TEXT NOT NULL
            )
            """
        )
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
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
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
            "SELECT id, original_filename, dataset_name, table_name, row_count, columns_json, created_at FROM uploads WHERE id = ?",
            (upload_id,),
        ).fetchone()
        if row is None:
            return None
        return dict(row)
