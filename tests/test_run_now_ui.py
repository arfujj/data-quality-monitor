import os

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base, get_db
from app.main import app
from app.models import Dataset, Run


def _setup_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=engine)
    return TestingSessionLocal


def test_run_now_returns_run_id_and_ui_redirect(monkeypatch):
    TestingSessionLocal = _setup_db()

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides = {}
    app.dependency_overrides[get_db] = override_get_db

    db = TestingSessionLocal()
    dataset = Dataset(name="orders", table_name="public.orders", timestamp_col="updated_at")
    db.add(dataset)
    db.commit()
    db.refresh(dataset)
    db.close()

    app.state.config_map = {
        "orders": {
            "name": "orders",
            "table": "public.orders",
            "checks": [{"type": "freshness"}],
        }
    }

    def fake_run_dataset_checks(dataset_arg, cfg, db_session):
        run = Run(dataset_id=dataset_arg.id, status="SUCCESS")
        db_session.add(run)
        db_session.commit()
        db_session.refresh(run)
        return run

    monkeypatch.setattr("app.main.run_dataset_checks", fake_run_dataset_checks)

    client = TestClient(app)
    try:
        response = client.post(f"/datasets/{dataset.id}/run-now")
        assert response.status_code == 200
        payload = response.json()
        assert "run_id" in payload

        page = client.get(f"/datasets/{dataset.id}")
        assert page.status_code == 200
        assert "window.location.href = `/runs/" in page.text
    finally:
        app.dependency_overrides = {}
