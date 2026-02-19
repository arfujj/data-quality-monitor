from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.checks.core import CheckOutcome
from app.models import Base, Dataset
from app.runner import run_dataset_checks


def _make_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)


def test_run_status_fails_when_any_check_fails(monkeypatch):
    SessionLocal = _make_db()
    db = SessionLocal()
    dataset = Dataset(name="orders", table_name="public.orders", timestamp_col="updated_at")
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    outcomes = [
        (CheckOutcome("PASS", "0", "1", "ok"), "sql1"),
        (CheckOutcome("FAIL", "0", "1", "bad"), "sql2"),
    ]

    def fake_run_single_check(connector, dataset_arg, check, now):
        return outcomes.pop(0)

    monkeypatch.setattr("app.runner._run_single_check", fake_run_single_check)
    monkeypatch.setattr("app.runner.get_postgres_connector_from_env", lambda: object())

    config = {
        "name": "orders",
        "table": "public.orders",
        "checks": [{"type": "freshness"}, {"type": "null_rate"}],
    }

    run = run_dataset_checks(dataset, config, db)

    assert run.status == "FAIL"
    db.refresh(dataset)
    assert dataset.latest_status == "FAIL"
    assert dataset.latest_run_id == run.id


def test_dataset_latest_status_matches_latest_run(monkeypatch):
    SessionLocal = _make_db()
    db = SessionLocal()
    dataset = Dataset(name="orders", table_name="public.orders", timestamp_col="updated_at")
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    outcomes = [
        (CheckOutcome("PASS", "0", "1", "ok"), "sql1"),
        (CheckOutcome("PASS", "0", "1", "ok"), "sql2"),
        (CheckOutcome("FAIL", "0", "1", "bad"), "sql3"),
    ]

    def fake_run_single_check(connector, dataset_arg, check, now):
        return outcomes.pop(0)

    monkeypatch.setattr("app.runner._run_single_check", fake_run_single_check)
    monkeypatch.setattr("app.runner.get_postgres_connector_from_env", lambda: object())

    config = {
        "name": "orders",
        "table": "public.orders",
        "checks": [{"type": "freshness"}],
    }

    first_run = run_dataset_checks(dataset, config, db)
    assert first_run.status == "SUCCESS"
    db.refresh(dataset)
    assert dataset.latest_status == "SUCCESS"

    second_run = run_dataset_checks(dataset, config, db)
    assert second_run.status == "FAIL"
    db.refresh(dataset)
    assert dataset.latest_status == "FAIL"
    assert dataset.latest_run_id == second_run.id


def test_run_status_success_with_skip(monkeypatch):
    SessionLocal = _make_db()
    db = SessionLocal()
    dataset = Dataset(name="orders", table_name="public.orders", timestamp_col="updated_at")
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    outcomes = [
        (CheckOutcome("PASS", "0", "1", "ok"), "sql1"),
        (CheckOutcome("SKIP", "0", "1", "skip"), "sql2"),
    ]

    def fake_run_single_check(connector, dataset_arg, check, now):
        return outcomes.pop(0)

    monkeypatch.setattr("app.runner._run_single_check", fake_run_single_check)
    monkeypatch.setattr("app.runner.get_postgres_connector_from_env", lambda: object())

    config = {
        "name": "orders",
        "table": "public.orders",
        "checks": [{"type": "freshness"}, {"type": "row_count_anomaly"}],
    }

    run = run_dataset_checks(dataset, config, db)
    assert run.status == "SUCCESS"
