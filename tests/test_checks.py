from datetime import datetime, timedelta

from app.checks.core import (
    evaluate_freshness,
    evaluate_null_rate,
    evaluate_row_count_anomaly,
    evaluate_uniqueness,
)


def test_evaluate_freshness_passes():
    now = datetime.utcnow()
    max_ts = now - timedelta(minutes=5)
    outcome = evaluate_freshness(max_ts, threshold_minutes=10, now=now)
    assert outcome.status == "PASS"


def test_evaluate_freshness_fails():
    now = datetime.utcnow()
    max_ts = now - timedelta(minutes=30)
    outcome = evaluate_freshness(max_ts, threshold_minutes=10, now=now)
    assert outcome.status == "FAIL"


def test_row_count_anomaly_handles_baseline_zero():
    outcome = evaluate_row_count_anomaly(current_count=10, baseline_avg=0, threshold_pct=0.2)
    assert outcome.status == "SKIP"


def test_row_count_anomaly_skips_without_history():
    outcome = evaluate_row_count_anomaly(
        current_count=10,
        baseline_avg=5,
        threshold_pct=0.2,
        baseline_days_count=2,
        baseline_days_required=7,
    )
    assert outcome.status == "SKIP"


def test_null_rate_passes():
    outcome = evaluate_null_rate(nulls=2, total=100, threshold=0.05)
    assert outcome.status == "PASS"


def test_null_rate_fails_on_empty():
    outcome = evaluate_null_rate(nulls=0, total=0, threshold=0.05)
    assert outcome.status == "FAIL"


def test_uniqueness_passes():
    outcome = evaluate_uniqueness(distinct_count=100, total=100, threshold=0.99)
    assert outcome.status == "PASS"
