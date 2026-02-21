from __future__ import annotations

from datetime import datetime, timedelta
import os
import re

from fastapi import Depends, FastAPI, HTTPException, Request, Form, File, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.config_loader import load_config_files
from app.db import Base, ENGINE, SessionLocal, get_db
import json
import uuid
import logging
import threading

from app.models import (
    ActivityLog,
    Alert,
    CheckResult,
    Dataset,
    DatasetCheckConfig,
    IncidentAuditLog,
    IncidentNote,
    Run,
)
from app.audit import log_activity
from app.runner import run_dataset_checks
from app.scheduler import SCHEDULER, start_scheduler, stop_scheduler
from app.upload_utils import (
    default_dataset_name,
    infer_schema,
    parse_upload_dataframe,
    parse_upload_for_preview,
)
from app.upload_metadata import (
    create_upload_record,
    get_upload_record,
    init_upload_metadata_db,
    list_expired_uploads,
    list_upload_records,
    mark_upload_deleted,
)
from app.sql_utils import quote_identifier
from app.auth_store import (
    authenticate_user,
    create_user,
    ensure_seed_admin_from_env,
    get_user_by_id,
    init_auth_db,
    list_users,
    update_user_role,
)

logging.basicConfig(level=logging.INFO)

app = FastAPI(title="Data Quality Monitor")
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET", "dev-session-secret-change-me"),
    same_site="lax",
)
templates = Jinja2Templates(directory="app/templates")
PREVIEW_STORE: dict[str, dict] = {}
ROLE_RANK = {"VIEWER": 1, "EDITOR": 2, "ADMIN": 3}


def _current_user_from_session(request: Request) -> dict | None:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    user = get_user_by_id(int(user_id))
    if not user:
        return None
    return {
        "id": user["id"],
        "email": user["email"],
        "name": user["name"],
        "role": user["role"],
    }


def _require_min_role(request: Request, min_role: str):
    user = _current_user_from_session(request)
    request.state.current_user = user
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    if ROLE_RANK.get(user["role"], 0) < ROLE_RANK[min_role]:
        raise HTTPException(status_code=403, detail=f"{min_role} role required")
    return user


def require_viewer(request: Request):
    return _require_min_role(request, "VIEWER")


def require_editor(request: Request):
    return _require_min_role(request, "EDITOR")


def require_admin(request: Request):
    return _require_min_role(request, "ADMIN")


def _slugify(value: str) -> str:
    slug = value.strip().lower()
    slug = re.sub(r"\s+", "_", slug)
    slug = re.sub(r"[^a-z0-9_]", "_", slug)
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug or "dataset"


def _get_source_engine():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL is required to stage uploaded data into Postgres")
    return create_engine(database_url)


def _ingest_dataframe_to_postgres(df, dataset_name: str) -> str:
    slug = _slugify(dataset_name)
    table_name = f"upload_{slug}_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}"
    engine = _get_source_engine()
    with engine.begin() as conn:
        conn.execute(text("CREATE SCHEMA IF NOT EXISTS uploads"))
    df.to_sql(
        name=table_name,
        con=engine,
        schema="uploads",
        if_exists="fail",
        index=False,
        chunksize=10_000,
        method="multi",
    )
    return f"uploads.{table_name}"


def _split_schema_table(full_name: str) -> tuple[str, str]:
    if "." in full_name:
        schema, table = full_name.split(".", 1)
        return schema, table
    return "uploads", full_name


def _drop_postgres_upload_table(full_table_name: str) -> None:
    schema, table = _split_schema_table(full_table_name)
    engine = _get_source_engine()
    drop_sql = f"DROP TABLE IF EXISTS {quote_identifier(schema)}.{quote_identifier(table)}"
    with engine.begin() as conn:
        conn.execute(text(drop_sql))


def _delete_dataset_and_related(db: Session, table_name: str) -> None:
    dataset = db.query(Dataset).filter(Dataset.table_name == table_name).first()
    if dataset is None:
        return

    run_ids = [run.id for run in db.query(Run.id).filter(Run.dataset_id == dataset.id).all()]
    if run_ids:
        db.query(CheckResult).filter(CheckResult.run_id.in_(run_ids)).delete(
            synchronize_session=False
        )
        db.query(Run).filter(Run.id.in_(run_ids)).delete(synchronize_session=False)

    db.query(Alert).filter(Alert.dataset_id == dataset.id).delete(synchronize_session=False)
    db.query(DatasetCheckConfig).filter(DatasetCheckConfig.dataset_id == dataset.id).delete(
        synchronize_session=False
    )
    db.delete(dataset)
    db.commit()


def _delete_upload_resources(upload_id: int, db: Session, reason: str) -> None:
    upload = get_upload_record(upload_id)
    if upload is None:
        raise HTTPException(status_code=404, detail="Upload not found")
    if upload.get("status") == "DELETED":
        return

    _drop_postgres_upload_table(upload["table_name"])
    _delete_dataset_and_related(db, upload["table_name"])
    mark_upload_deleted(upload_id, reason)


def _upload_retention_cleanup() -> None:
    retention_days = int(os.getenv("UPLOAD_RETENTION_DAYS", "7"))
    if retention_days <= 0:
        return
    cutoff = (datetime.utcnow() - timedelta(days=retention_days)).isoformat()
    expired = list_expired_uploads(cutoff)
    if not expired:
        return
    db = SessionLocal()
    try:
        for upload in expired:
            try:
                _delete_upload_resources(upload["id"], db, "retention_cleanup")
            except Exception:
                continue
    finally:
        db.close()


def _load_config_map() -> dict[str, dict]:
    configs = load_config_files()
    config_map = {}
    for dataset_cfg in configs:
        config_map[dataset_cfg["name"]] = dataset_cfg
    return config_map


def _default_incident_title(dataset_name: str, signature: str) -> str:
    checks = [c for c in (signature or "").split(",") if c]
    if checks:
        return f"{dataset_name}: {', '.join(checks[:3])} failing"
    return f"{dataset_name}: data quality incident"


def _parse_snooze_until(duration: str | None, until_text: str | None) -> datetime:
    now = datetime.utcnow()
    until_value = (until_text or "").strip()
    if until_value:
        try:
            parsed = datetime.fromisoformat(until_value)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid until timestamp format") from exc
        if parsed <= now:
            raise HTTPException(status_code=400, detail="Snooze until must be in the future")
        return parsed

    token = (duration or "").strip().lower()
    match = re.fullmatch(r"(\d+)\s*([mhd])", token)
    if not match:
        raise HTTPException(status_code=400, detail="Duration must be like 30m, 2h, or 1d")
    amount = int(match.group(1))
    unit = match.group(2)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Duration must be greater than 0")
    delta = {"m": timedelta(minutes=amount), "h": timedelta(hours=amount), "d": timedelta(days=amount)}[
        unit
    ]
    return now + delta


def _add_incident_audit(
    db: Session,
    incident_id: int,
    action: str,
    actor_user_id: int | None,
    details: dict | None = None,
) -> None:
    entry = IncidentAuditLog(
        incident_id=incident_id,
        action=action,
        actor_user_id=actor_user_id,
        details_json=json.dumps(details or {}, sort_keys=True),
        created_at=datetime.utcnow(),
    )
    db.add(entry)


def _recent_activity_for_entity(
    db: Session, entity_type: str, entity_id: int, limit: int = 10
) -> list[dict]:
    rows = (
        db.query(ActivityLog)
        .filter(ActivityLog.entity_type == entity_type, ActivityLog.entity_id == entity_id)
        .order_by(ActivityLog.created_at.desc())
        .limit(limit)
        .all()
    )
    payload = []
    for row in rows:
        user = get_user_by_id(row.user_id) if row.user_id else None
        meta = {}
        if row.metadata_json:
            try:
                meta = json.loads(row.metadata_json)
            except json.JSONDecodeError:
                meta = {}
        payload.append({"log": row, "user": user, "meta": meta})
    return payload


def _ensure_dataset_metadata_columns() -> None:
    ddl_statements = [
        "ALTER TABLE datasets ADD COLUMN owner_user_id INTEGER NULL",
        "ALTER TABLE datasets ADD COLUMN owning_team VARCHAR(255) NULL",
        "ALTER TABLE datasets ADD COLUMN slack_channel VARCHAR(255) NULL",
        "ALTER TABLE datasets ADD COLUMN snoozed_until TIMESTAMP NULL",
        "ALTER TABLE datasets ADD COLUMN snooze_reason TEXT NULL",
        "ALTER TABLE datasets ADD COLUMN snoozed_by VARCHAR(255) NULL",
        "ALTER TABLE datasets ADD COLUMN schedule_type VARCHAR(20) NULL",
        "ALTER TABLE datasets ADD COLUMN interval_minutes INTEGER NULL",
        "ALTER TABLE datasets ADD COLUMN cron_expression VARCHAR(255) NULL",
        "ALTER TABLE datasets ADD COLUMN schedule_enabled INTEGER NOT NULL DEFAULT 1",
    ]
    for ddl in ddl_statements:
        try:
            with ENGINE.begin() as conn:
                conn.execute(text(ddl))
        except Exception:
            continue


def _ensure_incident_schema() -> None:
    ddl_statements = [
        "ALTER TABLE alerts ADD COLUMN assigned_to_user_id INTEGER NULL",
        "ALTER TABLE alerts ADD COLUMN severity VARCHAR(10) NOT NULL DEFAULT 'P2'",
        "ALTER TABLE alerts ADD COLUMN title VARCHAR(255) NULL",
        """
        CREATE TABLE IF NOT EXISTS incident_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id INTEGER NOT NULL,
            author_user_id INTEGER NOT NULL,
            body TEXT NOT NULL,
            created_at DATETIME NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS incident_audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id INTEGER NOT NULL,
            action VARCHAR(50) NOT NULL,
            actor_user_id INTEGER NULL,
            details_json TEXT NULL,
            created_at DATETIME NOT NULL
        )
        """,
    ]
    for ddl in ddl_statements:
        try:
            with ENGINE.begin() as conn:
                conn.execute(text(ddl))
        except Exception:
            continue


def _sync_datasets(db: Session, config_map: dict[str, dict]) -> None:
    for cfg in config_map.values():
        schedule_type = cfg.get("schedule_type", "interval")
        interval_minutes = cfg.get("interval_minutes", 15)
        cron_expression = cfg.get("cron_expression")
        schedule_enabled = cfg.get("schedule_enabled", True)
        dataset = db.query(Dataset).filter(Dataset.name == cfg["name"]).first()
        if dataset is None:
            dataset = Dataset(
                name=cfg["name"],
                description=cfg.get("description"),
                table_name=cfg["table"],
                timestamp_col=cfg.get("timestamp_col"),
                partition_col=cfg.get("partition_col"),
                schedule_type=schedule_type,
                interval_minutes=interval_minutes if schedule_type == "interval" else None,
                cron_expression=cron_expression if schedule_type == "cron" else None,
                schedule_enabled=1 if schedule_enabled else 0,
            )
            db.add(dataset)
        else:
            dataset.description = cfg.get("description")
            dataset.table_name = cfg["table"]
            dataset.timestamp_col = cfg.get("timestamp_col")
            dataset.partition_col = cfg.get("partition_col")
            dataset.schedule_type = schedule_type
            dataset.interval_minutes = interval_minutes if schedule_type == "interval" else None
            dataset.cron_expression = cron_expression if schedule_type == "cron" else None
            dataset.schedule_enabled = 1 if schedule_enabled else 0
        db.commit()


def _run_all_datasets(config_map: dict[str, dict]) -> None:
    db = SessionLocal()
    try:
        datasets = db.query(Dataset).all()
        for dataset in datasets:
            cfg = config_map.get(dataset.name)
            if not cfg:
                cfg = _get_dataset_runtime_config(db, dataset)
            if not cfg:
                continue
            run_dataset_checks(dataset, cfg, db)
    finally:
        db.close()


def _schedule_job_id(dataset_id: int) -> str:
    return f"dataset_schedule_{dataset_id}"


def _register_dataset_job(dataset: Dataset) -> None:
    job_id = _schedule_job_id(dataset.id)
    existing = SCHEDULER.get_job(job_id)
    if existing:
        SCHEDULER.remove_job(job_id)

    enabled = bool(dataset.schedule_enabled)
    if not enabled:
        return

    schedule_type = (dataset.schedule_type or "").lower()
    if not schedule_type:
        return

    if schedule_type == "interval":
        minutes = int(dataset.interval_minutes or 0)
        if minutes <= 0:
            return
        SCHEDULER.add_job(
            _trigger_scheduled_dataset_run,
            "interval",
            minutes=minutes,
            args=[dataset.id],
            id=job_id,
            replace_existing=True,
        )
        return

    if schedule_type == "cron":
        expr = (dataset.cron_expression or "").strip()
        if not expr:
            return
        trigger = CronTrigger.from_crontab(expr)
        SCHEDULER.add_job(
            _trigger_scheduled_dataset_run,
            trigger,
            args=[dataset.id],
            id=job_id,
            replace_existing=True,
        )
        return


def _register_all_dataset_jobs() -> None:
    db = SessionLocal()
    try:
        datasets = db.query(Dataset).all()
        for dataset in datasets:
            _register_dataset_job(dataset)
    finally:
        db.close()


def _trigger_scheduled_dataset_run(dataset_id: int) -> None:
    db = SessionLocal()
    try:
        dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
        if dataset is None:
            return
        cfg = _get_dataset_runtime_config(db, dataset)
        if not cfg:
            return
        run = Run(dataset_id=dataset.id, status="QUEUED")
        db.add(run)
        db.commit()
        db.refresh(run)
        worker = threading.Thread(
            target=_run_dataset_in_background, args=(dataset.id, run.id, cfg), daemon=True
        )
        worker.start()
    finally:
        db.close()


def _run_dataset_in_background(dataset_id: int, run_id: int, config: dict) -> None:
    db = SessionLocal()
    try:
        dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
        run = db.query(Run).filter(Run.id == run_id).first()
        if dataset is None or run is None:
            return
        run_dataset_checks(dataset, config, db, run=run)
    finally:
        db.close()


def _get_dataset_runtime_config(db: Session, dataset: Dataset) -> dict | None:
    config_map = getattr(app.state, "config_map", {})
    yaml_cfg = config_map.get(dataset.name)
    if yaml_cfg:
        return yaml_cfg
    cfg_record = (
        db.query(DatasetCheckConfig).filter(DatasetCheckConfig.dataset_id == dataset.id).first()
    )
    if not cfg_record:
        return None
    try:
        return json.loads(cfg_record.config_json)
    except json.JSONDecodeError:
        return None


@app.on_event("startup")
def on_startup():
    Base.metadata.create_all(bind=ENGINE)
    _ensure_dataset_metadata_columns()
    _ensure_incident_schema()
    init_upload_metadata_db()
    init_auth_db()
    ensure_seed_admin_from_env()
    config_map = _load_config_map()
    db = SessionLocal()
    try:
        _sync_datasets(db, config_map)
    finally:
        db.close()

    app.state.config_map = config_map

    if not SCHEDULER.get_job("upload_retention_cleanup"):
        SCHEDULER.add_job(
            _upload_retention_cleanup,
            "interval",
            days=1,
            id="upload_retention_cleanup",
            replace_existing=True,
        )
    _register_all_dataset_jobs()
    start_scheduler()


@app.on_event("shutdown")
def on_shutdown():
    stop_scheduler()


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def root():
    return RedirectResponse(url="/datasets")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if getattr(request.state, "current_user", None):
        return RedirectResponse(url="/datasets")
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request):
    form = await request.form()
    email = str(form.get("email") or "").strip().lower()
    password = str(form.get("password") or "")
    user = authenticate_user(email, password)
    if user is None:
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Invalid email or password."},
            status_code=401,
        )
    request.session["user_id"] = user["id"]
    db = SessionLocal()
    try:
        log_activity(
            db,
            user_id=user["id"],
            action_type="LOGIN",
            entity_type="user",
            entity_id=user["id"],
            metadata={"email": user["email"]},
        )
        db.commit()
    finally:
        db.close()
    next_url = str(form.get("next") or "/datasets")
    if not next_url.startswith("/"):
        next_url = "/datasets"
    return RedirectResponse(url=next_url, status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(request: Request, _: dict = Depends(require_admin)):
    users = list_users()
    return templates.TemplateResponse(
        "admin_users.html",
        {"request": request, "users": users, "error": None},
    )


@app.get("/audit", response_class=HTMLResponse)
def audit_page(
    request: Request,
    action_type: str | None = None,
    entity_type: str | None = None,
    user_id: int | None = None,
    db: Session = Depends(get_db),
    _: dict = Depends(require_admin),
):
    query = db.query(ActivityLog)
    if action_type:
        query = query.filter(ActivityLog.action_type == action_type)
    if entity_type:
        query = query.filter(ActivityLog.entity_type == entity_type)
    if user_id is not None:
        query = query.filter(ActivityLog.user_id == user_id)
    rows = query.order_by(ActivityLog.created_at.desc()).limit(300).all()
    users = list_users()
    user_map = {u["id"]: u for u in users}
    action_types = sorted({row[0] for row in db.query(ActivityLog.action_type).distinct().all() if row[0]})
    entity_types = sorted({row[0] for row in db.query(ActivityLog.entity_type).distinct().all() if row[0]})
    parsed_rows = []
    for row in rows:
        meta = {}
        if row.metadata_json:
            try:
                meta = json.loads(row.metadata_json)
            except json.JSONDecodeError:
                meta = {}
        parsed_rows.append({"log": row, "meta": meta})
    return templates.TemplateResponse(
        "audit.html",
        {
            "request": request,
            "rows": parsed_rows,
            "users": users,
            "user_map": user_map,
            "action_types": action_types,
            "entity_types": entity_types,
            "selected_action_type": action_type or "",
            "selected_entity_type": entity_type or "",
            "selected_user_id": user_id,
        },
    )


@app.post("/admin/users", response_class=HTMLResponse)
async def admin_users_create(request: Request, _: dict = Depends(require_admin)):
    form = await request.form()
    email = str(form.get("email") or "").strip().lower()
    name = str(form.get("name") or "").strip()
    role = str(form.get("role") or "VIEWER").strip().upper()
    password = str(form.get("password") or "")
    if not email or not name or not password:
        users = list_users()
        return templates.TemplateResponse(
            "admin_users.html",
            {"request": request, "users": users, "error": "Email, name and password are required."},
            status_code=400,
        )
    try:
        create_user(email=email, name=name, role=role, password=password)
    except Exception as exc:
        users = list_users()
        return templates.TemplateResponse(
            "admin_users.html",
            {"request": request, "users": users, "error": f"Could not create user: {exc}"},
            status_code=400,
        )
    return RedirectResponse(url="/admin/users", status_code=303)


@app.post("/admin/users/{user_id}/role")
async def admin_users_update_role(user_id: int, request: Request, _: dict = Depends(require_admin)):
    form = await request.form()
    role = str(form.get("role") or "").strip().upper()
    update_user_role(user_id, role)
    return RedirectResponse(url="/admin/users", status_code=303)


@app.get("/uploads/new", response_class=HTMLResponse)
def upload_new(request: Request, _: dict = Depends(require_editor)):
    return templates.TemplateResponse("upload_new.html", {"request": request, "error": None})


@app.get("/uploads", response_class=HTMLResponse)
def upload_list(request: Request, status: str = "ACTIVE", _: dict = Depends(require_editor)):
    selected_status = status.upper()
    if selected_status not in {"ACTIVE", "DELETED", "ALL"}:
        raise HTTPException(status_code=400, detail="Invalid upload status filter")
    records = list_upload_records(None if selected_status == "ALL" else selected_status)
    return templates.TemplateResponse(
        "upload_list.html",
        {"request": request, "uploads": records, "status": selected_status},
    )


@app.post("/uploads/preview", response_class=HTMLResponse)
async def upload_preview(
    request: Request,
    file: UploadFile = File(...),
    dataset_name: str | None = Form(None),
    _: dict = Depends(require_editor),
):
    if not file.filename:
        return templates.TemplateResponse(
            "upload_new.html",
            {"request": request, "error": "Please provide a CSV or XLSX file."},
            status_code=400,
        )

    try:
        content = await file.read()
        preview = parse_upload_for_preview(file.filename, content)
    except ValueError as exc:
        return templates.TemplateResponse(
            "upload_new.html",
            {"request": request, "error": str(exc)},
            status_code=400,
        )
    except Exception:
        return templates.TemplateResponse(
            "upload_new.html",
            {"request": request, "error": "Could not parse file. Please verify format/content."},
            status_code=400,
        )

    final_dataset_name = (dataset_name or "").strip() or default_dataset_name(file.filename)
    preview["dataset_name"] = final_dataset_name
    preview["source_filename"] = file.filename

    preview_id = str(uuid.uuid4())
    PREVIEW_STORE[preview_id] = preview

    return templates.TemplateResponse(
        "upload_preview.html",
        {"request": request, "preview": preview, "preview_id": preview_id},
    )


@app.post("/uploads/ingest", response_class=HTMLResponse)
async def upload_ingest(
    request: Request,
    file: UploadFile = File(...),
    dataset_name: str | None = Form(None),
    _: dict = Depends(require_editor),
):
    if not file.filename:
        return templates.TemplateResponse(
            "upload_new.html",
            {"request": request, "error": "Please provide a CSV or XLSX file."},
            status_code=400,
        )

    final_dataset_name = (dataset_name or "").strip() or default_dataset_name(file.filename)
    try:
        content = await file.read()
        df = parse_upload_dataframe(file.filename, content)
        schema = infer_schema(df)
    except ValueError as exc:
        return templates.TemplateResponse(
            "upload_new.html",
            {"request": request, "error": str(exc)},
            status_code=400,
        )
    except Exception:
        return templates.TemplateResponse(
            "upload_new.html",
            {"request": request, "error": "Could not parse file. Please verify format/content."},
            status_code=400,
        )

    try:
        full_table_name = _ingest_dataframe_to_postgres(df, final_dataset_name)
    except ValueError as exc:
        return templates.TemplateResponse(
            "upload_new.html",
            {"request": request, "error": str(exc)},
            status_code=400,
        )
    except Exception:
        return templates.TemplateResponse(
            "upload_new.html",
            {
                "request": request,
                "error": "Database ingestion failed. Please verify Postgres connectivity and table constraints.",
            },
            status_code=500,
        )

    upload_id = create_upload_record(
        original_filename=file.filename,
        dataset_name=final_dataset_name,
        table_name=full_table_name,
        row_count=int(len(df)),
        columns_json=json.dumps(schema),
    )
    return RedirectResponse(url=f"/uploads/{upload_id}", status_code=303)


@app.post("/uploads/continue", response_class=HTMLResponse)
def upload_continue(request: Request, preview_id: str = Form(...), _: dict = Depends(require_editor)):
    preview = PREVIEW_STORE.get(preview_id)
    if not preview:
        raise HTTPException(status_code=404, detail="Preview not found or expired")
    return templates.TemplateResponse(
        "upload_continue.html",
        {"request": request, "preview": preview, "preview_id": preview_id},
    )


@app.get("/uploads/{upload_id}", response_class=HTMLResponse)
def upload_detail(
    upload_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _: dict = Depends(require_editor),
):
    upload = get_upload_record(upload_id)
    if upload is None:
        raise HTTPException(status_code=404, detail="Upload not found")
    try:
        upload["columns"] = json.loads(upload["columns_json"])
    except json.JSONDecodeError:
        upload["columns"] = []
    dataset = db.query(Dataset).filter(Dataset.table_name == upload["table_name"]).first()
    return templates.TemplateResponse(
        "upload_detail.html",
        {"request": request, "upload": upload, "dataset": dataset},
    )


@app.get("/uploads/{upload_id}/configure", response_class=HTMLResponse)
def upload_configure(upload_id: int, request: Request, _: dict = Depends(require_editor)):
    upload = get_upload_record(upload_id)
    if upload is None:
        raise HTTPException(status_code=404, detail="Upload not found")
    if upload.get("status") == "DELETED":
        raise HTTPException(status_code=400, detail="Upload is deleted")
    return templates.TemplateResponse(
        "upload_configure.html",
        {"request": request, "upload": upload},
    )


@app.get("/uploads/{upload_id}/checks", response_class=HTMLResponse)
def upload_checks(upload_id: int, request: Request, _: dict = Depends(require_editor)):
    upload = get_upload_record(upload_id)
    if upload is None:
        raise HTTPException(status_code=404, detail="Upload not found")
    if upload.get("status") == "DELETED":
        raise HTTPException(status_code=400, detail="Upload is deleted")
    try:
        upload["columns"] = json.loads(upload["columns_json"])
    except json.JSONDecodeError:
        upload["columns"] = []
    return templates.TemplateResponse(
        "upload_checks.html",
        {"request": request, "upload": upload},
    )


@app.post("/uploads/{upload_id}/checks")
async def upload_checks_submit(
    upload_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: dict = Depends(require_editor),
):
    upload = get_upload_record(upload_id)
    if upload is None:
        raise HTTPException(status_code=404, detail="Upload not found")
    if upload.get("status") == "DELETED":
        raise HTTPException(status_code=400, detail="Upload is deleted")

    form = await request.form()
    dataset_name = str(form.get("dataset_name") or upload["dataset_name"]).strip()
    if not dataset_name:
        dataset_name = upload["dataset_name"]

    timestamp_col = str(form.get("freshness_column") or "").strip() or None
    checks: list[dict] = []

    if form.get("null_rate_enabled"):
        column = str(form.get("null_rate_column") or "").strip()
        threshold = float(form.get("null_rate_threshold") or 0.01)
        if column:
            checks.append({"type": "null_rate", "column": column, "threshold": threshold})

    uniqueness_column = str(form.get("uniqueness_column") or "").strip()
    uniqueness_threshold = float(form.get("min_unique_ratio") or 0.999)
    if uniqueness_column:
        checks.append(
            {
                "type": "uniqueness",
                "column": uniqueness_column,
                "threshold": uniqueness_threshold,
            }
        )

    if timestamp_col:
        freshness_threshold = int(form.get("max_age_minutes") or 1440)
        checks.append(
            {
                "type": "freshness",
                "timestamp_col": timestamp_col,
                "threshold_minutes": freshness_threshold,
            }
        )

    if form.get("row_count_enabled"):
        if not timestamp_col:
            raise HTTPException(
                status_code=400,
                detail="Row count anomaly requires selecting a timestamp column.",
            )
        checks.append(
            {
                "type": "row_count_anomaly",
                "timestamp_col": timestamp_col,
                "baseline_days": int(form.get("lookback_days") or 7),
                "threshold_pct": float(form.get("max_pct_change") or 0.3),
            }
        )

    if form.get("range_enabled"):
        range_column = str(form.get("range_column") or "").strip()
        if range_column and form.get("range_min") is not None and form.get("range_max") is not None:
            checks.append(
                {
                    "type": "range",
                    "column": range_column,
                    "min": float(form.get("range_min")),
                    "max": float(form.get("range_max")),
                }
            )

    if form.get("allowed_values_enabled"):
        allowed_column = str(form.get("allowed_values_column") or "").strip()
        raw_values = str(form.get("allowed_values_list") or "").strip()
        if allowed_column and raw_values:
            allowed_values = [value.strip() for value in raw_values.split(",") if value.strip()]
            checks.append(
                {
                    "type": "allowed_values",
                    "column": allowed_column,
                    "allowed_values": allowed_values,
                }
            )

    if not checks:
        raise HTTPException(status_code=400, detail="Select at least one check before running.")

    dataset = db.query(Dataset).filter(Dataset.name == dataset_name).first()
    created_dataset = False
    if dataset is None:
        created_dataset = True
        dataset = Dataset(
            name=dataset_name,
            description=f"Uploaded dataset from {upload['original_filename']}",
            table_name=upload["table_name"],
            timestamp_col=timestamp_col,
            owner_user_id=user.get("id"),
            schedule_enabled=0,
        )
        db.add(dataset)
        db.commit()
        db.refresh(dataset)
    else:
        dataset.table_name = upload["table_name"]
        dataset.timestamp_col = timestamp_col
        db.add(dataset)
        db.commit()
        db.refresh(dataset)

    cfg_payload = {
        "name": dataset_name,
        "table": upload["table_name"],
        "timestamp_col": timestamp_col,
        "checks": checks,
    }
    cfg_record = (
        db.query(DatasetCheckConfig).filter(DatasetCheckConfig.dataset_id == dataset.id).first()
    )
    if cfg_record is None:
        cfg_record = DatasetCheckConfig(
            dataset_id=dataset.id,
            config_json=json.dumps(cfg_payload),
        )
    else:
        cfg_record.config_json = json.dumps(cfg_payload)
        cfg_record.updated_at = datetime.utcnow()
    db.add(cfg_record)
    if created_dataset:
        log_activity(
            db,
            user_id=user.get("id"),
            action_type="CREATE_DATASET",
            entity_type="dataset",
            entity_id=dataset.id,
            metadata={"name": dataset.name, "table_name": dataset.table_name},
        )
    log_activity(
        db,
        user_id=user.get("id"),
        action_type="EDIT_CHECKS",
        entity_type="dataset",
        entity_id=dataset.id,
        metadata={"checks_count": len(checks)},
    )
    db.commit()

    run = Run(dataset_id=dataset.id, status="QUEUED")
    db.add(run)
    db.commit()
    db.refresh(run)

    worker = threading.Thread(
        target=_run_dataset_in_background, args=(dataset.id, run.id, cfg_payload), daemon=True
    )
    worker.start()
    return RedirectResponse(url=f"/runs/{run.id}", status_code=303)


@app.post("/uploads/{upload_id}/delete")
def delete_upload(
    upload_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _: dict = Depends(require_editor),
):
    upload = get_upload_record(upload_id)
    if upload is None:
        raise HTTPException(status_code=404, detail="Upload not found")
    try:
        _delete_upload_resources(upload_id, db, "user_delete")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="Could not delete upload resources. Check database connectivity and try again.",
        ) from exc
    redirect_to = request.headers.get("referer") or "/uploads"
    return RedirectResponse(url=redirect_to, status_code=303)


@app.get("/datasets", response_class=HTMLResponse)
def datasets_page(
    request: Request,
    team: str | None = None,
    owner_user_id: int | None = None,
    db: Session = Depends(get_db),
    _: dict = Depends(require_viewer),
):
    query = db.query(Dataset)
    team_filter = (team or "").strip()
    if team_filter:
        query = query.filter(Dataset.owning_team == team_filter)
    if owner_user_id is not None:
        query = query.filter(Dataset.owner_user_id == owner_user_id)
    datasets = query.order_by(Dataset.name).all()
    latest_runs = {}
    for dataset in datasets:
        latest_runs[dataset.id] = (
            db.query(Run)
            .filter(Run.dataset_id == dataset.id)
            .order_by(Run.started_at.desc())
            .first()
        )
    users = list_users()
    owner_map = {u["id"]: u for u in users}
    teams = sorted({d.owning_team for d in db.query(Dataset).all() if d.owning_team})
    return templates.TemplateResponse(
        "datasets.html",
        {
            "request": request,
            "datasets": datasets,
            "latest_runs": latest_runs,
            "users": users,
            "owner_map": owner_map,
            "teams": teams,
            "selected_team": team_filter,
            "selected_owner_user_id": owner_user_id,
        },
    )


@app.get("/datasets/{dataset_id}", response_class=HTMLResponse)
def dataset_detail(
    dataset_id: int, request: Request, db: Session = Depends(get_db), _: dict = Depends(require_viewer)
):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")

    runs = (
        db.query(Run)
        .filter(Run.dataset_id == dataset_id)
        .order_by(Run.started_at.desc())
        .limit(20)
        .all()
    )
    latest_run = runs[0] if runs else None
    failures = (
        db.query(CheckResult)
        .join(Run)
        .filter(Run.dataset_id == dataset_id, CheckResult.status == "FAIL")
        .order_by(CheckResult.created_at.desc())
        .limit(10)
        .all()
    )
    current_alert = (
        db.query(Alert)
        .filter(Alert.dataset_id == dataset_id)
        .order_by(Alert.last_seen_at.desc())
        .first()
    )
    incident_alert = (
        db.query(Alert)
        .filter(Alert.dataset_id == dataset_id, Alert.status.in_(["OPEN", "ACKED"]))
        .order_by(Alert.last_seen_at.desc())
        .first()
    )
    incident_checks = (
        [name for name in (incident_alert.failing_checks_signature or "").split(",") if name]
        if incident_alert
        else []
    )

    new_fail_checks: list[str] = []
    resolved_checks: list[str] = []
    if len(runs) >= 2:
        latest_checks = (
            db.query(CheckResult)
            .filter(CheckResult.run_id == runs[0].id)
            .all()
        )
        previous_checks = (
            db.query(CheckResult)
            .filter(CheckResult.run_id == runs[1].id)
            .all()
        )
        latest_map = {check.check_type: check for check in latest_checks}
        previous_map = {check.check_type: check for check in previous_checks}
        all_names = sorted(set(latest_map.keys()) | set(previous_map.keys()))
        for name in all_names:
            current = latest_map.get(name)
            prev = previous_map.get(name)
            current_status = current.status if current else None
            prev_status = prev.status if prev else None
            if current_status == "FAIL" and prev_status != "FAIL":
                new_fail_checks.append(name)
            if current_status != "FAIL" and prev_status == "FAIL":
                resolved_checks.append(name)

    users = list_users()
    owner_user = None
    if dataset.owner_user_id is not None:
        owner_user = next((u for u in users if u["id"] == dataset.owner_user_id), None)
    current_user = getattr(request.state, "current_user", None) or {}
    can_edit_metadata = current_user.get("role") in {"ADMIN", "EDITOR"}
    can_run_now = current_user.get("role") in {"ADMIN", "EDITOR"}
    snooze_active = bool(dataset.snoozed_until and dataset.snoozed_until > datetime.utcnow())
    schedule_enabled = bool(dataset.schedule_enabled)
    schedule_summary = "Disabled"
    if schedule_enabled:
        if dataset.schedule_type == "interval" and dataset.interval_minutes:
            schedule_summary = f"Every {dataset.interval_minutes} minutes"
        elif dataset.schedule_type == "cron" and dataset.cron_expression:
            schedule_summary = f"Cron: {dataset.cron_expression}"
        else:
            schedule_summary = "Enabled"
    recent_activity = _recent_activity_for_entity(db, "dataset", dataset.id, limit=10)

    return templates.TemplateResponse(
        "dataset_detail.html",
        {
            "request": request,
            "dataset": dataset,
            "runs": runs,
            "latest_run": latest_run,
            "failures": failures,
            "current_alert": current_alert,
            "incident_alert": incident_alert,
            "incident_checks": incident_checks,
            "new_fail_checks": new_fail_checks,
            "resolved_checks": resolved_checks,
            "owner_user": owner_user,
            "users": users,
            "can_edit_metadata": can_edit_metadata,
            "can_run_now": can_run_now,
            "snooze_active": snooze_active,
            "schedule_enabled": schedule_enabled,
            "schedule_summary": schedule_summary,
            "recent_activity": recent_activity,
        },
    )


@app.post("/datasets/{dataset_id}/ownership")
async def dataset_ownership_update(
    dataset_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _: dict = Depends(require_editor),
):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    form = await request.form()
    owner_raw = str(form.get("owner_user_id") or "").strip()
    team = str(form.get("owning_team") or "").strip() or None
    slack_channel = str(form.get("slack_channel") or "").strip() or None
    owner_user_id = int(owner_raw) if owner_raw else None
    if owner_user_id is not None and get_user_by_id(owner_user_id) is None:
        raise HTTPException(status_code=400, detail="Owner user not found")
    dataset.owner_user_id = owner_user_id
    dataset.owning_team = team
    dataset.slack_channel = slack_channel
    db.add(dataset)
    db.commit()
    return RedirectResponse(url=f"/datasets/{dataset.id}", status_code=303)


@app.post("/datasets/{dataset_id}/snooze")
async def dataset_snooze(
    dataset_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: dict = Depends(require_editor),
):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    form = await request.form()
    duration = str(form.get("duration") or "").strip()
    until_text = str(form.get("until") or "").strip()
    reason = str(form.get("reason") or "").strip()
    snoozed_until = _parse_snooze_until(duration, until_text)
    dataset.snoozed_until = snoozed_until
    dataset.snooze_reason = reason or None
    dataset.snoozed_by = user.get("email")
    db.add(dataset)
    log_activity(
        db,
        user_id=user.get("id"),
        action_type="SNOOZE",
        entity_type="dataset",
        entity_id=dataset.id,
        metadata={"snoozed_until": snoozed_until.isoformat(), "reason": dataset.snooze_reason},
    )
    db.commit()
    return RedirectResponse(url=f"/datasets/{dataset.id}", status_code=303)


@app.post("/datasets/{dataset_id}/unsnooze")
def dataset_unsnooze(
    dataset_id: int,
    db: Session = Depends(get_db),
    user: dict = Depends(require_editor),
):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    dataset.snoozed_until = None
    dataset.snooze_reason = None
    dataset.snoozed_by = None
    db.add(dataset)
    log_activity(
        db,
        user_id=user.get("id"),
        action_type="SNOOZE",
        entity_type="dataset",
        entity_id=dataset.id,
        metadata={"cleared": True},
    )
    db.commit()
    return RedirectResponse(url=f"/datasets/{dataset.id}", status_code=303)


@app.post("/datasets/{dataset_id}/schedule")
async def dataset_schedule_update(
    dataset_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _: dict = Depends(require_editor),
):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    form = await request.form()
    enabled = str(form.get("schedule_enabled") or "").lower() in {"1", "true", "on", "yes"}
    schedule_type = str(form.get("schedule_type") or "").strip().lower()
    if schedule_type not in {"interval", "cron"}:
        raise HTTPException(status_code=400, detail="schedule_type must be interval or cron")
    interval_raw = str(form.get("interval_minutes") or "").strip()
    cron_expression = str(form.get("cron_expression") or "").strip() or None

    interval_minutes = None
    if schedule_type == "interval":
        try:
            interval_minutes = int(interval_raw or "0")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="interval_minutes must be an integer") from exc
        if interval_minutes <= 0:
            raise HTTPException(status_code=400, detail="interval_minutes must be > 0")
        cron_expression = None
    else:
        if not cron_expression:
            raise HTTPException(status_code=400, detail="cron_expression is required for cron schedules")
        try:
            CronTrigger.from_crontab(cron_expression)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid cron expression") from exc
        interval_minutes = None

    dataset.schedule_enabled = 1 if enabled else 0
    dataset.schedule_type = schedule_type
    dataset.interval_minutes = interval_minutes
    dataset.cron_expression = cron_expression
    db.add(dataset)
    db.commit()
    db.refresh(dataset)
    _register_dataset_job(dataset)
    return RedirectResponse(url=f"/datasets/{dataset.id}", status_code=303)


@app.post("/datasets/{dataset_id}/run-now")
def run_now(dataset_id: int, db: Session = Depends(get_db), user: dict = Depends(require_editor)):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")

    cfg = _get_dataset_runtime_config(db, dataset)
    if not cfg:
        raise HTTPException(status_code=400, detail="Dataset config not found")
    run = Run(dataset_id=dataset.id, status="QUEUED")
    db.add(run)
    db.commit()
    db.refresh(run)
    log_activity(
        db,
        user_id=user.get("id"),
        action_type="RUN_NOW",
        entity_type="dataset",
        entity_id=dataset.id,
        metadata={"run_id": run.id},
    )
    db.commit()

    worker = threading.Thread(
        target=_run_dataset_in_background, args=(dataset.id, run.id, cfg), daemon=True
    )
    worker.start()
    return {"run_id": run.id, "status": run.status}


@app.get("/datasets/{dataset_id}/checks/{check_name}/trend")
def check_trend(
    dataset_id: int,
    check_name: str,
    n: int = 20,
    db: Session = Depends(get_db),
    _: dict = Depends(require_viewer),
):
    if n < 1:
        raise HTTPException(status_code=400, detail="n must be >= 1")
    rows = (
        db.query(CheckResult, Run)
        .join(Run, CheckResult.run_id == Run.id)
        .filter(Run.dataset_id == dataset_id, CheckResult.check_type == check_name)
        .order_by(Run.started_at.desc())
        .limit(min(n, 200))
        .all()
    )
    rows = list(reversed(rows))

    def _to_float(value: str | None) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except ValueError:
            return None

    return {
        "dataset_id": dataset_id,
        "check_name": check_name,
        "points": [
            {
                "run_id": run.id,
                "started_at": run.started_at,
                "status": result.status,
                "value": _to_float(result.value),
                "raw_value": result.value,
            }
            for result, run in rows
        ],
    }


@app.get("/datasets/{dataset_id}/checks/{check_name}/breakdown")
def check_breakdown(
    dataset_id: int,
    check_name: str,
    n: int = 10,
    db: Session = Depends(get_db),
    _: dict = Depends(require_viewer),
):
    rows = (
        db.query(CheckResult, Run)
        .join(Run, CheckResult.run_id == Run.id)
        .filter(
            Run.dataset_id == dataset_id,
            CheckResult.check_type == check_name,
            CheckResult.hint_json.isnot(None),
        )
        .order_by(Run.started_at.desc())
        .limit(50)
        .all()
    )

    for result, run in rows:
        try:
            hint = json.loads(result.hint_json or "")
        except json.JSONDecodeError:
            continue
        if hint.get("type") == "null_rate_breakdown":
            return {
                "dataset_id": dataset_id,
                "check_name": check_name,
                "run_id": run.id,
                "rows": (hint.get("rows") or [])[: min(max(n, 1), 50)],
            }

    return {"dataset_id": dataset_id, "check_name": check_name, "run_id": None, "rows": []}


@app.post("/alerts/{alert_id}/ack")
def ack_alert(
    alert_id: int,
    request: Request,
    acked_by: str | None = Form(None),
    db: Session = Depends(get_db),
    user: dict = Depends(require_editor),
):
    alert = db.query(Alert).filter(Alert.id == alert_id).first()
    if alert is None:
        raise HTTPException(status_code=404, detail="Alert not found")
    alert.status = "ACKED"
    alert.acked_at = datetime.utcnow()
    alert.acked_by = acked_by or user.get("email")
    db.add(alert)
    log_activity(
        db,
        user_id=user.get("id"),
        action_type="ACK",
        entity_type="incident",
        entity_id=alert.id,
        metadata={"dataset_id": alert.dataset_id, "acked_by": alert.acked_by},
    )
    _add_incident_audit(
        db,
        incident_id=alert.id,
        action="ACK",
        actor_user_id=user.get("id"),
        details={"acked_by": alert.acked_by},
    )
    db.commit()
    redirect_to = request.headers.get("referer", f"/alerts/{alert.id}")
    return RedirectResponse(url=redirect_to, status_code=303)


@app.get("/alerts", response_class=HTMLResponse)
def alerts_page(
    request: Request,
    status: str = "OPEN",
    db: Session = Depends(get_db),
    _: dict = Depends(require_viewer),
):
    allowed_statuses = {"OPEN", "ACKED", "RESOLVED"}
    selected_status = status.upper()
    if selected_status not in allowed_statuses:
        raise HTTPException(status_code=400, detail="Invalid status filter")
    alerts = (
        db.query(Alert, Dataset)
        .join(Dataset, Alert.dataset_id == Dataset.id)
        .filter(Alert.status == selected_status)
        .order_by(Alert.last_seen_at.desc())
        .all()
    )
    users = list_users()
    user_map = {user["id"]: user for user in users}
    return templates.TemplateResponse(
        "alerts.html",
        {"request": request, "alerts": alerts, "status": selected_status, "user_map": user_map},
    )


@app.get("/alerts/{alert_id}", response_class=HTMLResponse)
def alert_detail(
    alert_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: dict = Depends(require_viewer),
):
    alert = db.query(Alert).filter(Alert.id == alert_id).first()
    if alert is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    dataset = db.query(Dataset).filter(Dataset.id == alert.dataset_id).first()
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    runs = (
        db.query(Run)
        .filter(
            Run.dataset_id == alert.dataset_id,
            Run.started_at.isnot(None),
            Run.started_at >= alert.first_seen_at,
            Run.started_at <= alert.last_seen_at,
        )
        .order_by(Run.started_at.asc())
        .all()
    )
    notes = (
        db.query(IncidentNote).filter(IncidentNote.incident_id == alert.id).order_by(IncidentNote.created_at.asc()).all()
    )
    notes_payload = []
    for note in notes:
        author = get_user_by_id(note.author_user_id)
        notes_payload.append({"note": note, "author": author})
    audit_entries = (
        db.query(IncidentAuditLog)
        .filter(IncidentAuditLog.incident_id == alert.id)
        .order_by(IncidentAuditLog.created_at.asc())
        .all()
    )
    audit_payload = []
    for entry in audit_entries:
        actor = get_user_by_id(entry.actor_user_id) if entry.actor_user_id else None
        details = {}
        if entry.details_json:
            try:
                details = json.loads(entry.details_json)
            except json.JSONDecodeError:
                details = {}
        audit_payload.append({"entry": entry, "actor": actor, "details": details})
    users = list_users()
    assignee = get_user_by_id(alert.assigned_to_user_id) if alert.assigned_to_user_id else None
    can_edit_incident = user.get("role") in {"ADMIN", "EDITOR"}
    recent_activity = _recent_activity_for_entity(db, "incident", alert.id, limit=12)
    return templates.TemplateResponse(
        "alert_detail.html",
        {
            "request": request,
            "incident": alert,
            "dataset": dataset,
            "runs": runs,
            "notes": notes_payload,
            "audit_entries": audit_payload,
            "users": users,
            "assignee": assignee,
            "can_edit_incident": can_edit_incident,
            "recent_activity": recent_activity,
        },
    )


@app.post("/alerts/{alert_id}/update")
async def alert_update(
    alert_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: dict = Depends(require_editor),
):
    alert = db.query(Alert).filter(Alert.id == alert_id).first()
    if alert is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    form = await request.form()
    title = str(form.get("title") or "").strip()
    severity = str(form.get("severity") or "P2").strip().upper()
    assign_raw = str(form.get("assigned_to_user_id") or "").strip()
    if severity not in {"P1", "P2", "P3"}:
        raise HTTPException(status_code=400, detail="Invalid severity")
    assigned_to_user_id = int(assign_raw) if assign_raw else None
    if assigned_to_user_id and get_user_by_id(assigned_to_user_id) is None:
        raise HTTPException(status_code=400, detail="Assignee not found")

    previous = {
        "title": alert.title,
        "severity": alert.severity,
        "assigned_to_user_id": alert.assigned_to_user_id,
    }
    dataset = db.query(Dataset).filter(Dataset.id == alert.dataset_id).first()
    dataset_name = dataset.name if dataset else "dataset"
    alert.title = title or _default_incident_title(
        dataset_name=dataset_name,
        signature=alert.failing_checks_signature,
    )
    alert.severity = severity
    alert.assigned_to_user_id = assigned_to_user_id
    db.add(alert)
    after = {
        "title": alert.title,
        "severity": alert.severity,
        "assigned_to_user_id": alert.assigned_to_user_id,
    }
    if previous["assigned_to_user_id"] != after["assigned_to_user_id"]:
        log_activity(
            db,
            user_id=user.get("id"),
            action_type="ASSIGN",
            entity_type="incident",
            entity_id=alert.id,
            metadata={
                "before_assigned_to_user_id": previous["assigned_to_user_id"],
                "after_assigned_to_user_id": after["assigned_to_user_id"],
            },
        )
        _add_incident_audit(
            db,
            incident_id=alert.id,
            action="ASSIGN",
            actor_user_id=user.get("id"),
            details={
                "before_assigned_to_user_id": previous["assigned_to_user_id"],
                "after_assigned_to_user_id": after["assigned_to_user_id"],
            },
        )
    if previous["severity"] != after["severity"]:
        _add_incident_audit(
            db,
            incident_id=alert.id,
            action="SEVERITY_UPDATE",
            actor_user_id=user.get("id"),
            details={"before": previous["severity"], "after": after["severity"]},
        )
    if previous["title"] != after["title"]:
        _add_incident_audit(
            db,
            incident_id=alert.id,
            action="TITLE_UPDATE",
            actor_user_id=user.get("id"),
            details={"before": previous["title"], "after": after["title"]},
        )
    db.commit()
    return RedirectResponse(url=f"/alerts/{alert.id}", status_code=303)


@app.post("/alerts/{alert_id}/notes")
async def alert_add_note(
    alert_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: dict = Depends(require_editor),
):
    alert = db.query(Alert).filter(Alert.id == alert_id).first()
    if alert is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    form = await request.form()
    body = str(form.get("body") or "").strip()
    if not body:
        raise HTTPException(status_code=400, detail="Note body is required")
    note = IncidentNote(
        incident_id=alert.id,
        author_user_id=user["id"],
        body=body,
        created_at=datetime.utcnow(),
    )
    db.add(note)
    log_activity(
        db,
        user_id=user.get("id"),
        action_type="ADD_NOTE",
        entity_type="incident",
        entity_id=alert.id,
        metadata={"preview": body[:120]},
    )
    _add_incident_audit(
        db,
        incident_id=alert.id,
        action="NOTE_ADDED",
        actor_user_id=user.get("id"),
        details={"preview": body[:120]},
    )
    db.commit()
    return RedirectResponse(url=f"/alerts/{alert.id}", status_code=303)


@app.get("/runs/{run_id}", response_class=HTMLResponse)
def run_detail(
    run_id: int, request: Request, db: Session = Depends(get_db), _: dict = Depends(require_viewer)
):
    run = db.query(Run).filter(Run.id == run_id).first()
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    check_results = (
        db.query(CheckResult)
        .filter(CheckResult.run_id == run_id)
        .order_by(CheckResult.created_at.asc())
        .all()
    )
    incident_alert = (
        db.query(Alert)
        .filter(Alert.dataset_id == run.dataset_id, Alert.status.in_(["OPEN", "ACKED"]))
        .order_by(Alert.last_seen_at.desc())
        .first()
    )
    incident_checks = (
        [name for name in (incident_alert.failing_checks_signature or "").split(",") if name]
        if incident_alert
        else []
    )
    for result in check_results:
        if result.hint_json:
            result.hint = json.loads(result.hint_json)
        if result.explain_json:
            result.explain = json.loads(result.explain_json)
    return templates.TemplateResponse(
        "run_detail.html",
        {
            "request": request,
            "run": run,
            "check_results": check_results,
            "incident_alert": incident_alert,
            "incident_checks": incident_checks,
        },
    )


@app.get("/runs/{run_id}/events")
def run_events(run_id: int, db: Session = Depends(get_db), _: dict = Depends(require_viewer)):
    run = db.query(Run).filter(Run.id == run_id).first()
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    results = (
        db.query(CheckResult)
        .filter(CheckResult.run_id == run_id)
        .order_by(CheckResult.created_at.asc())
        .all()
    )
    previous_run = (
        db.query(Run)
        .filter(Run.dataset_id == run.dataset_id, Run.id < run.id)
        .order_by(Run.id.desc())
        .first()
    )
    previous_results_map: dict[str, CheckResult] = {}
    if previous_run:
        previous_results = (
            db.query(CheckResult)
            .filter(CheckResult.run_id == previous_run.id)
            .all()
        )
        previous_results_map = {r.check_type: r for r in previous_results}

    def _duration_ms(result: CheckResult) -> int | None:
        if result.duration_ms is not None:
            return result.duration_ms
        if result.started_at and result.finished_at:
            delta = result.finished_at - result.started_at
            return int(delta.total_seconds() * 1000)
        return None

    def _diff_status(current: CheckResult, previous: CheckResult | None) -> str | None:
        if previous is None:
            return "NEW_FAIL" if current.status == "FAIL" else None
        if current.status == "FAIL" and previous.status != "FAIL":
            return "NEW_FAIL"
        if current.status != "FAIL" and previous.status == "FAIL":
            return "RESOLVED"
        if current.status == "FAIL" and previous.status == "FAIL":
            return "REGRESSION"
        return None

    def _is_changed(current: CheckResult, previous: CheckResult | None, diff_status: str | None) -> bool:
        if diff_status is not None:
            return True
        if previous is None:
            return True
        return (
            current.status != previous.status
            or (current.value or "") != (previous.value or "")
            or (current.message or "") != (previous.message or "")
        )

    return {
        "run": {
            "id": run.id,
            "dataset_id": run.dataset_id,
            "status": run.status,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "previous_run_id": previous_run.id if previous_run else None,
        },
        "checks": [
            _build_check_payload(r, previous_results_map.get(r.check_type), _duration_ms, _diff_status, _is_changed)
            for r in results
        ],
    }


def _build_check_payload(
    current: CheckResult,
    previous: CheckResult | None,
    duration_fn,
    diff_fn,
    changed_fn,
) -> dict:
    diff_status = diff_fn(current, previous)
    return {
        "name": current.check_type,
        "status": current.status,
        "started_at": current.started_at,
        "finished_at": current.finished_at,
        "duration_ms": duration_fn(current),
        "value": current.value,
        "threshold": current.threshold,
        "message": current.message,
        "sql": current.sql,
        "hint": json.loads(current.hint_json) if current.hint_json else None,
        "explain": json.loads(current.explain_json) if current.explain_json else None,
        "diff_status": diff_status,
        "is_changed": changed_fn(current, previous, diff_status),
        "previous_status": previous.status if previous else None,
        "previous_value": previous.value if previous else None,
    }


@app.middleware("http")
async def add_request_id(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.request_id = request_id
    request.state.current_user = None
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response
