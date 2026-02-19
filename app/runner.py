from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.checks.core import (
    CheckOutcome,
    evaluate_freshness,
    evaluate_null_rate,
    evaluate_row_count_anomaly,
    evaluate_uniqueness,
    sql_freshness,
    sql_null_rate,
    sql_row_count_for_day,
    sql_row_count_baseline,
    sql_uniqueness,
)
from app.connectors.postgres import get_postgres_connector_from_env
from app.models import CheckResult, Dataset, Run
from app.notifier import send_alerts


def run_dataset_checks(dataset: Dataset, config: dict[str, Any], db: Session) -> Run:
    run = Run(dataset_id=dataset.id)
    db.add(run)
    db.commit()
    db.refresh(run)

    connector = get_postgres_connector_from_env()
    now = datetime.utcnow()
    failing_results: list[CheckResult] = []
    previous_status = dataset.latest_status
    previous_signature = dataset.latest_fail_signature

    try:
        for check in config.get("checks", []):
            outcome, sql = _run_single_check(connector, dataset, check, now)
            result = CheckResult(
                run_id=run.id,
                check_type=check["type"],
                status=outcome.status,
                message=outcome.message,
                value=outcome.value,
                threshold=outcome.threshold,
                params_json=json.dumps(check, sort_keys=True),
                sql=sql,
            )
            db.add(result)
            db.commit()
            db.refresh(result)

            if outcome.status == "FAIL":
                failing_results.append(result)

        run.status = "FAIL" if failing_results else "SUCCESS"
    except Exception as exc:  # noqa: BLE001
        run.status = "FAILED"
        run.error = str(exc)
    finally:
        run.finished_at = datetime.utcnow()
        dataset.latest_status = run.status
        dataset.latest_run_id = run.id
        dataset.latest_fail_signature = _compute_fail_signature(failing_results)
        db.add(dataset)
        db.add(run)
        db.commit()
        db.refresh(run)

    _maybe_send_alerts(
        db,
        dataset,
        run,
        failing_results,
        previous_status,
        previous_signature,
    )

    return run


def _compute_fail_signature(failing_results: list[CheckResult]) -> str | None:
    if not failing_results:
        return None
    parts = sorted(
        f"{result.check_type}:{result.params_json}" for result in failing_results
    )
    return json.dumps(parts)


def _maybe_send_alerts(
    db: Session,
    dataset: Dataset,
    run: Run,
    failing_results: list[CheckResult],
    previous_status: str | None,
    previous_signature: str | None,
) -> None:
    if run.status != "FAIL":
        return
    current_signature = _compute_fail_signature(failing_results)

    should_alert = previous_status != "FAIL" or previous_signature != current_signature
    if not should_alert:
        return

    for result in failing_results:
        send_alerts(db, dataset, run, result)


def _run_single_check(connector, dataset: Dataset, check: dict[str, Any], now: datetime):
    check_type = check["type"]
    table = dataset.table_name

    if check_type == "freshness":
        timestamp_col = dataset.timestamp_col or check.get("timestamp_col")
        if not timestamp_col:
            raise ValueError("timestamp_col is required for freshness checks")
        sql = sql_freshness(table, timestamp_col)
        max_ts = connector.execute_scalar(sql)
        outcome = evaluate_freshness(max_ts, int(check["threshold_minutes"]), now)
        return outcome, sql

    if check_type == "row_count_anomaly":
        timestamp_col = dataset.timestamp_col or check.get("timestamp_col")
        if not timestamp_col:
            raise ValueError("timestamp_col is required for row_count_anomaly checks")
        sql_current = sql_row_count_for_day(table, timestamp_col)
        sql_baseline = sql_row_count_baseline(
            table, timestamp_col, int(check.get("baseline_days", 7))
        )
        current_count = connector.execute_scalar(sql_current) or 0
        baseline_row = connector.execute_row(sql_baseline)
        baseline_avg = baseline_row.get("baseline_avg") or 0
        baseline_days = baseline_row.get("baseline_days")
        outcome = evaluate_row_count_anomaly(
            int(current_count),
            float(baseline_avg),
            float(check["threshold_pct"]),
            baseline_days_count=int(baseline_days) if baseline_days is not None else None,
            baseline_days_required=int(check.get("baseline_days", 7)),
        )
        return outcome, f"{sql_current}; {sql_baseline}"

    if check_type == "null_rate":
        column = check["column"]
        sql = sql_null_rate(table, column)
        row = connector.execute_row(sql)
        outcome = evaluate_null_rate(
            int(row.get("nulls", 0)), int(row.get("total", 0)), float(check["threshold"])
        )
        return outcome, sql

    if check_type == "uniqueness":
        column = check["column"]
        sql = sql_uniqueness(table, column)
        row = connector.execute_row(sql)
        outcome = evaluate_uniqueness(
            int(row.get("distinct_count", 0)),
            int(row.get("total", 0)),
            float(check["threshold"]),
        )
        return outcome, sql

    raise ValueError(f"Unsupported check type: {check_type}")
