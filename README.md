# Data Quality Monitor (MVP)

A lightweight Data Quality Monitor for analysts. Configure dataset checks in YAML, schedule runs every 15 minutes, and trigger runs on demand.

## Tech
- FastAPI + Jinja2
- SQLAlchemy + SQLite (app storage)
- Source connector: Postgres via `DATABASE_URL`
- Scheduler: APScheduler

## Environment Variables

Required:
- `DATABASE_URL` - SQLAlchemy connection string for both the source database and app metadata storage. If unset, app metadata falls back to `sqlite:///./data_quality.db`, but checks will fail without a source database.
- `ALERT_WEBHOOK_URL` - if set, send JSON alerts for failures.
- `SMTP_HOST`, `SMTP_PORT` (default 587), `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_TO` - email alerts.

## Config

Place YAML files under `configs/*.yml`.

Example:

```yaml
datasets:
  - name: orders
    description: Order transactions for the storefront
    table: public.orders
    timestamp_col: updated_at
    checks:
      - type: freshness
        threshold_minutes: 60
      - type: row_count_anomaly
        baseline_days: 7
        threshold_pct: 0.2
      - type: null_rate
        column: customer_id
        threshold: 0.01
      - type: uniqueness
        column: order_id
        threshold: 0.999
```

## Demo in 60 Seconds (Docker + Makefile)
1. `make up`
2. `make demo-seed`
3. `make run-now`
4. Visit `http://localhost:8000/health` and `http://localhost:8000/datasets`.
5. (Optional) `make demo-break` then `make run-now` to see failures.

## Notes
- Row count anomaly uses Postgres SQL with `CURRENT_TIMESTAMP - INTERVAL 'N days'`.
- UI is server-rendered with Jinja2 for simplicity.
