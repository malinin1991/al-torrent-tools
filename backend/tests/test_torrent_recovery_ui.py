"""Полный путь форма → JobRunner → живой результат → отчёт на синтетических данных."""
import asyncio
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app import main
from app.db.models import Job, JobLog, JobRecoveryRow, QbClient, Release, Setting, TorrentArchive, TorrentFile
from app.db.session import get_db
from app.jobs import torrent_recovery as recovery
from app.services import job_runner
from app.services.ui_events import channel_token
from test_torrent_recovery import FakeClient, KEY, PASSWORD, audit, torrent, torrent_info_hash


@pytest.fixture
def ui(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'jobs.db'}"
    engine = create_engine(url)
    snapshot = create_engine(url)
    root = tmp_path / "torrents"
    root.mkdir()
    monkeypatch.setenv("TORRENT_STORAGE_DIR", str(root))

    @event.listens_for(engine, "connect")
    def connect(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")
        conn.create_function("pg_advisory_xact_lock", 1, lambda key: 1)

    @event.listens_for(snapshot, "before_cursor_execute", retval=True)
    def read_only(conn, cursor, statement, params, context, many):
        if statement == audit.READ_ONLY:
            return "PRAGMA query_only=ON", params
        assert statement.startswith("SELECT")
        return statement, params

    factory = sessionmaker(engine)
    for model in (Job, JobLog, JobRecoveryRow, QbClient, Setting, Release, TorrentArchive, TorrentFile):
        model.__table__.create(engine)
    clients = {r: FakeClient() for r in audit.ROLES}
    hashes = {}
    with factory() as db:
        db.add(Setting(key="anilibria_passkey", value=KEY))
        db.add(Release(release_id=91, source="site"))
        for role, client in clients.items():
            db.add(QbClient(name=role, host=role, username="user", password_encrypted=PASSWORD, role=role))
            client.payloads.clear()
        for i in range(214, 221):
            name = f"demo-{i}"
            data = torrent(name.encode())
            h = hashes[i] = torrent_info_hash(data)
            db.add(TorrentArchive(id=i, release_id=91, torrent_id=i, info_hash=h, file_size=7,
                                  file_path=f"{h}.torrent", api_present=False, superseded=True))
            db.add(TorrentFile(release_id=91, torrent_id=i, info_hash=h, relative_path=name,
                               size=7, ui_status="new", selected=False, is_checking=True))
            if i == 214:
                (root / f"{h}.torrent").write_bytes(b"untouched")
            if i in (214, 215, 216, 219, 220):
                clients["master"].payloads[h] = data
            if i in (214, 215, 217, 220):
                clients["slave"].payloads[h] = data
        clients["master"].payloads[hashes[219]] = torrent(b"wrong")
        clients["slave"].payloads[hashes[220]] = TimeoutError(PASSWORD)
        db.commit()

    @event.listens_for(engine, "before_cursor_execute")
    def monitor(conn, cursor, statement, params, context, many):
        if statement.startswith(("UPDATE", "INSERT", "DELETE")):
            assert not any(name in statement for name in (
                "torrent_archive", "torrent_files", "releases", "settings", "qb_clients",
            )), statement

    def sessions():
        with factory() as db:
            yield db

    dispatched = []
    monkeypatch.setattr(recovery, "SessionLocal", sessionmaker(snapshot))
    monkeypatch.setattr(audit.qbittorrentapi, "Client", lambda **kw: clients[kw["host"]])
    monkeypatch.setattr(audit, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(job_runner, "_hold_run_lock", lambda _: object())
    monkeypatch.setattr(job_runner, "_release_run_lock", lambda *_: None)
    monkeypatch.setattr(main.job_runner, "schedule_job", dispatched.append)
    monkeypatch.setattr(main.templates, "context_processors", [])
    monkeypatch.setitem(main.app.dependency_overrides, get_db, sessions)

    def run(job_id=1):
        with factory() as db:
            return asyncio.run(main.job_runner.run_job(db, job_id))

    # Без lifespan основной БД. Настоящие маршруты, включая порядок перед /actions/run/{job_type}.
    client = TestClient(main.app, follow_redirects=False)
    try:
        yield SimpleNamespace(http=client, db=factory, run=run, dispatched=dispatched,
                              hashes=hashes, root=root, **clients)
    finally:
        client.close()
        snapshot.dispose()
        engine.dispose()


def start(ui, ids="214-220", role="both"):
    return ui.http.post("/actions/run/torrent_recovery", data={"archive_ids": ids, "target_role": role},
                        headers={"HX-Request": "true"})


def download(ui, job_id=1):
    response = ui.http.get(f"/jobs/{job_id}/recovery.jsonl")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert "attachment" in response.headers["content-disposition"]
    assert all(value not in response.text for value in (PASSWORD, KEY, "tr.libria", "http://", "announce"))
    lines = [json.loads(line) for line in response.text.splitlines()]
    assert all(row["dry_run"] for row in lines)
    assert all(row["kind"] == "archive" for row in lines[:-1])
    assert lines[-1]["kind"] == "summary" and lines[-1]["processed"] == len(lines) - 1
    return lines[:-1], lines[-1]


def test_catalog_run_all_categories_persistent_filtered_report_and_no_writes(ui):
    form = ui.http.get("/jobs/catalog/live").text.split('id="job-run-torrent_recovery"', 1)[1].split("</form>", 1)[0]
    assert "Запустить dry-run" in form and "apply" not in form
    assert all(f'value="{r}"' in form for r in ("both", "master", "slave"))
    response = start(ui, "214 – 220")
    assert response.headers["HX-Redirect"] == "/jobs?job_type=torrent_recovery&job_id=1#job-detail-live"
    duplicate = start(ui, "216", "master")
    assert "Новый запуск не создан" in duplicate.text and "job_id=1" in duplicate.text
    assert ui.dispatched == [1]
    assert ui.http.get("/jobs/1/recovery.jsonl").status_code == 404
    assert "Остановить проверку" in ui.http.get("/jobs/detail/live?job_id=1").text
    job = ui.run()
    assert job.status == "partial" and job.result_updated_at
    assert job.params_json == {"id_range": [214, 220], "target_role": "both", "dry_run": True}
    assert job.result_json["categories"] == dict(existing=1, both=1, master=2, slave=1, unavailable=1, error=1)
    assert job.result_json["processed"] == job.result_json["total"] == 7
    assert job.result_json["warnings"] == 1
    for client in (ui.master, ui.slave):
        assert ("export", ui.hashes[215]) in client.calls and ("export", ui.hashes[214]) not in client.calls
        assert client.calls[-1] == "logout"
    ui.master.payloads.clear()
    rows, summary = download(ui)
    assert [r["archive_id"] for r in rows] == list(range(214, 221))
    assert rows[-1]["slave"]["status"] == "unavailable" and rows[-1]["master"]["status"] == "verified"
    assert summary["scan_complete"] and summary["job_status"] == "partial"
    assert summary["categories"] == job.result_json["categories"]
    html = ui.http.get("/jobs?job_id=1").text
    assert "Результат синхронизации" not in html and "Проверено 7 из 7" in html
    assert "Скачать полный отчёт" in html and "Только slave" in html and "Доступен на обоих" in html
    filtered = ui.http.get("/jobs/1/recovery?category=error").text
    assert "<td>219</td>" in filtered and "hash_mismatch" in filtered and "<td>215</td>" not in filtered
    assert ui.http.get("/jobs/1/recovery?category=mystery").status_code == 422
    assert [p.read_bytes() for p in ui.root.iterdir()] == [b"untouched"]
    with ui.db() as db:
        assert all(f.ui_status == "new" and f.is_checking for f in db.scalars(select(TorrentFile)))
        assert all(a.superseded and not a.api_present for a in db.scalars(select(TorrentArchive)))
        assert PASSWORD not in "".join(db.scalars(select(JobLog.message)))
        db.delete(db.get(Job, 1))
        db.commit()
        assert db.scalar(select(JobRecoveryRow)) is None


@pytest.mark.parametrize("role,other", [("slave", "master"), ("master", "slave")])
def test_one_role_only_no_request_to_other_client(ui, role, other):
    assert start(ui, "215, 215 218", role).status_code == 200
    job = ui.run()
    assert job.params_json["ids"] == [215, 218] and job.status == "success"
    assert getattr(ui, other).calls == []
    rows, summary = download(ui)
    assert all(other not in r for r in rows)
    assert summary["categories"] == {role: 1, "unavailable": 1}
    assert set(summary["by_role"]) == {role}
    html = ui.http.get("/jobs/detail/live?job_id=1").text
    assert f"Доступен на {role}" in html and "Доступен на обоих" not in html


@pytest.mark.parametrize("scope", ["", "0", "9999999999", "-1", "3-1", "1-10001", "214,<b>", "1,,3", "2-4,9"])
def test_invalid_scope_never_scheduled(ui, scope):
    result = start(ui, scope)
    assert "HX-Redirect" not in result.headers and result.text
    assert "<b>" not in result.text
    assert ui.dispatched == []


@pytest.mark.parametrize("params", [
    {}, {"ids": [1], "id_range": [1, 2]}, {"id_range": [None, 2]}, {"ids": [False]}, {"ids": []},
    {"ids": [1], "target_role": "other"}, {"ids": [1], "apply": True}, {"ids": [1], "dry_run": False},
    {"ids": [1], "host": "http://external"}, {"ids": [1], "password": PASSWORD},
])
def test_no_forged_params_in_generic_api_or_handler(ui, params):
    assert ui.http.post("/api/jobs", json={"type": "torrent_recovery", "params": params}).status_code == 422
    with pytest.raises(ValueError):
        asyncio.run(recovery.run_torrent_recovery(None, 1, params))
    assert not ui.dispatched


def test_form_rejects_apply_and_invalid_role(ui):
    for extra in ({"apply": "true"}, {"dry_run": "false"}, {"target_role": "invalid"}):
        response = ui.http.post("/actions/run/torrent_recovery", data={"archive_ids": "214", **extra})
        assert response.status_code == 422
    assert not ui.dispatched


def test_stop_pending_and_stale_stop_cannot_cancel_next_job(ui):
    assert ui.http.post("/actions/run/torrent_recovery", data={"archive_ids": "214"}).status_code == 303
    assert ui.http.post("/jobs/1/recovery/stop").status_code == 303
    assert ui.run().status == "cancelled"
    assert ui.http.post("/api/jobs", json={"type": "torrent_recovery", "params": {"ids": [215]}}).status_code == 200
    ui.http.post("/jobs/1/recovery/stop")
    assert ui.run(2).status == "success"
    assert ui.dispatched == [1, 2]
    with ui.db() as db:
        db.add(Job(type="ongoing", status="running"))
        db.commit()
    assert ui.http.post("/jobs/3/recovery/stop").status_code == 404
    assert ui.http.get("/jobs/3/recovery").status_code == ui.http.get("/jobs/3/recovery.jsonl").status_code == 404


def test_progress_sse_then_stop_between_clients_keeps_only_complete_rows(ui, monkeypatch):
    start(ui)
    ticks = iter(range(0, 1000, 2))
    monkeypatch.setattr(recovery, "monotonic", lambda: next(ticks))
    original = ui.master.torrents_export
    observed = []

    def export(*, torrent_hash):
        with ui.db() as db:
            observed.append(channel_token(db, "jobs"))
        if torrent_hash == ui.hashes[216]:
            assert "Проверено 2 из 7" in ui.http.get("/jobs/detail/live?job_id=1").text
            before, _ = download(ui)
            assert len(before) == 2
            assert ui.http.post("/jobs/1/recovery/stop").status_code == 303
        return original(torrent_hash=torrent_hash)

    monkeypatch.setattr(ui.master, "torrents_export", export)
    result = ui.run()
    assert len(set(observed)) == 2
    assert result.status == "cancelled" and result.result_json["phase"] == "stopped"
    rows, summary = download(ui)
    assert [r["archive_id"] for r in rows] == [214, 215] and not summary["scan_complete"]
    assert ui.slave.calls[-1] == ui.master.calls[-1] == "logout"
    assert "частичный отчёт" in ui.http.get("/jobs/detail/live?job_id=1").text


def test_inventory_stop_is_not_a_qb_error_and_closes_session(ui, monkeypatch):
    start(ui)
    ticks = iter(range(1000))
    monkeypatch.setattr(recovery, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(ui.master, "auth_log_in", lambda: ui.http.post("/jobs/1/recovery/stop"))
    assert ui.run().status == "cancelled"
    assert ui.master.calls == ["logout"] and ui.slave.calls == []


def test_failed_snapshot_is_safe_and_does_not_query_clients(ui, monkeypatch):
    start(ui)
    monkeypatch.setattr(recovery, "SessionLocal", lambda: (_ for _ in ()).throw(RuntimeError(PASSWORD)))
    job = ui.run()
    assert job.status == "failed" and PASSWORD not in job.error
    assert ui.http.get("/jobs/1/recovery.jsonl").status_code == 404
    assert not ui.master.calls and not ui.slave.calls


def test_pagination_missing_ids_and_partial_on_no_record(ui):
    start(ui, " ".join(str(i) for i in range(51, 102)))
    job = ui.run()
    assert job.status == "partial" and job.result_json["categories"] == {"error": 51}
    assert not ui.master.calls and not ui.slave.calls
    first = ui.http.get("/jobs/1/recovery?category=error").text
    second = ui.http.get("/jobs/1/recovery?category=error&page=2").text
    assert "<td>100</td>" in first and "<td>101</td>" not in first
    assert "category=error&amp;page=2" in first and "<td>101</td>" in second
    assert "no_record" in second and "Далее" not in second


def test_realistic_batch_count_does_not_embed_report_in_job_or_lose_boundaries(ui):
    # 3065 отдельных ID, в том числе неизвестные. Ни одного настоящего экспорта.
    ui.master.payloads.clear()
    ui.slave.payloads.clear()
    start(ui, ", ".join(map(str, range(214, 3279))))
    job = ui.run()
    assert job.status == "partial"
    assert job.result_json["processed"] == job.result_json["total"] == 3065
    assert len(json.dumps(job.result_json)) < 1000
    rows, summary = download(ui)
    assert [row["archive_id"] for row in rows] == list(range(214, 3279))
    assert summary["categories"] == {"existing": 1, "unavailable": 6, "error": 3058}


def test_stop_flushes_unsaved_rows_and_leaves_existing_file_alone(ui, monkeypatch):
    start(ui, "214,215")
    now = [0.0]
    monkeypatch.setattr(recovery, "monotonic", lambda: now[0])

    def stop_after_master(*, torrent_hash):
        assert ui.http.get("/jobs/1/recovery.jsonl").status_code == 404
        ui.http.post("/jobs/1/recovery/stop")
        now[0] = 0.3
        return ui.master.payloads[torrent_hash]

    monkeypatch.setattr(ui.master, "torrents_export", stop_after_master)
    assert ui.run().status == "cancelled"
    rows, summary = download(ui)
    assert [row["archive_id"] for row in rows] == [214]
    assert summary["processed"] == 1 and not summary["scan_complete"]
    assert ("export", ui.hashes[215]) not in ui.slave.calls
    assert [p.read_bytes() for p in ui.root.iterdir()] == [b"untouched"]
