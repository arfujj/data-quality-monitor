from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any


AUTH_DB = Path("auth.db")
ROLES = {"ADMIN", "EDITOR", "VIEWER"}


def _hash_password(password: str, salt: bytes | None = None) -> str:
    if not password:
        raise ValueError("Password is required")
    if salt is None:
        salt = os.urandom(16)
    iterations = 120_000
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${derived.hex()}"


def _verify_password(password: str, encoded: str) -> bool:
    try:
        algo, iter_str, salt_hex, hash_hex = encoded.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = bytes.fromhex(salt_hex)
    except (ValueError, TypeError):
        return False
    computed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(computed.hex(), hash_hex)


def init_auth_db() -> None:
    with sqlite3.connect(AUTH_DB) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                role TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def create_user(email: str, name: str, role: str, password: str) -> int:
    role_upper = role.upper()
    if role_upper not in ROLES:
        raise ValueError("Invalid role")
    created_at = datetime.utcnow().isoformat()
    with sqlite3.connect(AUTH_DB) as conn:
        cursor = conn.execute(
            """
            INSERT INTO users (email, name, role, password_hash, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (email.strip().lower(), name.strip(), role_upper, _hash_password(password), created_at),
        )
        conn.commit()
        return int(cursor.lastrowid)


def get_user_by_email(email: str) -> dict[str, Any] | None:
    with sqlite3.connect(AUTH_DB) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, email, name, role, password_hash, created_at FROM users WHERE email = ?",
            (email.strip().lower(),),
        ).fetchone()
        return dict(row) if row else None


def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    with sqlite3.connect(AUTH_DB) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, email, name, role, password_hash, created_at FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None


def list_users() -> list[dict[str, Any]]:
    with sqlite3.connect(AUTH_DB) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, email, name, role, created_at FROM users ORDER BY created_at ASC"
        ).fetchall()
        return [dict(row) for row in rows]


def update_user_role(user_id: int, role: str) -> None:
    role_upper = role.upper()
    if role_upper not in ROLES:
        raise ValueError("Invalid role")
    with sqlite3.connect(AUTH_DB) as conn:
        conn.execute("UPDATE users SET role = ? WHERE id = ?", (role_upper, user_id))
        conn.commit()


def authenticate_user(email: str, password: str) -> dict[str, Any] | None:
    user = get_user_by_email(email)
    if user is None:
        return None
    if not _verify_password(password, user["password_hash"]):
        return None
    return {
        "id": user["id"],
        "email": user["email"],
        "name": user["name"],
        "role": user["role"],
        "created_at": user["created_at"],
    }


def ensure_seed_admin_from_env() -> None:
    email = os.getenv("SEED_ADMIN_EMAIL")
    password = os.getenv("SEED_ADMIN_PASSWORD")
    name = os.getenv("SEED_ADMIN_NAME", "Admin User")
    if not email or not password:
        return
    if get_user_by_email(email):
        return
    create_user(email=email, name=name, role="ADMIN", password=password)
