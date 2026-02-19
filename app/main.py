from __future__ import annotations

from datetime import datetime

from fastapi import Depends, FastAPI, HTTPException, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.config_loader import load_config_files
from app.db import Base, ENGINE, SessionLocal, get_db
import json
import uuid
import logging

from app.models import Alert, CheckResult, Dataset, Run
from app.runner import run_dataset_checks
from app.scheduler import SCHEDULER, start_scheduler, stop_scheduler

logging.basicConfig(level=logging.INFO)

app = FastAPI(title="Data Quality Monitor")
templates = Jinja2Templates(directory="app/templates")


def _load_config_map() -> dict[str, dict]:
    configs = load_config_files()
    config_map = {}
    for dataset_cfg in configs:
        config_map[dataset_cfg["name"]] = dataset_cfg
    return config_map


def _sync_datasets(db: Session, config_map: dict[str, dict]) -> None:
    for cfg in config_map.values():
        dataset = db.query(Dataset).filter(Dataset.name == cfg["name"]).first()
        if dataset is None:
            dataset = Dataset(
                name=cfg["name"],
                description=cfg.get("description"),
                table_name=cfg["table"],
                timestamp_col=cfg.get("timestamp_col"),
                partition_col=cfg.get("partition_col"),
            )
            db.add(dataset)
        else:
            dataset.description = cfg.get("description")
            dataset.table_name = cfg["table"]
            dataset.timestamp_col = cfg.get("timestamp_col")
            dataset.partition_col = cfg.get("partition_col")
        db.commit()


def _run_all_datasets(config_map: dict[str, dict]) -> None:
    db = SessionLocal()
    try:
        datasets = db.query(Dataset).all()
        for dataset in datasets:
            cfg = config_map.get(dataset.name)
            if not cfg:
                continue
            run_dataset_checks(dataset, cfg, db)
    finally:
        db.close()


@app.on_event("startup")
def on_startup():
    Base.metadata.create_all(bind=ENGINE)
    config_map = _load_config_map()
    db = SessionLocal()
    try:
        _sync_datasets(db, config_map)
    finally:
        db.close()

    app.state.config_map = config_map

    if not SCHEDULER.get_jobs():
        SCHEDULER.add_job(
            _run_all_datasets,
            "interval",
            minutes=15,
            args=[config_map],
            id="run_all_datasets",
            replace_existing=True,
        )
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


@app.get("/datasets", response_class=HTMLResponse)
def datasets_page(request: Request, db: Session = Depends(get_db)):
    datasets = db.query(Dataset).order_by(Dataset.name).all()
    latest_runs = {}
    for dataset in datasets:
        latest_runs[dataset.id] = (
            db.query(Run)
            .filter(Run.dataset_id == dataset.id)
            .order_by(Run.started_at.desc())
            .first()
        )
    return templates.TemplateResponse(
        "datasets.html",
        {"request": request, "datasets": datasets, "latest_runs": latest_runs},
    )


@app.get("/datasets/{dataset_id}", response_class=HTMLResponse)
def dataset_detail(dataset_id: int, request: Request, db: Session = Depends(get_db)):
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
    return templates.TemplateResponse(
        "dataset_detail.html",
        {
            "request": request,
            "dataset": dataset,
            "runs": runs,
            "latest_run": latest_run,
            "failures": failures,
            "current_alert": current_alert,
        },
    )


@app.post("/datasets/{dataset_id}/run-now")
def run_now(dataset_id: int, db: Session = Depends(get_db)):
    dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")

    config_map = app.state.config_map
    cfg = config_map.get(dataset.name)
    if not cfg:
        raise HTTPException(status_code=400, detail="Dataset config not found")

    run = run_dataset_checks(dataset, cfg, db)
    return {"run_id": run.id, "status": run.status}


@app.post("/alerts/{alert_id}/ack")
def ack_alert(
    alert_id: int,
    request: Request,
    acked_by: str | None = Form(None),
    db: Session = Depends(get_db),
):
    alert = db.query(Alert).filter(Alert.id == alert_id).first()
    if alert is None:
        raise HTTPException(status_code=404, detail="Alert not found")
    alert.status = "ACKED"
    alert.acked_at = datetime.utcnow()
    alert.acked_by = acked_by
    db.add(alert)
    db.commit()
    redirect_to = request.headers.get("referer", "/datasets")
    return RedirectResponse(url=redirect_to, status_code=303)


@app.get("/alerts", response_class=HTMLResponse)
def alerts_page(request: Request, db: Session = Depends(get_db)):
    alerts = (
        db.query(Alert, Dataset)
        .join(Dataset, Alert.dataset_id == Dataset.id)
        .filter(Alert.status.in_(["OPEN", "ACKED"]))
        .order_by(Alert.last_seen_at.desc())
        .all()
    )
    return templates.TemplateResponse(
        "alerts.html", {"request": request, "alerts": alerts}
    )


@app.get("/runs/{run_id}", response_class=HTMLResponse)
def run_detail(run_id: int, request: Request, db: Session = Depends(get_db)):
    run = db.query(Run).filter(Run.id == run_id).first()
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    check_results = (
        db.query(CheckResult)
        .filter(CheckResult.run_id == run_id)
        .order_by(CheckResult.created_at.asc())
        .all()
    )
    for result in check_results:
        if result.hint_json:
            result.hint = json.loads(result.hint_json)
        if result.explain_json:
            result.explain = json.loads(result.explain_json)
    return templates.TemplateResponse(
        "run_detail.html",
        {"request": request, "run": run, "check_results": check_results},
    )


@app.get("/runs/{run_id}/events")
def run_events(run_id: int, db: Session = Depends(get_db)):
    run = db.query(Run).filter(Run.id == run_id).first()
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    results = (
        db.query(CheckResult)
        .filter(CheckResult.run_id == run_id)
        .order_by(CheckResult.created_at.asc())
        .all()
    )

    def _duration_ms(result: CheckResult) -> int | None:
        if result.duration_ms is not None:
            return result.duration_ms
        if result.started_at and result.finished_at:
            delta = result.finished_at - result.started_at
            return int(delta.total_seconds() * 1000)
        return None

    return {
        "run": {
            "id": run.id,
            "status": run.status,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
        },
        "checks": [
            {
                "name": r.check_type,
                "status": r.status,
                "started_at": r.started_at,
                "finished_at": r.finished_at,
                "duration_ms": _duration_ms(r),
                "value": r.value,
                "threshold": r.threshold,
                "message": r.message,
                "sql": r.sql,
                "hint": json.loads(r.hint_json) if r.hint_json else None,
                "explain": json.loads(r.explain_json) if r.explain_json else None,
            }
            for r in results
        ],
    }
@app.middleware("http")
async def add_request_id(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response
