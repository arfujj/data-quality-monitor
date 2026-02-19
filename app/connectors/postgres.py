import os
from typing import Any
from sqlalchemy import create_engine, text

from app.connectors.base import BaseConnector


class PostgresConnector(BaseConnector):
    def __init__(self, database_url: str):
        self.engine = create_engine(database_url)

    def execute_scalar(self, sql: str) -> Any:
        with self.engine.connect() as conn:
            result = conn.execute(text(sql))
            row = result.first()
            if row is None:
                return None
            return row[0]

    def execute_row(self, sql: str) -> dict[str, Any]:
        with self.engine.connect() as conn:
            result = conn.execute(text(sql))
            row = result.first()
            if row is None:
                return {}
            return dict(row._mapping)

    def execute_rows(self, sql: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            result = conn.execute(text(sql))
            return [dict(row) for row in result.mappings().all()]


def get_postgres_connector_from_env() -> PostgresConnector:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL is required to connect to the source database")
    return PostgresConnector(database_url)
