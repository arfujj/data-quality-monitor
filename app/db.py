import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, DeclarativeBase


def _default_sqlite_url() -> str:
    return "sqlite:///./data_quality.db"


class Base(DeclarativeBase):
    pass


def get_engine():
    database_url = os.getenv("APP_DATABASE_URL") or os.getenv("DATABASE_URL") or _default_sqlite_url()
    connect_args = {}
    if database_url.startswith("sqlite"):
        connect_args = {"check_same_thread": False}
    return create_engine(database_url, connect_args=connect_args)


ENGINE = get_engine()
SessionLocal = sessionmaker(bind=ENGINE, autoflush=False, autocommit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
