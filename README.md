# Data Quality Monitor (MVP)

A lightweight Data Quality Monitor for analysts. Configure dataset checks in YAML, schedule runs every 15 minutes, and trigger runs on demand.

## Tech
- FastAPI + Jinja2
- SQLAlchemy + SQLite (app storage)
- Source connector: Postgres via `DATABASE_URL`
- Scheduler: APScheduler

## Environment Variables

Required:
- `DATABASE_URL` - SQLAlchemy connection string for the source Postgres database.

Optional:
- `APP_DATABASE_URL` - where the app stores its metadata (defaults to `sqlite:///./data_quality.db`).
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

## Local Demo Steps
1. `make setup`
2. Set `DATABASE_URL` to your Postgres instance.
3. `make run`
4. Visit `http://localhost:8000/health` and `http://localhost:8000/datasets`.
5. Use **Run now** on a dataset detail page or POST to `/datasets/{id}/run-now`.

## Notes
- Row count anomaly uses Postgres SQL with `CURRENT_TIMESTAMP - INTERVAL 'N days'`.
- UI is server-rendered with Jinja2 for simplicity.
