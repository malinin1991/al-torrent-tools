"""Миграция и запуск на PostgreSQL только в отдельной временной схеме."""
import asyncio

from alembic import command
from sqlalchemy import inspect, select
from sqlalchemy.orm import sessionmaker

from app.api.rest import job_runner
from app.db.models import JobRecoveryRow
from app.jobs import torrent_recovery as recovery
from app.services import job_runner as dispatch
import test_migration_0029_backoffice_torrent_cache as history

pg = history.pg


def test_recovery_report_upgrade_run_cascade_and_downgrade(pg, tmp_path, monkeypatch):
    engine, config = pg
    command.upgrade(config, "0031_monitoring")
    history._seed_durable_history(engine)
    before = history._durable_snapshot(engine)
    command.upgrade(config, "0032_recovery_reports")
    assert history._durable_snapshot(engine) == {**before, "job_recovery_rows": []}
    inspector = inspect(engine)
    assert inspector.get_pk_constraint("job_recovery_rows")["constrained_columns"] == ["job_id", "archive_id"]
    assert [fk["referred_table"] for fk in inspector.get_foreign_keys("job_recovery_rows")] == ["jobs"]

    factory = sessionmaker(engine)
    monkeypatch.setattr(dispatch, "engine", engine)
    monkeypatch.setattr(recovery, "SessionLocal", factory)
    monkeypatch.setenv("TORRENT_STORAGE_DIR", str(tmp_path))
    with factory() as db:
        params = recovery.validate_params({"ids": [1, 2]})
        job = job_runner.create_job(db, recovery.JOB_TYPE, params)
        job = asyncio.run(job_runner.run_job(db, job.id))
        assert job.status == "partial" and job.result_json["processed"] == 2
        report = db.scalars(select(JobRecoveryRow.payload).where(
            JobRecoveryRow.payload["category"].as_string() == "error"
        ).order_by(JobRecoveryRow.archive_id)).all()
        assert [row["status"] for row in report] == ["unsafe_path", "no_record"]
        db.delete(job)
        db.commit()
    assert history._durable_snapshot(engine) == {**before, "job_recovery_rows": []}
    command.downgrade(config, "0031_monitoring")
    assert history._durable_snapshot(engine) == before
