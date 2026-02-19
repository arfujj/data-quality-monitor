from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, Dataset, Run, Alert, CheckResult
from app.runner import _handle_incident_alerts


def _make_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)


def _make_run(db, dataset, status):
    run = Run(dataset_id=dataset.id, status=status, started_at=datetime.utcnow())
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def test_pass_to_fail_creates_alert_and_notifies(monkeypatch):
    SessionLocal = _make_db()
    db = SessionLocal()
    dataset = Dataset(name="orders", table_name="public.orders")
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    notified = {"count": 0}

    def fake_notify(alert, dataset_arg, run, failing_results):
        notified["count"] += 1

    monkeypatch.setattr("app.runner.send_notifications", fake_notify)

    run = _make_run(db, dataset, "FAIL")
    failing = [CheckResult(check_type="freshness", status="FAIL")]

    _handle_incident_alerts(db, dataset, run, failing)

    alert = db.query(Alert).filter(Alert.dataset_id == dataset.id).first()
    assert alert is not None
    assert alert.status == "OPEN"
    assert notified["count"] == 1


def test_fail_same_signature_does_not_notify(monkeypatch):
    SessionLocal = _make_db()
    db = SessionLocal()
    dataset = Dataset(name="orders", table_name="public.orders")
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    notified = {"count": 0}

    def fake_notify(alert, dataset_arg, run, failing_results):
        notified["count"] += 1

    monkeypatch.setattr("app.runner.send_notifications", fake_notify)

    run1 = _make_run(db, dataset, "FAIL")
    failing = [CheckResult(check_type="freshness", status="FAIL")]
    _handle_incident_alerts(db, dataset, run1, failing)

    run2 = _make_run(db, dataset, "FAIL")
    _handle_incident_alerts(db, dataset, run2, failing)

    assert notified["count"] == 1


def test_fail_signature_change_notifies(monkeypatch):
    SessionLocal = _make_db()
    db = SessionLocal()
    dataset = Dataset(name="orders", table_name="public.orders")
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    notified = {"count": 0}

    def fake_notify(alert, dataset_arg, run, failing_results):
        notified["count"] += 1

    monkeypatch.setattr("app.runner.send_notifications", fake_notify)

    run1 = _make_run(db, dataset, "FAIL")
    failing1 = [CheckResult(check_type="freshness", status="FAIL")]
    _handle_incident_alerts(db, dataset, run1, failing1)

    run2 = _make_run(db, dataset, "FAIL")
    failing2 = [CheckResult(check_type="null_rate", status="FAIL")]
    _handle_incident_alerts(db, dataset, run2, failing2)

    assert notified["count"] == 2


def test_fail_to_pass_resolves_alert(monkeypatch):
    SessionLocal = _make_db()
    db = SessionLocal()
    dataset = Dataset(name="orders", table_name="public.orders")
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    monkeypatch.setattr("app.runner.send_notifications", lambda *args, **kwargs: None)

    run1 = _make_run(db, dataset, "FAIL")
    failing = [CheckResult(check_type="freshness", status="FAIL")]
    _handle_incident_alerts(db, dataset, run1, failing)

    run2 = _make_run(db, dataset, "SUCCESS")
    _handle_incident_alerts(db, dataset, run2, [])

    alert = db.query(Alert).filter(Alert.dataset_id == dataset.id).first()
    assert alert.status == "RESOLVED"
