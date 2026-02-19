from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base, get_db
from app.main import app
from app.models import Dataset, Run, CheckResult


def _setup_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=engine)
    return TestingSessionLocal


def test_run_events_payload():
    TestingSessionLocal = _setup_db()

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides = {get_db: override_get_db}

    db = TestingSessionLocal()
    dataset = Dataset(name="orders", table_name="public.orders")
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    run = Run(dataset_id=dataset.id, status="RUNNING", started_at=datetime.utcnow())
    db.add(run)
    db.commit()
    db.refresh(run)

    check = CheckResult(
        run_id=run.id,
        check_type="freshness",
        status="PASS",
        message="ok",
        started_at=datetime.utcnow(),
        finished_at=datetime.utcnow() + timedelta(seconds=1),
        duration_ms=1000,
    )
    db.add(check)
    db.commit()

    client = TestClient(app)
    response = client.get(f"/runs/{run.id}/events")
    assert response.status_code == 200
    payload = response.json()
    assert payload["run"]["id"] == run.id
    assert payload["checks"][0]["name"] == "freshness"

    app.dependency_overrides = {}


def test_run_events_diff_vs_previous_run():
    TestingSessionLocal = _setup_db()

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides = {get_db: override_get_db}

    db = TestingSessionLocal()
    dataset = Dataset(name="orders", table_name="public.orders")
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    previous_run = Run(dataset_id=dataset.id, status="FAIL", started_at=datetime.utcnow())
    db.add(previous_run)
    db.commit()
    db.refresh(previous_run)
    db.add(
        CheckResult(
            run_id=previous_run.id,
            check_type="freshness",
            status="FAIL",
            value="10",
            message="old fail",
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow() + timedelta(seconds=1),
            duration_ms=1000,
        )
    )
    db.add(
        CheckResult(
            run_id=previous_run.id,
            check_type="null_rate",
            status="FAIL",
            value="0.2",
            message="old fail",
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow() + timedelta(seconds=1),
            duration_ms=1000,
        )
    )
    db.commit()

    current_run = Run(dataset_id=dataset.id, status="FAIL", started_at=datetime.utcnow())
    db.add(current_run)
    db.commit()
    db.refresh(current_run)
    db.add(
        CheckResult(
            run_id=current_run.id,
            check_type="freshness",
            status="FAIL",
            value="20",
            message="still failing",
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow() + timedelta(seconds=1),
            duration_ms=1000,
        )
    )
    db.add(
        CheckResult(
            run_id=current_run.id,
            check_type="null_rate",
            status="PASS",
            value="0.0",
            message="resolved",
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow() + timedelta(seconds=1),
            duration_ms=1000,
        )
    )
    db.add(
        CheckResult(
            run_id=current_run.id,
            check_type="uniqueness",
            status="FAIL",
            value="0.8",
            message="new fail",
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow() + timedelta(seconds=1),
            duration_ms=1000,
        )
    )
    db.commit()

    client = TestClient(app)
    response = client.get(f"/runs/{current_run.id}/events")
    assert response.status_code == 200
    payload = response.json()
    assert payload["run"]["previous_run_id"] == previous_run.id

    checks = {check["name"]: check for check in payload["checks"]}
    assert checks["freshness"]["diff_status"] == "REGRESSION"
    assert checks["null_rate"]["diff_status"] == "RESOLVED"
    assert checks["uniqueness"]["diff_status"] == "NEW_FAIL"

    app.dependency_overrides = {}
