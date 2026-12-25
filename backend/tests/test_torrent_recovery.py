"""Dry-run работает с синтетическими .torrent и изолированной БД."""

import json
import os
from contextlib import ExitStack
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from qbittorrentapi import exceptions as qb_exc
from qbittorrentapi.torrents import TorrentInfoList
from requests import Response
from requests.adapters import HTTPAdapter
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import QbClient, Release, Setting, TorrentArchive, TorrentFile
from app.services.qbittorrent import torrent_info_hash
from app.services.torrent_policy import replace_trackers
from scripts import check_torrent_recovery as audit


@compiles(JSONB, "sqlite")
def _jsonb(*args, **kwargs):
    return "JSON"


def torrent(name=b"test", announce=b"http://tr.libria.fun:2710/announce"):
    # Несортированные ключи info специально проверяют хеш исходной секции.
    return (b"d8:announce%d:%s4:infod4:name%d:%s6:lengthi7e12:piece lengthi8e6:pieces20:"
            % (len(announce), announce, len(name), name) + b"x" * 20 + b"ee")


DATA = torrent()
HASH = torrent_info_hash(DATA)
KEY = "test-private-key"
PASSWORD = "test-private-password"


class FakeClient:
    """Реальная обёртка списка qB, разрешены только чтение и вход/выход."""

    def __init__(self):
        self.payloads = {HASH: DATA}
        self.calls = []
        self.login_error = None
        self.inventory = None

    def auth_log_in(self):
        self.calls.append("login")
        if self.login_error:
            raise self.login_error

    def auth_log_out(self):
        self.calls.append("logout")

    def torrents_info(self, *, torrent_hashes):
        self.calls.append(("list", torrent_hashes))
        if self.inventory is not None:
            return self.inventory
        return TorrentInfoList([{"hash": h.upper(), "state": "missingFiles"} for h in self.payloads])

    def torrents_export(self, *, torrent_hash):
        self.calls.append(("export", torrent_hash))
        data = self.payloads[torrent_hash]
        if isinstance(data, Exception):
            raise data
        return data


@pytest.fixture
def lab(tmp_path, monkeypatch, capsys):
    engine = create_engine("sqlite://")
    for model in (QbClient, Setting, Release, TorrentArchive, TorrentFile):
        model.__table__.create(engine)
    factory = sessionmaker(engine, autoflush=False)
    monkeypatch.setenv("TORRENT_STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(audit.settings, "anilibria_passkey", "env-key")
    clients = {role: FakeClient() for role in audit.ROLES}
    activity = []

    def connect(**kwargs):
        activity.append("connect")
        assert kwargs["password"] == PASSWORD
        assert kwargs["RAISE_NOTIMPLEMENTEDERROR_FOR_UNIMPLEMENTED_API_ENDPOINTS"]
        return clients[kwargs["host"]]

    monkeypatch.setattr(audit.qbittorrentapi, "Client", connect)
    seed = Session(engine)
    for role in clients:
        seed.add(QbClient(name=role, host=role, username="user", password_encrypted=PASSWORD, role=role))
    release = Release(release_id=91, source="site")
    archive = TorrentArchive(id=214, release_id=91, torrent_id=42, info_hash=HASH,
                             file_path=f"data/torrents/{HASH}.torrent", file_size=7)
    file = TorrentFile(release_id=91, torrent_id=42, info_hash=HASH, relative_path="test", size=7,
                       selected=False, ui_status="new", is_checking=True)
    setting = Setting(key="anilibria_passkey", value=KEY)
    seed.add_all((archive, release, file, setting))

    def run(*args, code=0):
        seed.commit()
        seed.close()

        @event.listens_for(engine, "before_cursor_execute", retval=True)
        def watch(conn, cursor, statement, params, context, many):
            if statement == audit.READ_ONLY:
                # Такой же запрет записи для изолированных локальных тестов.
                activity.append("read_only")
                return "PRAGMA query_only=ON", params
            activity.append(statement.split()[0])
            return statement, params

        event.listen(engine, "commit", lambda conn: activity.append("commit"))
        event.listen(engine, "rollback", lambda conn: activity.append("rollback"))
        before = list(tmp_path.iterdir())
        result = audit.main([*args, "--delay-ms", "0"], session_factory=factory)
        stdout, stderr = capsys.readouterr()
        assert result == code, stdout
        assert not stderr
        assert not any(secret in stdout for secret in (KEY, PASSWORD, "env-key", "http://", "tr.libria"))
        assert list(tmp_path.iterdir()) == before
        assert activity[0] == "read_only" and "rollback" in activity
        assert set(activity) <= {"read_only", "SELECT", "rollback", "connect"}
        if "connect" in activity:
            assert activity.index("rollback") < activity.index("connect")
        lines = [json.loads(line) for line in stdout.splitlines()]
        assert all(line["dry_run"] for line in lines)
        assert lines[-1]["kind"] == ("error" if code == 2 else "summary")
        return lines[:-1], lines[-1]

    yield SimpleNamespace(run=run, db=seed, row=archive, file=file, release=release,
                          setting=setting, root=tmp_path, **clients)
    seed.close()
    engine.dispose()


def test_dry_run_prefers_master_reads_both_and_closes_db_first(lab):
    lab.row.api_present = False
    lab.row.superseded = True
    lab.row.info_hash = HASH.upper()
    lab.master.payloads[HASH] = torrent(announce=b"http://tr.libria.fun:2710/announce?pk=" + KEY.encode())
    rows, summary = lab.run("--ids", "214", "214")
    row, = rows
    assert row["status"] == "verified" and row["source"] == "master"
    assert row["master"] == dict(status="verified", size=7, files=1, size_ok=True,
                                 files_ok=True, trackers="ok")
    assert row["slave"] == {"status": "present_unchecked"}
    assert summary["counts"] == {"verified": 1}
    assert summary["verified_sources"] == {"master": 1}
    assert lab.master.calls == ["login", ("list", [HASH]), ("export", HASH), "logout"]
    assert lab.slave.calls == ["login", ("list", [HASH]), "logout"]


def test_both_checks_exports_and_never_uses_another_version_of_same_id(lab):
    other = torrent(b"another")
    digest = torrent_info_hash(other)
    lab.db.add(TorrentArchive(id=215, release_id=91, torrent_id=42, info_hash=digest,
                              file_path=f"{digest}.torrent", file_size=7))
    lab.db.add(TorrentFile(release_id=91, torrent_id=42, info_hash=digest,
                           relative_path="another", size=7))
    lab.slave.payloads[digest] = other
    lab.master.payloads["a" * 40] = other
    rows, summary = lab.run("--range", "214", "215", "--both")
    assert [r["source"] for r in rows] == ["master", "slave"]
    assert rows[0]["slave"]["status"] == "verified"
    assert rows[1]["master"]["status"] == "absent"
    assert rows[1]["slave"]["trackers"] == "would_update"
    assert summary["by_role"]["slave"] == {"verified": 2}
    assert summary["verified_sources"] == {"master": 1, "slave": 1}
    assert ("export", "a" * 40) not in lab.master.calls


@pytest.mark.parametrize(("payload", "outcome"), [
    (torrent(b"other"), "hash_mismatch"),
    (DATA + b"trash", "invalid_torrent"),
    (b"<html>not a torrent</html>", "invalid_torrent"),
    (None, "invalid_torrent"),
    (qb_exc.HTTP404Error(PASSWORD), "http_404"),
    (qb_exc.Conflict409Error(PASSWORD), "http_409"),
    (NotImplementedError(PASSWORD), "unsupported"),
    (qb_exc.Forbidden403Error(PASSWORD), "auth_error"),
    (TimeoutError(PASSWORD), "unavailable"),
])
def test_slave_fallback_on_rejected_or_unavailable_master(lab, payload, outcome):
    lab.master.payloads[HASH] = payload
    rows, summary = lab.run("--ids", "214", code=1)
    assert rows[0]["master"]["status"] == outcome
    assert rows[0]["source"] == "slave"
    assert summary["counts"] == {"verified": 1}
    assert summary["by_role"]["master"] == {outcome: 1}


def test_both_reveals_bad_second_copy(lab):
    lab.slave.payloads[HASH] = torrent(b"wrong")
    rows, _ = lab.run("--both", "--ids", "214", code=1)
    assert rows[0]["source"] == "master"
    assert rows[0]["slave"]["status"] == "hash_mismatch"


def test_unreachable_client_after_inventory_does_not_block_slave(lab):
    lab.master.payloads[HASH] = TimeoutError(PASSWORD)
    for i in range(215, 218):
        lab.db.add(TorrentArchive(id=i, release_id=91, torrent_id=i, info_hash=HASH,
                                  file_path=f"{HASH}.torrent", file_size=7))
    rows, summary = lab.run("--range", "214", "217", code=1)
    assert rows[-1]["master"]["status"] == "interrupted"
    assert lab.master.calls.count(("export", HASH)) == 3
    assert summary["verified_sources"] == {"slave": 4}


def test_inventory_uses_bounded_requests_and_one_login(lab):
    wanted = {f"{i:040x}" for i in range(201)}
    lab.master.payloads = dict.fromkeys(wanted)
    with ExitStack() as stack:
        source = audit._connect([dict(host="master", password=PASSWORD)], wanted, stack)
        assert source.hashes == wanted
    assert [len(call[1]) for call in lab.master.calls[1:-1]] == [100, 100, 1]
    assert lab.master.calls.count("login") == lab.master.calls.count("logout") == 1


def test_qb_library_exports_bytes_without_mutating_requests(monkeypatch):
    """Используем настоящий qbittorrent-api, заменяя только HTTP-транспорт."""
    seen = []

    def send(self, request, **kwargs):
        path = urlsplit(request.url).path.removeprefix("/api/v2/")
        seen.append(path)
        response = Response()
        response.request = request
        response.url = request.url
        response.status_code = 200
        response._content = {
            "auth/login": b"Ok.", "auth/logout": b"", "app/version": b"v5.1.0",
            "app/webapiVersion": b"2.11.4",
            "torrents/info": json.dumps([{"hash": HASH, "state": "stoppedUP"}]).encode(),
            "torrents/export": DATA,
        }[path]
        if path in ("torrents/info", "torrents/export"):
            params = parse_qs(request.body or urlsplit(request.url).query)
            assert params["hashes" if path == "torrents/info" else "hash"] == [HASH]
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    config = dict(host="https://qb.invalid", port=443, username="user", password=PASSWORD)
    row = dict(info_hash=HASH, expected_size=7, tracker_policy="site")
    with ExitStack() as stack:
        source = audit._connect([config], {HASH}, stack)
        result = source.check(row, [("test", 7)], KEY, skip=False, delay=0)
    assert result["status"] == "verified", seen
    assert seen.count("torrents/export") == 1 and seen[-1] == "auth/logout"


@pytest.mark.parametrize("reason", ["absent", "login", "malformed", "disabled", "ambiguous"])
def test_absence_requires_two_successful_inventories(lab, reason):
    lab.slave.payloads.clear()
    lab.master.payloads.clear()
    if reason == "login":
        lab.master.login_error = qb_exc.LoginFailed(PASSWORD)
    elif reason == "malformed":
        lab.master.inventory = [{"hash": "bad"}]
    elif reason == "disabled":
        lab.db.flush()
        lab.db.scalar(select(QbClient).filter_by(role="master")).enabled = False
    elif reason == "ambiguous":
        lab.db.add(QbClient(name="other", host="other", username="user", role="master"))
    rows, _ = lab.run("--ids", "214", code=1)
    assert rows[0]["status"] == ("not_found" if reason == "absent" else "incomplete")
    assert not any(c[0] == "export" for c in lab.master.calls + lab.slave.calls)
    if reason in ("disabled", "ambiguous"):
        assert lab.master.calls == []


@pytest.mark.parametrize(("issue", "expected"), [
    ("size", "size_mismatch"), ("path", "files_mismatch"), ("per_file_size", "files_mismatch"),
    ("no_size", "review"), ("empty", "review"), ("stale_key", "review"), ("no_key", "review"),
])
def test_missing_evidence_and_mismatches(lab, monkeypatch, issue, expected):
    if issue == "size":
        lab.row.file_size = 8
    elif issue == "path":
        lab.file.relative_path = "moved/test"
    elif issue == "per_file_size":
        lab.file.size = 8
    elif issue == "no_size":
        lab.row.file_size = None
    elif issue == "empty":
        lab.db.expunge(lab.file)
    elif issue == "stale_key":
        lab.master.payloads[HASH] = torrent(announce=b"http://tr.libria.fun:2710/announce?pk=old")
    else:
        lab.setting.value = ""
        monkeypatch.setattr(audit.settings, "anilibria_passkey", "")
    lab.slave.payloads.clear()
    rows, _ = lab.run("--ids", "214", code=1)
    assert rows[0]["master"]["status"] == expected
    assert rows[0]["status"] == ("review" if expected == "review" else "rejected")
    if issue == "empty":
        assert rows[0]["master"]["files_ok"] is None
    if issue == "no_size":
        assert rows[0]["master"]["size_ok"] is None
    if issue == "stale_key":
        assert rows[0]["master"]["trackers"] == "check_passkey"


@pytest.mark.parametrize("sticky", [True, False])
def test_backoffice_policy_for_current_and_returned_releases(lab, sticky):
    lab.release.source = "site" if sticky else "backoffice"
    lab.row.backoffice_trackers = sticky
    lab.slave.payloads[HASH] = replace_trackers(DATA, KEY)
    rows, _ = lab.run("--ids", "214", "--both")
    assert rows[0]["tracker_policy"] == "backoffice"
    assert rows[0]["master"]["trackers"] == "would_update"
    assert rows[0]["slave"]["trackers"] == "ok"


def test_invalid_tracker_preparation_cannot_change_info(lab, monkeypatch):
    lab.row.backoffice_trackers = True
    monkeypatch.setattr(audit, "replace_trackers", lambda data, key: torrent(b"different"))
    rows, _ = lab.run("--ids", "214", code=1)
    assert rows[0]["status"] == "rejected"
    assert rows[0]["master"]["status"] == "info_changed"


@pytest.mark.parametrize("issue", ["existing", "link", "empty", "outside", "bad_hash"])
def test_no_qb_for_regular_files_or_unsafe_paths(lab, issue):
    target = lab.root / f"{HASH}.torrent"
    if issue == "existing":
        target.write_bytes(b"untouched")
        lab.row.file_path = str(target)
    elif issue == "link":
        target.symlink_to(lab.root / "missing")
    elif issue == "empty":
        target.touch()
    elif issue == "outside":
        lab.row.file_path = str(lab.root.parent / target.name)
    else:
        lab.row.info_hash = "b" * 64
    rows, _ = lab.run("--ids", "214", code=0 if issue == "existing" else 1)
    assert rows[0]["status"] == {"existing": "existing", "outside": "unsafe_path",
                                 "bad_hash": "unsupported_hash"}.get(issue, "storage_error")
    assert lab.master.calls == lab.slave.calls == []
    if issue == "existing":
        assert target.read_bytes() == b"untouched"


def test_no_record(lab):
    rows, summary = lab.run("--ids", "777", "214", code=1)
    assert rows[1]["status"] == "no_record"
    assert summary["total"] == 2


def test_empty_selection_fails_closed(lab):
    _, summary = lab.run("--range", "1", "213", code=2)
    assert summary["status"] == "empty_selection"
    assert lab.master.calls == lab.slave.calls == []


def test_no_creation_of_missing_storage_root(lab, monkeypatch):
    root = lab.root / "missing"
    monkeypatch.setenv("TORRENT_STORAGE_DIR", str(root))
    _, result = lab.run("--ids", "214", code=2)
    assert result["status"] == "storage_unavailable"
    assert not root.exists()
    assert lab.master.calls == lab.slave.calls == []


@pytest.mark.parametrize("args", [
    [], ["--ids", "0"], ["--range", "214", "1"], ["--ids", "1", "--apply"],
    ["--range", "1", "2", "--ids", "214"], ["--ids", "1", "--delay-ms", "-1"],
])
def test_explicit_scope_and_no_write_mode(args):
    with pytest.raises(SystemExit) as exc:
        audit.main(args, session_factory=lambda: pytest.fail("unexpected database access"))
    assert exc.value.code == 2


def test_snapshot_failure_is_sanitized_and_rolled_back(capsys):
    class BrokenSession:
        rolled_back = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def execute(self, query):
            assert str(query) == audit.READ_ONLY
            raise RuntimeError(PASSWORD)

        def rollback(self):
            self.rolled_back = True

    db = BrokenSession()
    assert audit.main(["--ids", "214"], session_factory=lambda: db) == 2
    result = capsys.readouterr()
    assert PASSWORD not in result.out + result.err
    assert json.loads(result.out)["status"] == "snapshot_failed"
    assert db.rolled_back


def test_exact_multifile_tree_including_unselected_files():
    data = (b"d4:infod4:name4:show5:filesld6:lengthi3e4:pathl1:a4:testee"
            b"d6:lengthi4e4:pathl1:b4:testeee12:piece lengthi4e6:pieces40:" + b"x" * 40 + b"ee")
    row = dict(info_hash=torrent_info_hash(data), tracker_policy="backoffice", expected_size=7)
    history = [("show/b/test", 4), ("show/a/test", 3)]
    assert audit._check_export(data, row, history, KEY)["status"] == "verified"
    for wrong in [history[:1], [("show/b/test", 3), ("show/a/test", 4)], [("test", 4), ("test", 3)]]:
        assert audit._check_export(data, row, wrong, KEY)["status"] == "files_mismatch"


@pytest.mark.parametrize("data", [
    torrent(b".."), torrent(b"/a"), torrent(b"x\\y"), torrent(b""),
    DATA.replace(b"lengthi7e", b"lengthi-1e"), DATA.replace(b"lengthi8e", b"lengthi2e"),
    DATA.replace(b"6:lengthi7e", b""), DATA.replace(b"6:pieces", b"6:ignore"),
])
def test_matching_hash_alone_does_not_make_invalid_info_restorable(data):
    row = dict(info_hash=torrent_info_hash(data), tracker_policy="site", expected_size=7)
    assert audit._check_export(data, row, [], KEY)["status"] == "invalid_torrent"


def test_postgres_read_only_snapshot_without_persistent_tables(tmp_path, monkeypatch, capsys):
    url = os.getenv("ALTT_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Не задана отдельная ALTT_TEST_POSTGRES_URL")
    monkeypatch.setenv("TORRENT_STORAGE_DIR", str(tmp_path))
    engine = create_engine(url)
    try:
        # pg_temp принадлежит исключительно этому соединению и исчезает при его закрытии.
        with engine.connect() as conn:
            conn.execution_options(schema_translate_map={None: "pg_temp"})
            for model in (QbClient, Setting, Release, TorrentArchive, TorrentFile):
                model.__table__.create(conn)
            conn.execute(TorrentArchive.__table__.insert().values(
                id=214, release_id=91, torrent_id=42, info_hash=HASH, file_path=f"{HASH}.torrent",
            ))
            conn.commit()
            states = []

            class ObservedSession(Session):
                def rollback(self):
                    states.append(self.execute(text("SHOW transaction_read_only")).scalar_one())
                    states.append(self.execute(text("SHOW transaction_isolation")).scalar_one())
                    super().rollback()

            code = audit.main(["--ids", "214"], session_factory=lambda: ObservedSession(conn))
            assert code == 1
            assert states == ["on", "repeatable read"]
            assert not conn.in_transaction()
            row = json.loads(capsys.readouterr().out.splitlines()[0])
            assert row["status"] == "incomplete" and row["master"]["status"] == "not_configured"
    finally:
        engine.dispose()
