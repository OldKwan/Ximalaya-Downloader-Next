"""Favorites protocol, snapshot ownership, durable batches, and Web API regression tests."""
import asyncio
import json
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from xdl.adapters.favorites import BrowserFavorites, parse_favorites_page
from xdl.adapters.store_sqlite import (SqliteTaskStore, _migrate_v1, _migrate_v2,
                                      _migrate_v3, _migrate_v4)
from xdl.adapters.sink_file import FileSink
from xdl.application.facade import Facade
from xdl.application.favorites import FavoritesService
from xdl.domain import DownloadTask, NamingPolicy, PlayUrl, TaskState, Track
from xdl.domain.favorites import FavoriteTrack, FavoritesIdentity, FavoritesPage
from xdl.errors import (ApiError, AuthError, CancelledByUser, ConfigError,
                        LoginRequiredError, RiskControlError, StorageError)
from xdl.frontends.web import create_app
from xdl.frontends.web_runtime import WebRuntime
from xdl.settings import Settings


IDENTITY = FavoritesIdentity("123", "测试账号", "chrome", "http")


class Reader:
    def __init__(self):
        self.account = IDENTITY
        self.tracks = [FavoriteTrack("1", "同名", "10", "专辑一"),
                       FavoriteTrack("2", "同名", "20", "专辑二")]
        self.pages = None

    def identity(self, *, refresh=False):
        return self.account

    def page(self, page):
        return self.pages[page - 1] if self.pages else FavoritesPage(self.tracks, len(self.tracks))


class Source:
    def __init__(self):
        self.resolved = []
        self.error = None

    async def open(self):
        pass

    async def close(self):
        pass

    async def get_track(self, track_id):
        self.resolved.append(track_id)
        if self.error:
            raise self.error
        return Track(track_id, "同名", [PlayUrl("MP3_32", "low.mp3"),
                                        PlayUrl("M4A_128", "high.m4a")])


class Sink:
    def write(self, url, path, reporter, cancel=None, progress_sink=None, expected_total=0):
        assert url == "high.m4a"
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"test audio")


@pytest.fixture
def app(tmp_path):
    settings = Settings(download_dir=str(tmp_path / "downloads"), max_attempts=1,
                        global_retry_rounds=0, task_db_path=str(tmp_path / "tasks.db"))
    reader = Reader()
    source = Source()
    store = SqliteTaskStore(settings.task_db_path)
    facade = Facade(source, Sink(), settings, store=store, favorites_reader=reader)
    yield facade, reader, source, store
    facade.close()


def refresh(facade):
    return facade.refresh_favorites()["snapshot_id"]


def test_verified_response_shape():
    body = json.loads((Path(__file__).parent / "fixtures/web_favorites_page.json").read_text(encoding="utf-8"))
    page = parse_favorites_page(body["data"], 1)
    assert [track.track_id for track in page.tracks] == ["1001", "1002"]
    assert page.tracks[0].album_title == "测试专辑"
    assert not page.has_more
    with pytest.raises(ApiError):
        parse_favorites_page(body["data"], 2)


def test_adapter_uses_verified_page_num_parameter():
    reader = BrowserFavorites(Settings())
    calls = []
    reader._get = lambda path, params: calls.append((path, params)) or {
        "tracksList": [], "totalCount": 0, "pageNum": 2, "hasMore": False,
    }
    reader.page(2)
    assert calls == [("/revision/my/getLikeTracks", {"pageNum": 2, "pageSize": 30})]


def test_snapshot_dedupes_pages_and_counts(app):
    facade, reader, _, _ = app
    a, b = reader.tracks
    reader.pages = [FavoritesPage([a], 2, 1, True), FavoritesPage([a, b], 2, 2, False)]
    refresh(facade)
    payload = facade.favorites(limit=1, offset=1)
    assert payload["snapshot"]["complete"]
    assert payload["snapshot"]["count"] == 2
    assert payload["tracks"][0]["track_id"] == "2"


@pytest.mark.parametrize("pages", [
    [FavoritesPage([], 2)],
    [FavoritesPage([FavoriteTrack("1", "a")], 2, 1, True),
     FavoritesPage([FavoriteTrack("1", "a")], 2, 2, True)],
    [FavoritesPage([FavoriteTrack("1", "a")], 2, 1, True), FavoritesPage([], 3, 2)],
])
def test_incomplete_snapshot_cannot_download(app, pages):
    facade, reader, source, _ = app
    reader.pages = pages
    with pytest.raises(ApiError):
        refresh(facade)
    payload = facade.favorites()
    assert not payload["snapshot"]["complete"]
    with pytest.raises(ConfigError):
        facade.download_favorites(payload["snapshot"]["id"], all_tracks=True)
    assert not source.resolved


def test_cancelled_refresh_preserves_incomplete_snapshot(app):
    facade, _, _, _ = app
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CancelledByUser):
        facade.refresh_favorites(cancel=cancel)
    assert not facade.favorites()["snapshot"]["complete"]


def test_empty_favorites(app):
    facade, reader, _, _ = app
    reader.tracks = []
    refresh(facade)
    assert facade.favorites()["snapshot"]["complete"]
    assert facade.favorites()["tracks"] == []


def test_stop_during_last_page_keeps_snapshot_incomplete(app):
    facade, reader, _, _ = app
    cancel = threading.Event()
    def final_page(page):
        cancel.set()
        return FavoritesPage(reader.tracks, 2)
    reader.page = final_page
    with pytest.raises(CancelledByUser):
        facade.refresh_favorites(cancel=cancel)
    assert not facade.favorites()["snapshot"]["complete"]


def test_highest_quality_distinct_names_and_idempotency(app):
    facade, _, source, store = app
    snapshot = refresh(facade)
    result = facade.download_favorites(snapshot, all_tracks=True)
    assert len(result.downloaded) == 2
    assert len(set(result.downloaded)) == 2
    assert all(path.endswith(".m4a") for path in result.downloaded)
    assert all(task.actual_format == "M4A_128" for task in store.favorites_tasks(IDENTITY.scope))
    again = facade.download_favorites(snapshot, all_tracks=True)
    assert len(again.skipped) == 2
    assert source.resolved == ["1", "2"]


def test_selection_exclusions_and_unknown_members(app):
    facade, _, _, store = app
    snapshot = refresh(facade)
    with pytest.raises(ValueError):
        facade.prepare_favorites(snapshot, track_ids=["999"])
    with pytest.raises(ValueError):
        facade.prepare_favorites(snapshot, all_tracks=True, track_ids=["1"])
    with pytest.raises(ValueError):
        facade.prepare_favorites(snapshot, all_tracks=True, exclude_track_ids=["999"])
    facade.download_favorites(snapshot, all_tracks=True, exclude_track_ids=["2"])
    assert [task.track_id for task in store.favorites_tasks(IDENTITY.scope)] == ["1"]


def test_account_browser_and_backend_ownership(app):
    facade, reader, _, _ = app
    snapshot = refresh(facade)
    for identity in [replace(IDENTITY, uid="456"), replace(IDENTITY, backend="pc"),
                     replace(IDENTITY, browser="edge")]:
        reader.account = identity
        with pytest.raises(ConfigError):
            facade.prepare_favorites(snapshot, all_tracks=True)


def test_changed_title_and_order_keep_path_and_missing_file_redownloads(app):
    facade, reader, source, _ = app
    snapshot = refresh(facade)
    original = facade.download_favorites(snapshot, track_ids=["1"]).downloaded[0]
    Path(original).unlink()
    reader.tracks.reverse()
    reader.tracks[1] = replace(reader.tracks[1], title="改名")
    snapshot = refresh(facade)
    result = facade.download_favorites(snapshot, track_ids=["1"])
    assert result.downloaded == [original]
    assert source.resolved == ["1", "1"]


def test_tasks_persist_before_resolving_and_resume_after_reopen(app):
    facade, reader, source, store = app
    snapshot = refresh(facade)
    facade.prepare_favorites(snapshot, all_tracks=True)
    assert not source.resolved
    path = store._path
    store.close()
    facade._store = SqliteTaskStore(path)
    result = facade.resume_favorites()
    assert len(result.downloaded) == 2


@pytest.mark.parametrize("resume_all", [False, True])
def test_resume_repairs_missing_completed_file(app, resume_all):
    facade, _, _, _ = app
    snapshot = refresh(facade)
    path = facade.download_favorites(snapshot, track_ids=["1"]).downloaded[0]
    Path(path).unlink()
    result = facade.resume()[-1] if resume_all else facade.resume_favorites()
    assert result.downloaded == [path]


def test_resume_all_keeps_existing_completed_favorite_files(app):
    facade, _, source, store = app
    snapshot = refresh(facade)
    path = facade.download_favorites(snapshot, track_ids=["1"]).downloaded[0]
    source.resolved.clear()
    assert store.other_favorites_pending("") == 0
    assert facade.resume() == []
    assert source.resolved == []
    assert Path(path).is_file()


def test_missing_completed_favorite_files_require_matching_identity(app):
    facade, reader, source, store = app
    snapshot = refresh(facade)
    path = facade.download_favorites(snapshot, track_ids=["1"]).downloaded[0]
    Path(path).unlink()
    reader.account = replace(IDENTITY, uid="456")
    source.resolved.clear()
    assert store.other_favorites_pending(reader.account.scope) == 1
    assert facade.resume() == []
    assert source.resolved == []
    reader.account = IDENTITY
    assert facade.resume()[-1].downloaded == [path]


def test_partial_download_resumes_same_path_after_restart(app, monkeypatch):
    facade, reader, _, store = app
    snapshot = refresh(facade)
    cancel = threading.Event()
    calls = []

    class StoppingFileSink(FileSink):
        def write(self, *args, **kwargs):
            self.cancel = args[3]
            return super().write(*args, **kwargs)

    sink = StoppingFileSink()

    class Response:
        def __init__(self, partial):
            self.partial = partial
            self.status_code = 206 if partial else 200
            self.headers = {"Content-Length": "4" if partial else "8", "ETag": '"same-media"'}
            if partial:
                self.headers["Content-Range"] = "bytes 4-7/8"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        def iter_content(self, **kwargs):
            if not self.partial:
                yield b"abcd"
                cancel.set()
                sink.cancel.set()
            yield b"efgh"

    def get(url, headers, **kwargs):
        calls.append(headers)
        return Response(bool(headers.get("Range")))

    monkeypatch.setattr("xdl.adapters.sink_file.requests.get", get)
    facade._sink = sink
    stopped = facade.download_favorites(snapshot, track_ids=["1"], cancel=cancel)
    assert stopped.stopped
    task = store.favorites_tasks(IDENTITY.scope)[0]
    assert Path(task.target_path + ".part").read_bytes() == b"abcd"
    reader.tracks[0] = replace(reader.tracks[0], title="已改名")
    refresh(facade)
    store.close()
    facade._store = SqliteTaskStore(store._path)
    finished = facade.resume_favorites()
    assert finished.downloaded == [task.target_path]
    assert Path(task.target_path).read_bytes() == b"abcdefgh"
    assert calls[-1]["Range"] == "bytes=4-"
    assert calls[-1]["If-Range"] == '"same-media"'


def test_login_expiry_stops_remaining_tracks(app):
    facade, _, source, store = app
    snapshot = refresh(facade)
    source.error = LoginRequiredError("登录失效")
    with pytest.raises(LoginRequiredError):
        facade.download_favorites(snapshot, all_tracks=True)
    assert source.resolved == ["1"]
    assert len(store.favorites_tasks(IDENTITY.scope, resumable=True)) == 2


def test_resume_all_includes_only_current_favorite_account(app):
    facade, _, source, store = app
    snapshot = refresh(facade)
    facade.prepare_favorites(snapshot, track_ids=["1"])
    store.upsert_pending([DownloadTask("999", "", "其他账号", "high", 1,
                                     scope="favorites:456:http")])
    results = facade.resume()
    assert len(results[-1].downloaded) == 1
    assert source.resolved == ["1"]
    assert store.favorites_tasks("favorites:456:http")[0].state is TaskState.PENDING


def test_track_permission_failure_continues_and_risk_stops_batch(app):
    facade, _, source, store = app
    snapshot = refresh(facade)
    source.error = AuthError("无权播放")
    result = facade.download_favorites(snapshot, all_tracks=True)
    assert len(result.failed) == 2
    source.resolved.clear()
    source.error = RiskControlError("平台风控")
    result = facade.download_favorites(snapshot, all_tracks=True)
    assert result.risk_control
    assert source.resolved == ["1"]
    assert len(store.favorites_tasks(IDENTITY.scope, resumable=True)) == 2


def test_persistence_failure_prevents_media_requests(app, monkeypatch):
    facade, _, source, store = app
    snapshot = refresh(facade)
    def fail(tasks):
        raise StorageError("不可写")
    monkeypatch.setattr(store, "upsert_pending", fail)
    with pytest.raises(StorageError):
        facade.download_favorites(snapshot, all_tracks=True)
    assert not source.resolved


def test_legacy_migration_preserves_ids_and_separates_scopes(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    _migrate_v1(conn)
    _migrate_v2(conn)
    _migrate_v3(conn)
    conn.execute("INSERT INTO meta VALUES ('schema_version','3')")
    conn.execute("""INSERT INTO download_task(id,track_id,title,quality,created_at,updated_at)
                    VALUES (42,'1','旧任务','high','before','before')""")
    conn.execute("UPDATE sqlite_sequence SET seq=100 WHERE name='download_task'")
    conn.commit()
    conn.close()
    store = SqliteTaskStore(str(path))
    try:
        assert store.all_tasks()[0].id == 42
        scoped = store.upsert_pending([DownloadTask("1", "", "新任务", "high", 0,
                                                   scope=IDENTITY.scope)])[0]
        assert scoped.id > 100
        assert len(store.all_tasks()) == 2
    finally:
        store.close()


def test_failed_migration_rolls_back_table_rebuild():
    conn = sqlite3.connect(":memory:")
    _migrate_v1(conn)
    _migrate_v2(conn)
    _migrate_v3(conn)
    conn.commit()
    conn.set_authorizer(lambda action, name, *_: sqlite3.SQLITE_DENY
                        if action == sqlite3.SQLITE_CREATE_TABLE and name == "favorites_snapshot"
                        else sqlite3.SQLITE_OK)
    with pytest.raises(sqlite3.DatabaseError):
        with conn:
            _migrate_v4(conn)
    conn.set_authorizer(None)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(download_task)")}
    assert "scope" not in columns
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='download_task_v3'").fetchone() is None
    conn.close()


@pytest.mark.parametrize("title", ["CON", "AUX.mp3", "LPT1", "尾部. ", "x" * 400, "😀" * 200, "a\x00b"])
def test_favorite_filename_windows_safe(title):
    name = NamingPolicy.favorite_filename(title, "123", ".m4a")
    assert name.endswith(" [123].m4a")
    assert len(name.encode("utf-16-le")) // 2 <= 180
    assert "\x00" not in name
    assert name.split(".")[0].upper() not in {"CON", "AUX", "LPT1"}


def test_web_routes_validate_and_use_existing_operation_slot(app):
    facade, _, _, _ = app
    runtime = WebRuntime(facade._settings, facade=facade, persist_settings=False)
    with TestClient(create_app(runtime)) as client:
        response = client.post("/api/operations/favorites-refresh")
        assert response.status_code == 202
        assert runtime.wait(5)["status"] == "succeeded"
        payload = client.get("/api/favorites?limit=1&offset=1").json()
        assert payload["tracks"][0]["track_id"] == "2"
        snapshot = payload["snapshot"]["id"]
        assert client.post("/api/operations/favorites-download", json={
            "snapshot_id": snapshot, "track_ids": ["999"],
        }).status_code == 400
        assert client.post("/api/operations/favorites-download", json={
            "snapshot_id": snapshot, "track_ids": ["1"],
        }).status_code == 202
        assert runtime.wait(5)["status"] == "succeeded"
        assert client.get("/api/favorites?limit=0").status_code == 422


def test_web_operation_slot_and_stop_during_refresh(app):
    facade, reader, _, _ = app
    entered = threading.Event()
    release = threading.Event()
    def page(number):
        entered.set()
        assert release.wait(5)
        return FavoritesPage(reader.tracks, 2)
    reader.page = page
    runtime = WebRuntime(facade._settings, facade=facade, persist_settings=False)
    with TestClient(create_app(runtime)) as client:
        assert client.post("/api/operations/favorites-refresh").status_code == 202
        assert entered.wait(2)
        assert client.post("/api/operations/favorites-refresh").status_code == 409
        assert client.post("/api/operations/stop").status_code == 200
        release.set()
        assert runtime.wait(5)["status"] == "stopped"
        assert not client.get("/api/favorites").json()["snapshot"]["complete"]


@pytest.mark.parametrize("status,ret,error", [(401, 401, LoginRequiredError),
                                              (429, 0, RiskControlError),
                                              (200, 1001, RiskControlError)])
def test_adapter_classifies_auth_and_risk(monkeypatch, status, ret, error):
    reader = BrowserFavorites(Settings())
    class Response:
        status_code = status
        url = "https://www.ximalaya.com/revision/my/getLikeTracks"
        def json(self):
            return {"ret": ret, "msg": "测试", "data": {}}
    monkeypatch.setattr("curl_cffi.requests.get", lambda *args, **kwargs: Response())
    with pytest.raises(error):
        reader.page(1)


def test_apk_favorites_shows_browser_account_requirement():
    with pytest.raises(ConfigError, match="浏览器账号"):
        BrowserFavorites(Settings(source_backend="apk")).identity()


def test_expired_session_clears_cached_identity(monkeypatch):
    reader = BrowserFavorites(Settings())
    reader._identity = IDENTITY
    cookies = [{"name": "1&_token", "value": "synthetic-token", "domain": ".ximalaya.com"}]
    monkeypatch.setattr("xdl.adapters.favorites.load_cached_cookies", lambda *args, **kwargs: cookies)
    def expired(*args):
        raise LoginRequiredError("登录已失效")
    monkeypatch.setattr(reader, "_get", expired)
    with pytest.raises(LoginRequiredError):
        reader.identity(refresh=True)
    assert reader._identity is None
