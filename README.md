# Data Quality Monitor (MVP)

A lightweight Data Quality Monitor for analysts. Configure dataset checks in YAML, schedule runs every 15 minutes, and trigger runs on demand.

## Tech
- FastAPI + Jinja2
- SQLAlchemy + SQLite (app storage)
- Source connector: Postgres via `DATABASE_URL`
- Scheduler: APScheduler

## Environment Variables

Required:
- `DATABASE_URL` - SQLAlchemy connection string for both the source database and app metadata storage. The app fails fast if this is missing.
- `UPLOAD_RETENTION_DAYS` - optional, defaults to `7`; daily cleanup removes staged upload tables and marks upload records as deleted after this age.
- `SESSION_SECRET` - session signing key for login cookies.
- `APP_BASE_URL` - optional base URL used in alert payload dataset links (default `http://localhost:8000`).
- `ALERT_WEBHOOK_URL` - if set, send JSON alerts for failures.
- `SMTP_HOST`, `SMTP_PORT` (default 587), `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_TO` - email alerts.

Auth seed for local demo:
- `SEED_ADMIN_EMAIL`
- `SEED_ADMIN_PASSWORD`
- `SEED_ADMIN_NAME` (optional, default `Admin User`)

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
1. `make demo`
2. `open http://localhost:8000/login` (demo creds: `admin@example.com` / `admin123`)
3. `open http://localhost:8000/datasets`
4. `make demo-break-flow`

## What You Should See
After `make demo`:
- `freshness` PASS
- `row_count_anomaly` PASS
- `null_rate` PASS
- `uniqueness` PASS

After `make demo-break-flow`:
- `freshness` FAIL
- `row_count_anomaly` FAIL
- `null_rate` FAIL
- `uniqueness` FAIL

## Notes
- Row count anomaly uses Postgres SQL with `CURRENT_TIMESTAMP - INTERVAL 'N days'`.
- UI is server-rendered with Jinja2 for simplicity.
- Upload lifecycle:
  - `/uploads` lists active/deleted uploads.
  - Upload detail has a **Delete upload** action that drops the staged Postgres table and removes associated dataset/runs/check_results/alerts/config.
  - A daily retention job applies the same cleanup for uploads older than `UPLOAD_RETENTION_DAYS`.

## Alerts
- Alerts behave like incidents: a dataset has a single OPEN/ACKED alert at a time.
- On FAIL, if no alert exists one is created (OPEN) and notifications are sent.
- On FAIL with the same failing check signature, the alert is updated (last seen) and no notification is sent.
- On FAIL with a new signature, the alert is updated and notifications are sent again.
- On SUCCESS, any OPEN/ACKED alert is marked RESOLVED.
- Acknowledge alerts from the dataset detail page or via `POST /alerts/{id}/ack`.

## RBAC
- Roles: `ADMIN`, `EDITOR`, `VIEWER`
- `ADMIN`: manage users + all editor/viewer actions
- `EDITOR`: uploads, configure checks, trigger run-now, acknowledge alerts
- `VIEWER`: read-only access to datasets/runs/alerts

## Ownership + Team Routing
- Datasets include `owner_user_id`, `owning_team`, and optional `slack_channel`.
- On dataset detail, ADMIN/EDITOR can update owner/team/routing metadata.
- `/datasets` supports filters by owner and team.
- Alert webhook/email payload includes owner/team metadata and dataset link for routing.

## Incident Workflow
- Incident page: `GET /alerts/{id}` with status, severity, assignment, timeline, notes, and audit log.
- Incident fields include `assigned_to_user_id`, `severity` (`P1/P2/P3`), and editable `title`.
- Notes are stored in `incident_notes` with author and timestamp.
- Audit events are recorded in `incident_audit_logs` for ack, assign, resolve, and note creation.

## Maintenance Windows (Dataset Snooze)
- Dataset detail supports snooze/unsnooze with:
  - relative duration (`30m`, `2h`, `1d`) or absolute timestamp (`YYYY-MM-DDTHH:MM:SS`)
  - optional reason
- While snoozed:
  - checks still execute and results are stored
  - incident state still updates
  - outbound notifications are suppressed until `snoozed_until`

## Per-Dataset Scheduling
- Dataset config supports:
  - `schedule_type`: `interval` or `cron`
  - `interval_minutes` (for `interval`)
  - `cron_expression` (for `cron`, 5-field crontab)
  - `schedule_enabled`: `true`/`false`
- Scheduler registers one job per dataset when enabled.
- Dataset detail page lets ADMIN/EDITOR edit schedule type, cadence, and enabled state.

## Audit Log
- Activity log captures:
  - `login`, `create dataset`, `edit checks`, `run-now`, `ack`, `resolve`, `snooze`, `assign`, `add note`
- Stored fields:
  - `user_id`, `action_type`, `entity_type`, `entity_id`, `created_at`, `metadata_json`
- Admin UI:
  - `GET /audit` (ADMIN only) with filters by action/entity/user
- Dataset and incident pages include recent activity tables.
