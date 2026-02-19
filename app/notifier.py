from __future__ import annotations

import json
import os
import smtplib
from datetime import datetime
from email.message import EmailMessage

import httpx
from sqlalchemy.orm import Session

from app.models import Alert, CheckResult, Dataset, Run


def send_alerts(db: Session, dataset: Dataset, run: Run, result: CheckResult) -> None:
    webhook_url = os.getenv("ALERT_WEBHOOK_URL")
    if webhook_url:
        _send_webhook(db, webhook_url, dataset, run, result)

    if os.getenv("SMTP_HOST") and os.getenv("SMTP_TO"):
        _send_email(db, dataset, run, result)


def _send_webhook(
    db: Session,
    webhook_url: str,
    dataset: Dataset,
    run: Run,
    result: CheckResult,
) -> None:
    alert = Alert(check_result_id=result.id, channel="webhook")
    db.add(alert)
    db.commit()
    db.refresh(alert)

    payload = {
        "dataset": dataset.name,
        "run_id": run.id,
        "check_type": result.check_type,
        "status": result.status,
        "message": result.message,
        "value": result.value,
        "threshold": result.threshold,
        "timestamp": datetime.utcnow().isoformat(),
    }

    try:
        response = httpx.post(webhook_url, json=payload, timeout=10)
        response.raise_for_status()
        alert.status = "SENT"
        alert.sent_at = datetime.utcnow()
    except Exception as exc:  # noqa: BLE001
        alert.status = "FAILED"
        alert.error = str(exc)
    finally:
        db.add(alert)
        db.commit()


def _send_email(db: Session, dataset: Dataset, run: Run, result: CheckResult) -> None:
    alert = Alert(check_result_id=result.id, channel="email")
    db.add(alert)
    db.commit()
    db.refresh(alert)

    message = EmailMessage()
    message["Subject"] = f"Data Quality Alert: {dataset.name}"
    message["From"] = os.getenv("SMTP_FROM", "alerts@localhost")
    message["To"] = os.getenv("SMTP_TO")
    message.set_content(
        json.dumps(
            {
                "dataset": dataset.name,
                "run_id": run.id,
                "check_type": result.check_type,
                "status": result.status,
                "message": result.message,
                "value": result.value,
                "threshold": result.threshold,
            },
            indent=2,
        )
    )

    host = os.getenv("SMTP_HOST")
    port = int(os.getenv("SMTP_PORT", "587"))
    username = os.getenv("SMTP_USERNAME")
    password = os.getenv("SMTP_PASSWORD")

    try:
        with smtplib.SMTP(host, port) as server:
            server.starttls()
            if username and password:
                server.login(username, password)
            server.send_message(message)
        alert.status = "SENT"
        alert.sent_at = datetime.utcnow()
    except Exception as exc:  # noqa: BLE001
        alert.status = "FAILED"
        alert.error = str(exc)
    finally:
        db.add(alert)
        db.commit()
