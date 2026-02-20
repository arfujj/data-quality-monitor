from __future__ import annotations

import json
import os
import smtplib
from email.message import EmailMessage
from typing import Iterable

import httpx

from app.auth_store import get_user_by_id
from app.models import Alert, Dataset, Run, CheckResult


def send_notifications(
    alert: Alert,
    dataset: Dataset,
    run: Run,
    failing_results: Iterable[CheckResult],
) -> None:
    webhook_url = os.getenv("ALERT_WEBHOOK_URL")
    if webhook_url:
        _send_webhook(webhook_url, alert, dataset, run, failing_results)

    if os.getenv("SMTP_HOST") and os.getenv("SMTP_TO"):
        _send_email(alert, dataset, run, failing_results)


def _send_webhook(
    webhook_url: str,
    alert: Alert,
    dataset: Dataset,
    run: Run,
    failing_results: Iterable[CheckResult],
) -> None:
    owner = get_user_by_id(dataset.owner_user_id) if dataset.owner_user_id else None
    base_url = os.getenv("APP_BASE_URL", "http://localhost:8000").rstrip("/")
    dataset_link = f"{base_url}/datasets/{dataset.id}"
    owner_mention = owner["email"] if owner else None
    payload = {
        "alert_id": alert.id,
        "dataset": dataset.name,
        "dataset_id": dataset.id,
        "dataset_link": dataset_link,
        "owner_user_id": dataset.owner_user_id,
        "owner_name": owner["name"] if owner else None,
        "owner_email": owner["email"] if owner else None,
        "owner_mention": owner_mention,
        "owning_team": dataset.owning_team,
        "slack_channel": dataset.slack_channel,
        "run_id": run.id,
        "status": alert.status,
        "failing_checks": sorted({result.check_type for result in failing_results}),
        "signature": alert.failing_checks_signature,
        "first_seen_at": alert.first_seen_at.isoformat(),
        "last_seen_at": alert.last_seen_at.isoformat(),
    }
    response = httpx.post(webhook_url, json=payload, timeout=10)
    response.raise_for_status()


def _send_email(
    alert: Alert,
    dataset: Dataset,
    run: Run,
    failing_results: Iterable[CheckResult],
) -> None:
    owner = get_user_by_id(dataset.owner_user_id) if dataset.owner_user_id else None
    base_url = os.getenv("APP_BASE_URL", "http://localhost:8000").rstrip("/")
    dataset_link = f"{base_url}/datasets/{dataset.id}"
    message = EmailMessage()
    message["Subject"] = f"Data Quality Alert: {dataset.name}"
    message["From"] = os.getenv("SMTP_FROM", "alerts@localhost")
    message["To"] = os.getenv("SMTP_TO")
    message.set_content(
        json.dumps(
            {
                "alert_id": alert.id,
                "dataset": dataset.name,
                "dataset_id": dataset.id,
                "dataset_link": dataset_link,
                "owner_user_id": dataset.owner_user_id,
                "owner_name": owner["name"] if owner else None,
                "owner_email": owner["email"] if owner else None,
                "owner_mention": owner["email"] if owner else None,
                "owning_team": dataset.owning_team,
                "slack_channel": dataset.slack_channel,
                "run_id": run.id,
                "status": alert.status,
                "failing_checks": sorted({result.check_type for result in failing_results}),
                "signature": alert.failing_checks_signature,
                "first_seen_at": alert.first_seen_at.isoformat(),
                "last_seen_at": alert.last_seen_at.isoformat(),
            },
            indent=2,
        )
    )

    host = os.getenv("SMTP_HOST")
    port = int(os.getenv("SMTP_PORT", "587"))
    username = os.getenv("SMTP_USERNAME")
    password = os.getenv("SMTP_PASSWORD")

    with smtplib.SMTP(host, port) as server:
        server.starttls()
        if username and password:
            server.login(username, password)
        server.send_message(message)
