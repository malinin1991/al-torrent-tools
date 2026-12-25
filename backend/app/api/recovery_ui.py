"""Запуск и просмотр проверки .torrent. Отчёт всегда берётся из снимка джоба."""

from io import BytesIO
import json

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Job, JobRecoveryRow
from app.db.session import get_db
from app.jobs.torrent_recovery import CATEGORIES, JOB_TYPE, form_params
from app.services.job_runner import (
    JobAlreadyRunningError, JobRunner, STATUS_PENDING, STATUS_RUNNING, cancel_jobs_by_ids, request_stop,
)
from app.utils.datetime_fmt import as_utc_iso


def _url(job_id):
    return f"/jobs?job_type={JOB_TYPE}&job_id={job_id}#job-detail-live"


def _job(db, job_id, *, lock=False):
    query = select(Job).where(Job.id == job_id, Job.type == JOB_TYPE)
    job = db.scalar(query.with_for_update() if lock else query)
    if job is None:
        raise HTTPException(404, "Проверка не найдена")
    return job


def _rows(job):
    # Верхняя граница взята из той же транзакции, что и счётчики.
    # Новые порции активного задания не попадут в уже начатую выгрузку.
    last_id = (job.result_json or {}).get("last_archive_id")
    if last_id is None:
        raise HTTPException(404, "В отчёте пока нет записей")
    return select(JobRecoveryRow.payload).where(
        JobRecoveryRow.job_id == job.id, JobRecoveryRow.archive_id <= last_id,
    ).order_by(JobRecoveryRow.archive_id)


def create_recovery_router(templates: Jinja2Templates, runner: JobRunner) -> APIRouter:
    router = APIRouter()
    templates.env.globals["recovery_categories"] = CATEGORIES

    @router.post("/actions/run/torrent_recovery")
    async def start(request: Request, archive_ids: str = Form("", max_length=120000),
                    target_role: str = Form("both"), dry_run: bool = Form(True),
                    apply: bool = Form(False), db: Session = Depends(get_db)):
        htmx = request.headers.get("HX-Request") == "true"
        try:
            if apply or not dry_run:
                raise ValueError("Разрешена только проверка dry-run без записи.")
            params = form_params(archive_ids, target_role)
        except ValueError as exc:
            if htmx:
                return PlainTextResponse(str(exc))
            raise HTTPException(422, str(exc)) from exc
        try:
            job_id = runner.create_job(db, JOB_TYPE, params).id
        except JobAlreadyRunningError as exc:
            message = f"Уже выполняется проверка #{exc.running_job_id}. Новый запуск не создан."
            if htmx:
                return templates.TemplateResponse(request, "partials/action_result.html", {
                    "message": message, "job_link": _url(exc.running_job_id),
                })
            raise HTTPException(409, message) from exc
        runner.schedule_job(job_id)
        if htmx:
            return Response(headers={"HX-Redirect": _url(job_id)})
        return RedirectResponse(_url(job_id), status_code=303)

    @router.post("/jobs/{job_id}/recovery/stop")
    def stop(job_id: int, db: Session = Depends(get_db)):
        # Старая вкладка не может остановить новый запуск с другими параметрами.
        job = _job(db, job_id, lock=True)
        if job.status == STATUS_PENDING:
            cancel_jobs_by_ids(db, [job_id], reason="Проверка остановлена до старта")
        elif job.status == STATUS_RUNNING:
            request_stop(db, job_id)
        return RedirectResponse(_url(job_id), status_code=303)

    @router.get("/jobs/{job_id}/recovery", response_class=HTMLResponse)
    def report(request: Request, job_id: int, category: str = "", page: int = Query(1, ge=1, le=200),
               db: Session = Depends(get_db)):
        job = _job(db, job_id)
        query = _rows(job)
        if category:
            if category not in CATEGORIES:
                raise HTTPException(422, "Неизвестная категория")
            query = query.where(JobRecoveryRow.payload["category"].as_string() == category)
        rows = db.scalars(query.offset((page - 1) * 50).limit(51)).all()
        return templates.TemplateResponse(request, "recovery_report.html", {
            "selected_job": job, "rows": rows[:50], "page": page,
            "category": category, "more": len(rows) > 50,
        }, headers={"Cache-Control": "no-store"})

    @router.get("/jobs/{job_id}/recovery.jsonl")
    def download(job_id: int, db: Session = Depends(get_db)):
        job = _job(db, job_id)
        output = BytesIO()
        count = 0

        def write(**fields):
            output.write((json.dumps(fields, ensure_ascii=False) + "\n").encode())

        for row in db.scalars(_rows(job).execution_options(yield_per=200)):
            write(kind="archive", dry_run=True, **row)
            count += 1
        if count != job.result_json["processed"]:
            raise HTTPException(409, "Не удалось получить все строки отчёта")
        write(kind="summary", job_id=job_id, job_status=job.status, **job.result_json,
              target_role=job.params_json["target_role"], finished_at=as_utc_iso(job.finished_at) or None)
        return Response(output.getvalue(), media_type="application/x-ndjson", headers={
            "Content-Disposition": f'attachment; filename="torrent-recovery-{job_id}.jsonl"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        })

    return router
