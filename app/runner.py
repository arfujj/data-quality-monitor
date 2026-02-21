from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.checks.core import (
    CheckOutcome,
    evaluate_allowed_values,
    evaluate_freshness,
    evaluate_null_rate,
    evaluate_range,
    evaluate_row_count_anomaly,
    evaluate_uniqueness,
    sql_allowed_values_check,
    sql_freshness,
    sql_null_rate,
    sql_range_check,
    sql_row_count_for_day,
    sql_row_count_baseline,
    sql_uniqueness,
    sql_freshness_by_partition,
    sql_null_rate_by_breakdown,
    sql_row_count_by_partition,
)
from app.sql_utils import validate_identifier
from app.connectors.postgres import get_postgres_connector_from_env
from app.models import Alert, CheckResult, Dataset, IncidentAuditLog, Run
from app.notifier import send_notifications
from app.audit import log_activity


def _default_incident_title(dataset_name: str, signature: str) -> str:
    checks = [c for c in (signature or "").split(",") if c]
    if checks:
        return f"{dataset_name}: {', '.join(checks[:3])} failing"
    return f"{dataset_name}: data quality incident"


def _add_incident_audit(
    db: Session, incident_id: int, action: str, details: dict | None = None
) -> None:
    db.add(
        IncidentAuditLog(
            incident_id=incident_id,
            action=action,
            actor_user_id=None,
            details_json=json.dumps(details or {}, sort_keys=True),
            created_at=datetime.utcnow(),
        )
    )


def _notifications_suppressed(dataset: Dataset, now: datetime) -> bool:
    return bool(dataset.snoozed_until and dataset.snoozed_until > now)


def run_dataset_checks(
    dataset: Dataset, config: dict[str, Any], db: Session, run: Run | None = None
) -> Run:
    if run is None:
        run = Run(dataset_id=dataset.id, status="QUEUED")
        db.add(run)
        db.commit()
        db.refresh(run)

    run.status = "RUNNING"
    run.started_at = datetime.utcnow()
    run.finished_at = None
    run.error = None
    db.add(run)
    db.commit()
    db.refresh(run)

    connector = get_postgres_connector_from_env()
    now = datetime.utcnow()
    failing_results: list[CheckResult] = []

    run_start = time.monotonic()
    LOGGER.info(
        json.dumps(
            {
                "event": "run_start",
                "dataset": dataset.name,
                "dataset_id": dataset.id,
            }
        )
    )

    try:
        for check in config.get("checks", []):
            check_start = time.monotonic()
            check_started_at = datetime.utcnow()
            result = CheckResult(
                run_id=run.id,
                check_type=check["type"],
                status="RUNNING",
                params_json=json.dumps(check, sort_keys=True),
                started_at=check_started_at,
            )
            db.add(result)
            db.commit()
            db.refresh(result)

            outcome, sql = _run_single_check(connector, dataset, check, now)
            check_finished_at = datetime.utcnow()
            hint_json = None
            explain_json = None
            if outcome.status == "FAIL":
                hint = _build_hint(connector, dataset, check)
                if hint is not None:
                    hint_json = json.dumps(hint)
                explain_json = json.dumps(_build_explain_payload(dataset, check, sql))

            result.status = outcome.status
            result.message = outcome.message
            result.value = outcome.value
            result.threshold = outcome.threshold
            result.sql = sql
            result.hint_json = hint_json
            result.explain_json = explain_json
            result.finished_at = check_finished_at
            result.duration_ms = int((time.monotonic() - check_start) * 1000)
            db.add(result)
            db.commit()
            db.refresh(result)

            if outcome.status == "FAIL":
                failing_results.append(result)
            LOGGER.info(
                json.dumps(
                    {
                        "event": "check_complete",
                        "dataset": dataset.name,
                        "dataset_id": dataset.id,
                        "run_id": run.id,
                        "check": check["type"],
                        "status": outcome.status,
                        "duration_ms": int((time.monotonic() - check_start) * 1000),
                    }
                )
            )

        run.status = "FAIL" if failing_results else "SUCCESS"
    except Exception as exc:  # noqa: BLE001
        run.status = "FAIL"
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

    _handle_incident_alerts(db, dataset, run, failing_results)

    LOGGER.info(
        json.dumps(
            {
                "event": "run_complete",
                "dataset": dataset.name,
                "dataset_id": dataset.id,
                "run_id": run.id,
                "status": run.status,
                "duration_ms": int((time.monotonic() - run_start) * 1000),
            }
        )
    )

    return run


def _compute_fail_signature(failing_results: list[CheckResult]) -> str | None:
    if not failing_results:
        return None
    names = sorted({result.check_type for result in failing_results})
    return ",".join(names)


def _handle_incident_alerts(
    db: Session,
    dataset: Dataset,
    run: Run,
    failing_results: list[CheckResult],
) -> None:
    now = datetime.utcnow()

    if run.status == "SUCCESS":
        open_alert = (
            db.query(Alert)
            .filter(Alert.dataset_id == dataset.id, Alert.status.in_(["OPEN", "ACKED"]))
            .order_by(Alert.last_seen_at.desc())
            .first()
        )
        if open_alert:
            open_alert.status = "RESOLVED"
            open_alert.last_seen_at = now
            db.add(open_alert)
            log_activity(
                db,
                user_id=None,
                action_type="RESOLVE",
                entity_type="incident",
                entity_id=open_alert.id,
                metadata={"dataset_id": dataset.id, "run_id": run.id},
            )
            _add_incident_audit(
                db,
                incident_id=open_alert.id,
                action="RESOLVE",
                details={"reason": "run_success", "run_id": run.id},
            )
            db.commit()
        return

    if run.status != "FAIL":
        return

    signature = _compute_fail_signature(failing_results) or ""
    current_alert = (
        db.query(Alert)
        .filter(Alert.dataset_id == dataset.id, Alert.status.in_(["OPEN", "ACKED"]))
        .order_by(Alert.last_seen_at.desc())
        .first()
    )

    if current_alert is None:
        alert = Alert(
            dataset_id=dataset.id,
            run_id_first_seen=run.id,
            status="OPEN",
            assigned_to_user_id=None,
            severity="P2",
            title=_default_incident_title(dataset.name, signature),
            failing_checks_signature=signature,
            first_seen_at=now,
            last_seen_at=now,
        )
        db.add(alert)
        db.commit()
        db.refresh(alert)
        _add_incident_audit(
            db,
            incident_id=alert.id,
            action="OPEN",
            details={"run_id": run.id, "signature": signature},
        )
        db.commit()
        if not _notifications_suppressed(dataset, now):
            send_notifications(alert, dataset, run, failing_results)
        return

    if current_alert.failing_checks_signature == signature:
        current_alert.last_seen_at = now
        db.add(current_alert)
        db.commit()
        return

    current_alert.failing_checks_signature = signature
    current_alert.last_seen_at = now
    current_alert.status = "OPEN"
    current_alert.acked_at = None
    current_alert.acked_by = None
    if not current_alert.title:
        current_alert.title = _default_incident_title(dataset.name, signature)
    if not current_alert.severity:
        current_alert.severity = "P2"
    db.add(current_alert)
    db.commit()
    db.refresh(current_alert)
    _add_incident_audit(
        db,
        incident_id=current_alert.id,
        action="SIGNATURE_CHANGED",
        details={"run_id": run.id, "signature": signature},
    )
    db.commit()
    if not _notifications_suppressed(dataset, now):
        send_notifications(current_alert, dataset, run, failing_results)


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

    if check_type == "range":
        column = check["column"]
        min_value = float(check["min"])
        max_value = float(check["max"])
        sql = sql_range_check(table, column, min_value, max_value)
        row = connector.execute_row(sql)
        outcome = evaluate_range(
            int(row.get("outside_count", 0)),
            int(row.get("total", 0)),
        )
        return outcome, sql

    if check_type == "allowed_values":
        column = check["column"]
        allowed_values = check.get("allowed_values", [])
        if not allowed_values:
            raise ValueError("allowed_values must not be empty")
        sql = sql_allowed_values_check(table, column, allowed_values)
        row = connector.execute_row(sql)
        outcome = evaluate_allowed_values(
            int(row.get("invalid_count", 0)),
            int(row.get("total", 0)),
        )
        return outcome, sql

    raise ValueError(f"Unsupported check type: {check_type}")


def _build_hint(connector, dataset: Dataset, check: dict[str, Any]) -> dict[str, Any] | None:
    table = validate_identifier(dataset.table_name)
    check_type = check["type"]
    partition_col = check.get("partition_col") or dataset.partition_col

    if check_type == "freshness":
        if not partition_col:
            return None
        partition_col = validate_identifier(partition_col)
        timestamp_col_raw = dataset.timestamp_col or check.get("timestamp_col")
        if not timestamp_col_raw:
            return None
        timestamp_col = validate_identifier(timestamp_col_raw)
        sql = sql_freshness_by_partition(table, timestamp_col, partition_col)
        rows = connector.execute_rows(sql)
        return {"type": "freshness_partitions", "rows": rows}

    if check_type == "null_rate":
        breakdown_col = check.get("breakdown_col")
        if not breakdown_col:
            return None
        breakdown_col = validate_identifier(breakdown_col)
        column = validate_identifier(check["column"])
        sql = sql_null_rate_by_breakdown(table, column, breakdown_col)
        rows = connector.execute_rows(sql)
        return {"type": "null_rate_breakdown", "rows": rows}

    if check_type == "row_count_anomaly":
        if not partition_col:
            return None
        partition_col = validate_identifier(partition_col)
        limit = int(check.get("baseline_days", 7))
        sql = sql_row_count_by_partition(table, partition_col, limit)
        rows = connector.execute_rows(sql)
        return {"type": "row_count_partitions", "rows": rows}

    return None


def _build_explain_payload(dataset: Dataset, check: dict[str, Any], sql: str) -> dict[str, Any]:
    table = dataset.table_name
    check_type = check["type"]
    timestamp_col = dataset.timestamp_col or check.get("timestamp_col")
    column = check.get("column")
    partition_col = check.get("partition_col") or dataset.partition_col
    breakdown_col = check.get("breakdown_col")
    lineage = check.get("lineage", [])

    if check_type == "freshness":
        threshold = check.get("threshold_minutes")
        explanation = (
            f"Freshness failed because the latest {timestamp_col} "
            f"is older than {threshold} minutes."
        )
        likely_causes = [
            "Upstream ingestion delay or failed pipeline run",
            "Late-arriving data not yet ingested",
            "Timezone mismatch or timestamp column drift",
        ]
        next_queries = [
            f"SELECT MAX({timestamp_col}) AS max_ts FROM {table}",
            f"""SELECT DATE({timestamp_col}) AS day, COUNT(*) AS rows
FROM {table}
GROUP BY DATE({timestamp_col})
ORDER BY day DESC
LIMIT 7""",
        ]
        if partition_col:
            next_queries.append(
                f"""SELECT {partition_col} AS partition_value, MAX({timestamp_col}) AS max_ts
FROM {table}
GROUP BY {partition_col}
ORDER BY max_ts ASC
LIMIT 10"""
            )
    elif check_type == "null_rate":
        threshold = check.get("threshold")
        explanation = (
            f"Null rate failed because {column} exceeds the threshold of {threshold}."
        )
        likely_causes = [
            "Upstream column renamed or dropped",
            "Schema evolution with missing field mappings",
            "Bad join or filter dropping keys",
        ]
        next_queries = [
            f"""SELECT COUNT(*) AS total,
SUM(CASE WHEN {column} IS NULL THEN 1 ELSE 0 END) AS nulls
FROM {table}""",
            f"""SELECT {column}, COUNT(*) AS rows
FROM {table}
GROUP BY {column}
ORDER BY rows DESC
LIMIT 10""",
        ]
        if breakdown_col:
            next_queries.append(
                f"""SELECT {breakdown_col} AS breakdown_value,
COUNT(*) AS total,
SUM(CASE WHEN {column} IS NULL THEN 1 ELSE 0 END) AS nulls
FROM {table}
GROUP BY {breakdown_col}
ORDER BY nulls DESC
LIMIT 10"""
            )
    elif check_type == "uniqueness":
        threshold = check.get("threshold")
        explanation = (
            f"Uniqueness failed because {column} distinct ratio is below {threshold}."
        )
        likely_causes = [
            "Duplicate records in upstream sources",
            "Improper deduping or late-arriving updates",
            "Incorrect primary key selection",
        ]
        next_queries = [
            f"""SELECT COUNT(*) AS total, COUNT(DISTINCT {column}) AS distinct_count
FROM {table}""",
            f"""SELECT {column}, COUNT(*) AS cnt
FROM {table}
GROUP BY {column}
HAVING COUNT(*) > 1
ORDER BY cnt DESC
LIMIT 20""",
        ]
    elif check_type == "row_count_anomaly":
        threshold = check.get("threshold_pct")
        explanation = (
            f"Row count anomaly failed because the row count changed beyond {threshold}."
        )
        likely_causes = [
            "Source system outage or partial load",
            "Backfill or replay causing spikes",
            "Filters or joins changed upstream",
        ]
        next_queries = [
            f"""SELECT COUNT(*) AS current_count FROM {table}""",
            f"""SELECT DATE({timestamp_col}) AS day, COUNT(*) AS rows
FROM {table}
GROUP BY DATE({timestamp_col})
ORDER BY day DESC
LIMIT 14""",
        ]
        if partition_col:
            next_queries.append(
                f"""SELECT {partition_col} AS partition_value, COUNT(*) AS row_count
FROM {table}
GROUP BY {partition_col}
ORDER BY {partition_col} DESC
LIMIT 10"""
            )
    elif check_type == "range":
        explanation = (
            f"Range check failed because some values in {column} are outside [{check.get('min')}, {check.get('max')}]."
        )
        likely_causes = [
            "Spreadsheet data entry errors",
            "Unit mismatch (e.g., cents vs dollars)",
            "Unexpected source-system behavior",
        ]
        next_queries = [
            f"""SELECT {column}, COUNT(*) AS cnt
FROM {table}
WHERE {column} < {check.get('min')} OR {column} > {check.get('max')}
GROUP BY {column}
ORDER BY cnt DESC
LIMIT 20""",
            f"""SELECT MIN({column}) AS min_value, MAX({column}) AS max_value
FROM {table}""",
        ]
    elif check_type == "allowed_values":
        allowed = check.get("allowed_values", [])
        allowed_clause = ", ".join(
            "'" + str(value).replace("'", "''") + "'" for value in allowed
        )
        explanation = (
            f"Allowed-values check failed because {column} contains values not in the configured set."
        )
        likely_causes = [
            "Unexpected category values from source",
            "Spelling or formatting drift in spreadsheet entries",
            "Outdated allowed-value list",
        ]
        next_queries = [
            f"""SELECT {column}, COUNT(*) AS cnt
FROM {table}
WHERE {column} NOT IN ({allowed_clause})
GROUP BY {column}
ORDER BY cnt DESC
LIMIT 20""",
            f"""SELECT DISTINCT {column}
FROM {table}
ORDER BY {column}""",
        ]
    else:
        explanation = f"Check {check_type} failed."
        likely_causes = ["Unexpected data quality issue"]
        next_queries = [sql]

    return {
        "explanation": explanation,
        "likely_causes": likely_causes,
        "next_queries": next_queries,
        "lineage": lineage,
    }
LOGGER = logging.getLogger("dqmonitor")
