"""Selectable VIP quality requests across the public download entry points."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from xdl.adapters._quality import (discover_highest_level, highest_available_level,
                                   playback_quality_url, response_highest_level)
from xdl.adapters.source_http import HttpSource
from xdl.adapters.source_pc import PcHttpSource
from xdl.adapters.source_chrome import ChromeSource
from xdl.adapters.store_sqlite import SqliteTaskStore
from xdl.application.facade import Facade
from xdl.domain import Album, AlbumTrack, DownloadTask, PlayUrl, Quality, Track
from xdl.domain.favorites import FavoriteTrack, FavoritesIdentity, FavoritesPage
from xdl.errors import LoginRequiredError, NetworkError, RiskControlError
from xdl.settings import Settings


VIP = json.loads((Path(__file__).parent / "fixtures/vip_track_qualities.json").read_text(encoding="utf-8"))
COOKIES = [{"name": "1&_token", "value": "synthetic-token", "domain": ".ximalaya.com", "path": "/"}]


class Response:
    status_code = 200
    def __init__(self, body):
        self.body = body
    def json(self):
        return self.body


class Sign:
    def open(self):
        pass
    def close(self):
        pass
    def sign(self):
        return "synthetic-sign"


class Decoder:
    def decode(self, value):
        return value


def playback(level):
    return {"ret": 0, "trackInfo": {
        "title": "VIP sample", "isPaid": True, "isAuthorized": True,
        "playUrlList": [{"type": "M4A_128" if level == "2" else "M4A_64",
                         "url": "https://example.invalid/sample.m4a", "qualityLevel": int(level)}],
    }}


def test_uses_verified_vip_option_and_honors_can_choose():
    assert highest_available_level(VIP) == 2
    body = json.loads(json.dumps(VIP))
    body["data"]["trackQualities"][0]["canChoose"] = False
    assert highest_available_level(body) == 1
    body["data"]["trackQualities"].insert(0, {"qualityLevel": 99, "canChoose": False})
    assert highest_available_level(body) == 1


def test_platform_quality_level_precedes_nominal_format_bitrate():
    track = Track("1", "sample", [
        PlayUrl("MP3_320", "lower.mp3", quality_level=1),
        PlayUrl("M4A_128", "higher.m4a", quality_level=2),
        PlayUrl("FLAC", "best.flac", quality_level=3),
    ])
    assert track.select(Quality.HIGH).type == "FLAC"
    assert track.select(Quality.HIGH).ext == ".flac"
    assert track.select(Quality.STANDARD).type == "M4A_128"
    assert track.select(Quality.LOW).type == "MP3_320"


def test_partial_quality_metadata_retains_legacy_ordering():
    track = Track("1", "sample", [
        PlayUrl("MP3_320", "best.mp3"),
        PlayUrl("M4A_128", "other.m4a", quality_level=2),
    ])
    assert track.select(Quality.HIGH).type == "MP3_320"


@pytest.mark.parametrize("body", [None, [], {}, {"ret": 0}, {"ret": 0, "data": {}},
                                  {"ret": 0, "data": {"trackQualities": [None, {"canChoose": True, "qualityLevel": "invalid"}]}}])
def test_missing_or_malformed_metadata_retains_default(body):
    assert highest_available_level(body) == 1


@pytest.mark.parametrize("ret,error", [(1001, RiskControlError), (401, LoginRequiredError)])
def test_metadata_risk_and_auth_are_propagated(ret, error):
    with pytest.raises(error):
        highest_available_level({"ret": ret})


def test_metadata_transport_failure_is_retryable():
    def unavailable(*args):
        raise requests.Timeout("synthetic timeout")
    with pytest.raises(NetworkError) as caught:
        discover_highest_level(unavailable, "1", {})
    assert caught.value.retryable


@pytest.mark.parametrize("status,error", [(408, NetworkError), (500, NetworkError),
                                         (503, NetworkError), (429, RiskControlError),
                                         (401, LoginRequiredError), (403, LoginRequiredError)])
def test_metadata_http_errors_are_propagated(status, error):
    with pytest.raises(error):
        response_highest_level(SimpleNamespace(status_code=status))


def test_metadata_invalid_json_is_retryable():
    class InvalidResponse:
        status_code = 200
        def json(self):
            raise ValueError("synthetic invalid JSON")
    with pytest.raises(NetworkError):
        response_highest_level(InvalidResponse())


def test_unsupported_metadata_endpoint_retains_default():
    assert response_highest_level(SimpleNamespace(status_code=404)) == 1


@pytest.mark.parametrize("quality,expected_level,metadata_requests", [
    (Quality.HIGH, "2", 1), (Quality.STANDARD, "1", 0), (Quality.LOW, "1", 0),
])
def test_http_source_requests_selected_level(quality, expected_level, metadata_requests):
    source = HttpSource(Decoder(), Sign(), impersonate="")
    source.use_browser_cookies(COOKIES)
    calls = []
    def get(url, params, headers):
        calls.append((url, params))
        if "/track/quality/" in url:
            assert "Cookie" in headers
            return Response(VIP)
        assert params["trackQualityLevel"] == expected_level
        return Response(playback(expected_level))
    source._http_get = get
    async def run():
        await source.open()
        try:
            return await source.get_track_for_quality("123", quality)
        finally:
            await source.close()
    track = asyncio.run(run())
    assert track.select(quality).type == ("M4A_128" if quality is Quality.HIGH else "M4A_64")
    assert sum("/track/quality/" in url for url, _ in calls) == metadata_requests


def test_http_metadata_risk_prevents_signed_playback_request():
    source = HttpSource(Decoder(), Sign(), impersonate="")
    source.use_browser_cookies(COOKIES)
    calls = []
    def get(url, params, headers):
        calls.append(url)
        return Response({"ret": 1001})
    source._http_get = get
    with pytest.raises(RiskControlError):
        asyncio.run(source.get_track_for_quality("123", Quality.HIGH))
    assert len(calls) == 1 and "/track/quality/" in calls[0]


def test_pc_uses_vip_level_even_when_old_debug_paths_are_missing():
    source = PcHttpSource(impersonate="", sign_provider=Sign(), win_decoder=Decoder())
    source._cookie_header = "synthetic"
    source._authenticated = True
    calls = []
    def get(url, params, headers):
        calls.append((url, params))
        if "play/v1/audio" in url:
            return Response({"ret": 200, "data": {"canPlay": True}})
        if "/track/quality/" in url:
            return Response(VIP)
        return Response(playback(params["trackQualityLevel"]))
    source._http_get = get
    track = asyncio.run(source.get_track_for_quality("123", Quality.HIGH))
    assert track.select(Quality.HIGH).type == "M4A_128"
    assert calls[-1][1]["trackQualityLevel"] == "2"


def test_browser_highest_level_is_forwarded_to_normal_capture():
    source = ChromeSource(Decoder(), chrome_path="", profile_dir="")
    calls = []
    class Request:
        async def get(self, url, **kwargs):
            class Result:
                status = 200
                async def json(self):
                    return VIP
            return Result()
    source._ctx = SimpleNamespace(request=Request())
    async def capture(track_id, **kwargs):
        calls.append(kwargs["quality_level"])
        return Track(track_id, "sample")
    source.get_track = capture
    asyncio.run(source.get_track_for_quality("123", Quality.HIGH))
    assert calls == [2]


@pytest.mark.parametrize("failure", ["timeout", "server", "json"])
def test_browser_metadata_failure_prevents_lower_quality_capture(failure):
    from playwright.async_api import Error as PlaywrightError
    source = ChromeSource(Decoder(), chrome_path="", profile_dir="")
    calls = []
    class Request:
        async def get(self, url, **kwargs):
            if failure == "timeout":
                raise PlaywrightError("synthetic timeout")
            class Result:
                status = 503 if failure == "server" else 200
                async def json(self):
                    raise ValueError("synthetic invalid JSON")
            return Result()
    source._ctx = SimpleNamespace(request=Request())
    async def capture(track_id, **kwargs):
        calls.append(kwargs["quality_level"])
        return Track(track_id, "sample")
    source.get_track = capture
    with pytest.raises(NetworkError):
        asyncio.run(source.get_track_for_quality("123", Quality.HIGH))
    assert calls == []


@pytest.mark.parametrize("entry", ["track", "album", "favorites"])
@pytest.mark.parametrize("recovers", [True, False])
def test_metadata_failure_retries_before_downloading(tmp_path, entry, recovers):
    source = HttpSource(Decoder(), Sign(), impersonate="")
    source.use_browser_cookies(COOKIES)
    metadata_requests = []
    playback_levels = []
    writes = []
    def get(url, params, headers):
        if "/track/quality/" in url:
            metadata_requests.append(url)
            if len(metadata_requests) == 1 or not recovers:
                raise requests.Timeout("synthetic timeout")
            return Response(VIP)
        playback_levels.append(params["trackQualityLevel"])
        return Response(playback(params["trackQualityLevel"]))
    source._http_get = get
    async def get_album(album_id):
        return Album(album_id, "album", 1, [AlbumTrack("123", "sample", 1)])
    source.get_album = get_album
    class Sink:
        def write(self, url, path, *args, **kwargs):
            writes.append(path)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(b"sample")
    class Reader:
        def identity(self, **kwargs):
            return FavoritesIdentity("1", "sample", "chrome", "http")
        def session_cookies(self):
            return COOKIES
        def page(self, page):
            return FavoritesPage([FavoriteTrack("123", "sample")], 1)
    store = SqliteTaskStore(str(tmp_path / "tasks.db"))
    settings = Settings(download_dir=str(tmp_path), max_attempts=2,
                        retry_backoff_base=0, global_retry_rounds=0)
    facade = Facade(source, Sink(), settings, store=store, favorites_reader=Reader())
    try:
        if entry == "track":
            if recovers:
                facade.download_track("123", quality="high")
            else:
                with pytest.raises(NetworkError):
                    facade.download_track("123", quality="high")
        elif entry == "album":
            facade.download_album("456", quality="high")
        else:
            snapshot = facade.refresh_favorites()["snapshot_id"]
            facade.download_favorites(snapshot, all_tracks=True)
        assert len(metadata_requests) == 2
        if recovers:
            task = store.all_tasks()[0]
            assert playback_levels == ["2"]
            assert len(writes) == 1
            assert task.state.value == "done"
            assert task.actual_format == "M4A_128"
        else:
            assert playback_levels == []
            assert writes == []
            if entry == "track":
                assert store.all_tasks() == []
            else:
                task = store.all_tasks()[0]
                assert task.state.value == "failed"
                assert task.last_error_code == "network"
                if entry == "favorites":
                    assert store.favorites_tasks("favorites:1:http", resumable=True) == [task]
                else:
                    assert store.requeue_retryable_failed() == 1
    finally:
        facade.close()


def test_browser_rewrites_only_the_selected_tracks_quality():
    original = "https://www.ximalaya.com/mobile-playpage/track/v3/baseInfo/123?device=www2&trackId=42&trackQualityLevel=1"
    assert "trackQualityLevel=2" in playback_quality_url(original, "42", 2)
    assert playback_quality_url(original, "99", 2) == original


@pytest.mark.parametrize("entry", ["track", "album", "resume", "favorites", "formats"])
def test_all_frontends_use_the_shared_quality_aware_source(tmp_path, entry):
    class Source:
        def __init__(self):
            self.calls = []
        async def open(self):
            pass
        async def close(self):
            pass
        async def get_track(self, track_id):
            raise AssertionError("Highest-quality entry point must pass its requested quality")
        async def get_track_for_quality(self, track_id, quality):
            self.calls.append(quality)
            return Track(track_id, "sample", [PlayUrl("M4A_128", "https://example.invalid/high.m4a")])
        async def get_album(self, album_id):
            return Album(album_id, "album", 1, [AlbumTrack("123", "sample", 1)])
    class Sink:
        def write(self, url, path, *args, **kwargs):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(b"sample")
    class Reader:
        def identity(self, **kwargs):
            return FavoritesIdentity("1", "sample", "chrome", "http")
        def page(self, page):
            return FavoritesPage([FavoriteTrack("123", "sample")], 1)
    source = Source()
    store = SqliteTaskStore(str(tmp_path / "tasks.db"))
    facade = Facade(source, Sink(), Settings(download_dir=str(tmp_path), default_quality="high"),
                    store=store, favorites_reader=Reader())
    try:
        if entry == "track":
            facade.download_track("123", quality="high")
        elif entry == "album":
            facade.download_album("456", quality="high")
        elif entry == "resume":
            store.save_album_meta("456", "album", 1)
            store.upsert_pending([DownloadTask("123", "456", "sample", "high", 1)])
            facade.resume()
        elif entry == "favorites":
            snapshot = facade.refresh_favorites()["snapshot_id"]
            facade.download_favorites(snapshot, all_tracks=True)
        else:
            assert facade.list_formats("123")["formats"][0]["type"] == "M4A_128"
        assert source.calls == [Quality.HIGH]
        if entry != "formats":
            assert store.all_tasks()[0].actual_format == "M4A_128"
    finally:
        facade.close()
