from __future__ import annotations

from dataclasses import dataclass

from app.sql_utils import quote_identifier
from datetime import datetime
from typing import Any


@dataclass
class CheckOutcome:
    status: str
    value: str | None
    threshold: str | None
    message: str


CHECK_STATUSES = {"PASS", "FAIL", "SKIP", "WARN"}


def evaluate_freshness(max_ts: datetime | None, threshold_minutes: int, now: datetime) -> CheckOutcome:
    if max_ts is None:
        return CheckOutcome(
            status="FAIL",
            value=None,
            threshold=str(threshold_minutes),
            message="No rows found; max timestamp is NULL",
        )
    age_minutes = (now - max_ts).total_seconds() / 60
    status = "PASS" if age_minutes <= threshold_minutes else "FAIL"
    return CheckOutcome(
        status=status,
        value=f"{age_minutes:.2f}",
        threshold=str(threshold_minutes),
        message=f"Freshness age is {age_minutes:.2f} minutes",
    )


def evaluate_row_count_anomaly(
    current_count: int,
    baseline_avg: float,
    threshold_pct: float,
    baseline_days_count: int | None = None,
    baseline_days_required: int | None = None,
) -> CheckOutcome:
    if baseline_avg == 0 or baseline_days_count is None:
        return CheckOutcome(
            status="SKIP",
            value=str(current_count),
            threshold=str(threshold_pct),
            message="Baseline is missing or zero; skipping row count anomaly check",
        )
    if baseline_days_required and baseline_days_count < baseline_days_required:
        return CheckOutcome(
            status="SKIP",
            value=str(current_count),
            threshold=str(threshold_pct),
            message="Insufficient baseline history; skipping row count anomaly check",
        )
    pct_change = abs(current_count - baseline_avg) / baseline_avg
    status = "PASS" if pct_change <= threshold_pct else "FAIL"
    return CheckOutcome(
        status=status,
        value=f"{pct_change:.4f}",
        threshold=str(threshold_pct),
        message=f"Row count change is {pct_change:.4f}",
    )


def evaluate_null_rate(nulls: int, total: int, threshold: float) -> CheckOutcome:
    if total == 0:
        return CheckOutcome(
            status="FAIL",
            value=None,
            threshold=str(threshold),
            message="No rows available to compute null rate",
        )
    null_rate = nulls / total
    status = "PASS" if null_rate <= threshold else "FAIL"
    return CheckOutcome(
        status=status,
        value=f"{null_rate:.4f}",
        threshold=str(threshold),
        message=f"Null rate is {null_rate:.4f}",
    )


def evaluate_uniqueness(distinct_count: int, total: int, threshold: float) -> CheckOutcome:
    if total == 0:
        return CheckOutcome(
            status="FAIL",
            value=None,
            threshold=str(threshold),
            message="No rows available to compute uniqueness",
        )
    uniqueness = distinct_count / total
    status = "PASS" if uniqueness >= threshold else "FAIL"
    return CheckOutcome(
        status=status,
        value=f"{uniqueness:.4f}",
        threshold=str(threshold),
        message=f"Uniqueness is {uniqueness:.4f}",
    )


def evaluate_range(outside_count: int, total: int) -> CheckOutcome:
    if total == 0:
        return CheckOutcome(
            status="FAIL",
            value=None,
            threshold="0.0",
            message="No rows available to compute range violations",
        )
    outside_ratio = outside_count / total
    status = "PASS" if outside_ratio == 0 else "FAIL"
    return CheckOutcome(
        status=status,
        value=f"{outside_ratio:.4f}",
        threshold="0.0",
        message=f"Rows outside configured range: {outside_count}/{total} ({outside_ratio:.4f})",
    )


def evaluate_allowed_values(invalid_count: int, total: int) -> CheckOutcome:
    if total == 0:
        return CheckOutcome(
            status="FAIL",
            value=None,
            threshold="0.0",
            message="No rows available to compute allowed-values violations",
        )
    invalid_ratio = invalid_count / total
    status = "PASS" if invalid_ratio == 0 else "FAIL"
    return CheckOutcome(
        status=status,
        value=f"{invalid_ratio:.4f}",
        threshold="0.0",
        message=f"Rows with values outside allowed set: {invalid_count}/{total} ({invalid_ratio:.4f})",
    )


def sql_freshness(table: str, timestamp_col: str) -> str:
    return (
        f"SELECT MAX({quote_identifier(timestamp_col)}) AS max_ts "
        f"FROM {quote_identifier(table)}"
    )


def sql_row_count_for_day(table: str, timestamp_col: str) -> str:
    return (
        f"SELECT COUNT(*) AS current_count FROM {quote_identifier(table)} "
        f"WHERE DATE({quote_identifier(timestamp_col)}) = CURRENT_DATE"
    )


def sql_row_count_baseline(table: str, timestamp_col: str, days: int) -> str:
    return (
        "SELECT AVG(day_count) AS baseline_avg, COUNT(*) AS baseline_days FROM ("
        f"SELECT DATE({quote_identifier(timestamp_col)}) AS day, COUNT(*) AS day_count "
        f"FROM {quote_identifier(table)} "
        f"WHERE {quote_identifier(timestamp_col)} >= (CURRENT_TIMESTAMP - INTERVAL '{days} days') "
        f"GROUP BY DATE({quote_identifier(timestamp_col)})"
        ") AS daily_counts"
    )


def sql_null_rate(table: str, column: str) -> str:
    return (
        "SELECT COUNT(*) AS total, "
        f"SUM(CASE WHEN {quote_identifier(column)} IS NULL THEN 1 ELSE 0 END) AS nulls "
        f"FROM {quote_identifier(table)}"
    )


def sql_uniqueness(table: str, column: str) -> str:
    return (
        "SELECT COUNT(*) AS total, "
        f"COUNT(DISTINCT {quote_identifier(column)}) AS distinct_count "
        f"FROM {quote_identifier(table)}"
    )


def sql_range_check(table: str, column: str, min_value: float, max_value: float) -> str:
    return (
        "SELECT COUNT(*) AS total, "
        f"SUM(CASE WHEN {quote_identifier(column)} < {min_value} "
        f"OR {quote_identifier(column)} > {max_value} THEN 1 ELSE 0 END) AS outside_count "
        f"FROM {quote_identifier(table)}"
    )


def sql_allowed_values_check(table: str, column: str, allowed_values: list[str]) -> str:
    quoted = ", ".join("'" + value.replace("'", "''") + "'" for value in allowed_values)
    return (
        "SELECT COUNT(*) AS total, "
        f"SUM(CASE WHEN {quote_identifier(column)} NOT IN ({quoted}) "
        "THEN 1 ELSE 0 END) AS invalid_count "
        f"FROM {quote_identifier(table)}"
    )


def sql_freshness_by_partition(table: str, timestamp_col: str, partition_col: str) -> str:
    return (
        f"SELECT {quote_identifier(partition_col)} AS partition_value, "
        f"MAX({quote_identifier(timestamp_col)}) AS max_ts "
        f"FROM {quote_identifier(table)} "
        f"GROUP BY {quote_identifier(partition_col)} "
        f"ORDER BY max_ts ASC "
        "LIMIT 5"
    )


def sql_null_rate_by_breakdown(table: str, column: str, breakdown_col: str) -> str:
    return (
        f"SELECT {quote_identifier(breakdown_col)} AS breakdown_value, "
        "COUNT(*) AS total, "
        f"SUM(CASE WHEN {quote_identifier(column)} IS NULL THEN 1 ELSE 0 END) AS nulls, "
        f"CASE WHEN COUNT(*) = 0 THEN 0 "
        f"ELSE SUM(CASE WHEN {quote_identifier(column)} IS NULL THEN 1 ELSE 0 END)::float / COUNT(*) END "
        "AS null_rate "
        f"FROM {quote_identifier(table)} "
        f"GROUP BY {quote_identifier(breakdown_col)} "
        "ORDER BY null_rate DESC, total DESC "
        "LIMIT 5"
    )


def sql_row_count_by_partition(table: str, partition_col: str, limit: int) -> str:
    return (
        f"SELECT {quote_identifier(partition_col)} AS partition_value, "
        "COUNT(*) AS row_count "
        f"FROM {quote_identifier(table)} "
        f"GROUP BY {quote_identifier(partition_col)} "
        f"ORDER BY {quote_identifier(partition_col)} DESC "
        f"LIMIT {limit}"
    )
