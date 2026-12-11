# -*- coding: utf-8 -*-
"""主播批次下载单测：ID/页面解析、清单校验、汇总与逐专辑调度（全替身，零联网）。"""
import asyncio
import threading
import time

import pytest

from xdl.adapters.anchor_albums import HttpAnchorAlbumsReader, parse_anchor_page
from xdl.application import Facade
from xdl.application.anchor import (AnchorResult, AnchorService,
                                    DownloadAnchorUseCase)
from xdl.application.usecases import (AlbumResult, AlbumTrack,
                                      DownloadAlbumUseCase, ResolveThrottle)
from xdl.domain import (Anchor, AnchorAlbum, Quality, parse_anchor_id)
from xdl.errors import ApiError, CancelledByUser, ConfigError, XdlError
from xdl.ports import AnchorAlbumsPage
from xdl.settings import Settings


# ---- parse_anchor_id ----

@pytest.mark.parametrize("raw,expected", [
    ("https://www.ximalaya.com/zhubo/47841410", "47841410"),
    ("47841410", "47841410"),
    ("  https://www.ximalaya.com/zhubo/47841410?from=web  ", "47841410"),
])
def test_parse_anchor_id(raw, expected):
    assert parse_anchor_id(raw) == expected


@pytest.mark.parametrize("raw", [
    "https://www.ximalaya.com/album/47841410",
    "https://www.ximalaya.com/sound/12345",
    "no-digits-here",
])
def test_parse_anchor_id_rejects_non_anchor_input(raw):
    # 专辑/声音链接里也有数字，绝不能当成 uid 兜底。
    with pytest.raises(ValueError):
        parse_anchor_id(raw)


# ---- parse_anchor_page ----

def _page_payload(rows, total):
    return {"pubPageInfo": {"totalCount": total, "pubInfoList": rows}}


def test_parse_anchor_page_reads_all_13_albums():
    rows = [{"id": 1000 + i, "title": f"专辑{i}", "trackCount": i + 1,
             "isPaid": i % 2 == 0} for i in range(13)]
    page = parse_anchor_page(_page_payload(rows, 13))
    assert page.total == 13
    assert len(page.albums) == 13
    first = page.albums[0]
    assert (first.album_id, first.title, first.track_count, first.is_paid) == (
        "1000", "专辑0", 1, True)
    assert page.albums[1].is_paid is False
    assert page.albums[-1].album_id == "1012"


def test_parse_anchor_page_rejects_short_list():
    rows = [{"id": 1, "title": "a", "trackCount": 1},
            {"id": 2, "title": "b", "trackCount": 1}]
    with pytest.raises(ApiError):
        parse_anchor_page(_page_payload(rows, 3))


def test_parse_anchor_page_rejects_non_numeric_album_id():
    with pytest.raises(ApiError):
        parse_anchor_page(_page_payload([{"id": "abc", "title": "异常"}], 1))


@pytest.mark.parametrize("payload", [
    {"pubPageInfo": {"totalCount": -1, "pubInfoList": []}},
    {"pubPageInfo": {"totalCount": 1, "pubInfoList": "not-a-list"}},
    {"unexpected": {}},
])
def test_parse_anchor_page_rejects_broken_structure(payload):
    with pytest.raises(ApiError):
        parse_anchor_page(payload)


def test_parse_anchor_page_allows_zero_total():
    page = parse_anchor_page(_page_payload([], 0))
    assert page.total == 0
    assert page.albums == []


def test_parse_anchor_page_missing_is_paid_defaults_false():
    rows = [{"id": 1, "title": "a", "trackCount": 1}]  # 无 isPaid 字段
    page = parse_anchor_page(_page_payload(rows, 1))
    assert page.albums[0].is_paid is False


def test_parse_anchor_page_rejects_non_numeric_track_count():
    rows = [{"id": 1, "title": "a", "trackCount": "abc"}]
    with pytest.raises(ApiError):
        parse_anchor_page(_page_payload(rows, 1))


def test_http_anchor_reader_rejects_non_dict_body(monkeypatch):
    """顶层响应不是 dict 时应抛 ApiError，而不是 AttributeError 逃逸。"""
    import requests

    class _Resp:
        status_code = 200

        def json(self):
            return ["not", "a", "dict"]

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp())
    reader = HttpAnchorAlbumsReader(Settings(source_impersonate=""))
    with pytest.raises(ApiError):
        reader.albums("47841410")


# ---- AnchorService.refresh ----

class FakeAnchorReader:
    def __init__(self, page, title="读首诗再睡觉"):
        self.page = page
        self.title = title
        self.calls = []

    def albums(self, uid):
        self.calls.append(("albums", uid))
        return self.page

    def identity(self, uid):
        self.calls.append(("identity", uid))
        return self.title


def test_anchor_service_refresh_returns_complete_anchor():
    albums = [AnchorAlbum("1001", "专辑一", 12), AnchorAlbum("1002", "专辑二", 3)]
    reader = FakeAnchorReader(AnchorAlbumsPage(albums, total=2))
    anchor = AnchorService(reader).refresh("https://www.ximalaya.com/zhubo/47841410")
    assert (anchor.uid, anchor.title, anchor.total) == ("47841410", "读首诗再睡觉", 2)
    assert anchor.is_complete
    assert [a.album_id for a in anchor.albums] == ["1001", "1002"]
    assert reader.calls == [("albums", "47841410"), ("identity", "47841410")]


def test_anchor_service_refresh_rejects_incomplete_page():
    page = AnchorAlbumsPage([AnchorAlbum("1001", "专辑一", 1)], total=3)
    with pytest.raises(XdlError):
        AnchorService(FakeAnchorReader(page)).refresh("47841410")


# ---- AnchorResult 汇总 ----

def test_anchor_result_aggregates_counts_and_lists_failed_albums():
    result = AnchorResult("主播甲", albums=[
        AlbumResult("专辑一", downloaded=["1.mp3", "2.mp3"], skipped=["3.mp3"],
                    failed=[(AlbumTrack("4", "第4集", 4), "无权访问")]),
        AlbumResult("专辑二", downloaded=["5.mp3"], skipped=["6.mp3", "7.mp3"]),
    ], failed_albums=[("专辑三", "接口异常")])

    assert (result.downloaded, result.skipped, result.failed_tracks) == (3, 3, 1)
    head, details = result.summary()
    assert "完成 2 张专辑" in head
    assert "下载 3" in head and "跳过 3" in head and "失败 2" in head
    assert any("专辑三" in line and "接口异常" in line for line in details)
    text = result.summary_text()
    assert "专辑三" in text and "接口异常" in text


def test_anchor_result_summary_text_without_details_is_single_line():
    result = AnchorResult("主播乙", albums=[AlbumResult("专辑一", downloaded=["1.mp3"])])
    assert result.summary_text() == result.summary()[0]


# ---- DownloadAnchorUseCase.execute ----

class FakeSource:
    def __init__(self):
        self.opened = 0
        self.closed = 0

    async def open(self):
        self.opened += 1

    async def close(self):
        self.closed += 1


class FakeSink:
    pass


class FakeStore:
    pass


class FakeAnchorService:
    def __init__(self, anchor):
        self.anchor = anchor
        self.refreshed = []

    def refresh(self, target, reporter=None, cancel=None):
        self.refreshed.append(target)
        return self.anchor


def _anchor():
    return Anchor(uid="47841410", title="读首诗再睡觉", albums=[
        AnchorAlbum("1001", "专辑一", 2),
        AnchorAlbum("1002", "坏专辑", 1),
        AnchorAlbum("1003", "专辑三", 1),
    ], total=3)


def test_execute_visits_every_album_and_survives_one_failure(tmp_path, monkeypatch):
    anchor = _anchor()
    calls = []

    async def fake_execute(self, album_id, quality, reporter=None):
        calls.append((album_id, quality))
        if album_id == "1002":
            raise ApiError("模拟单张失败")
        return AlbumResult(f"专辑{album_id}", downloaded=[f"{album_id}.mp3"])

    monkeypatch.setattr(DownloadAlbumUseCase, "execute", fake_execute)
    source = FakeSource()
    service = FakeAnchorService(anchor)
    uc = DownloadAnchorUseCase(source, FakeSink(), str(tmp_path), service,
                               store=FakeStore())

    result = asyncio.run(uc.execute("ignored", Quality.HIGH, anchor=anchor))

    assert calls == [("1001", Quality.HIGH), ("1002", Quality.HIGH),
                     ("1003", Quality.HIGH)]
    assert result.failed_albums == [("坏专辑", "模拟单张失败")]
    assert [r.album_title for r in result.albums] == ["专辑1001", "专辑1003"]
    assert result.downloaded == 2
    assert result.skipped == 0 and result.failed_tracks == 0
    assert service.refreshed == []          # 显式传入 anchor 时不再抓取清单
    assert (source.opened, source.closed) == (1, 1)


def test_execute_refreshes_anchor_when_not_provided(tmp_path, monkeypatch):
    anchor = _anchor()

    async def fake_execute(self, album_id, quality, reporter=None):
        return AlbumResult(f"专辑{album_id}")

    monkeypatch.setattr(DownloadAlbumUseCase, "execute", fake_execute)
    service = FakeAnchorService(anchor)
    uc = DownloadAnchorUseCase(FakeSource(), FakeSink(), str(tmp_path), service,
                               store=FakeStore())

    result = asyncio.run(uc.execute("https://www.ximalaya.com/zhubo/47841410"))

    assert service.refreshed == ["https://www.ximalaya.com/zhubo/47841410"]
    assert len(result.albums) == 3
    assert not result.failed_albums


# ---- 节流与冷却（速率限制，见 Settings.resolve_rate_limit） ----

def test_resolve_throttle_spaces_requests():
    """4 QPS + 零抖动：3 次 acquire 应至少间隔 2/4 = 0.5 秒。"""
    async def scenario():
        throttle = ResolveThrottle(rate=4.0, jitter=0.0)
        start = time.monotonic()
        for _ in range(3):
            assert await throttle.acquire() is True
        return time.monotonic() - start

    elapsed = asyncio.run(scenario())
    assert elapsed >= 0.45, f"节流未生效，仅耗时 {elapsed:.2f}s"


def test_resolve_throttle_jitter_counts_toward_interval():
    """抖动计入时隙：rate=2/jitter=0.3 时相邻 acquire 仍至少间隔 0.5s。"""
    async def scenario():
        throttle = ResolveThrottle(rate=2.0, jitter=0.3)
        stamps = []
        for _ in range(3):
            await throttle.acquire()
            stamps.append(time.monotonic())
        return stamps

    stamps = asyncio.run(scenario())
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert all(gap >= 0.5 for gap in gaps), f"相邻间隔被抖动抵消：{gaps}"


def test_resolve_throttle_disabled_only_jitter():
    """rate=0 时不做速率限制（旧行为），立即返回。"""
    async def scenario():
        throttle = ResolveThrottle(rate=0.0, jitter=0.0)
        start = time.monotonic()
        for _ in range(5):
            await throttle.acquire()
        return time.monotonic() - start

    assert asyncio.run(scenario()) < 0.2


def test_resolve_throttle_zero_rate_still_applies_jitter(monkeypatch):
    """rate=0 但 jitter>0：仍逐次施加抖动（旧行为），无速率时隙。"""
    # 固定抖动，避免随机性；all 次 acquire 都应返回 True 且总耗时可控。
    monkeypatch.setattr("xdl.application.usecases.random.uniform",
                        lambda lo, hi: hi)
    async def scenario():
        throttle = ResolveThrottle(rate=0.0, jitter=0.01)
        start = time.monotonic()
        results = [await throttle.acquire() for _ in range(3)]
        return results, time.monotonic() - start

    results, elapsed = asyncio.run(scenario())
    assert results == [True, True, True]
    assert elapsed < 0.2


def test_resolve_throttle_respects_cancel():
    async def scenario():
        throttle = ResolveThrottle(rate=1.0, jitter=0.0)
        await throttle.acquire()          # 占用当前时隙
        cancel = threading.Event()
        asyncio.get_running_loop().call_later(0.02, cancel.set)
        return await throttle.acquire(cancel_event=cancel)

    assert asyncio.run(scenario()) is False


def test_settings_reject_negative_rate_and_bad_cooldown():
    with pytest.raises(ConfigError):
        Settings(resolve_rate_limit=-1)
    with pytest.raises(ConfigError):
        Settings(anchor_album_cooldown_min=15, anchor_album_cooldown_max=5)


@pytest.mark.parametrize("field", [
    "resolve_rate_limit", "resolve_jitter",
    "anchor_album_cooldown_min", "anchor_album_cooldown_max",
])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_settings_rejects_non_finite_values(field, value):
    with pytest.raises(ConfigError):
        Settings(**{field: value})


@pytest.mark.parametrize("kwargs", [
    {"resolve_rate_limit": 101},
    {"resolve_jitter": 61},
    {"anchor_album_cooldown_max": 3601},
])
def test_settings_rejects_out_of_range_values(kwargs):
    with pytest.raises(ConfigError):
        Settings(**kwargs)


def test_anchor_cooldown_between_albums(tmp_path, monkeypatch):
    """3 张专辑 → 2 次冷却，且发生在专辑之间。"""
    anchor = _anchor()
    pauses = []

    async def fake_sleep(seconds, stop_event, cancel_event):
        pauses.append(seconds)
        return True

    monkeypatch.setattr("xdl.application.anchor._sleep_with_stop", fake_sleep)
    monkeypatch.setattr("xdl.application.anchor.random.uniform",
                        lambda lo, hi: (lo + hi) / 2)

    async def fake_execute(self, album_id, quality, reporter=None):
        return AlbumResult(f"专辑{album_id}")

    monkeypatch.setattr(DownloadAlbumUseCase, "execute", fake_execute)
    uc = DownloadAnchorUseCase(FakeSource(), FakeSink(), str(tmp_path),
                               FakeAnchorService(anchor), store=FakeStore(),
                               cooldown_min=5.0, cooldown_max=15.0)
    result = asyncio.run(uc.execute("x", Quality.HIGH, anchor=anchor))

    assert pauses == [10.0, 10.0]
    assert len(result.albums) == 3


def test_anchor_cooldown_cancel_stops_batch(tmp_path, monkeypatch):
    """冷却期间被停止 → 返回部分结果（stopped），不再继续后续专辑。"""
    anchor = _anchor()
    calls = []

    async def fake_sleep(seconds, stop_event, cancel_event):
        return False                      # 模拟停止

    monkeypatch.setattr("xdl.application.anchor._sleep_with_stop", fake_sleep)
    monkeypatch.setattr("xdl.application.anchor.random.uniform", lambda lo, hi: 5.0)

    async def fake_execute(self, album_id, quality, reporter=None):
        calls.append(album_id)
        return AlbumResult(f"专辑{album_id}")

    monkeypatch.setattr(DownloadAlbumUseCase, "execute", fake_execute)
    uc = DownloadAnchorUseCase(FakeSource(), FakeSink(), str(tmp_path),
                               FakeAnchorService(anchor), store=FakeStore(),
                               cooldown_min=5.0, cooldown_max=15.0)
    result = asyncio.run(uc.execute("x", Quality.HIGH, anchor=anchor))

    assert calls == ["1001"]              # 第一张下载后，第二张前冷却被停
    assert result.stopped is True         # 停止通过 result 回报，不再抛异常
    assert [r.album_title for r in result.albums] == ["专辑1001"]


def test_anchor_mid_download_cancel_stops_batch(tmp_path, monkeypatch):
    """下载途中专辑 execute 抛 CancelledByUser → break 后返回部分结果。"""
    anchor = _anchor()
    calls = []

    async def fake_execute(self, album_id, quality, reporter=None):
        calls.append(album_id)
        if album_id == "1002":
            raise CancelledByUser("用户已停止")
        return AlbumResult(f"专辑{album_id}")

    monkeypatch.setattr(DownloadAlbumUseCase, "execute", fake_execute)
    uc = DownloadAnchorUseCase(FakeSource(), FakeSink(), str(tmp_path),
                               FakeAnchorService(anchor), store=FakeStore())

    result = asyncio.run(uc.execute("x", Quality.HIGH, anchor=anchor))

    assert calls == ["1001", "1002"]      # 第二张取消后不再访问第三张
    assert result.stopped is True
    assert [r.album_title for r in result.albums] == ["专辑1001"]
    assert result.failed_albums == []     # 取消不算失败


def test_anchor_without_service_config_raises_when_anchor_missing(tmp_path):
    """未装配 reader 且未传 anchor → ConfigError（不再是 AttributeError）。"""
    uc = DownloadAnchorUseCase(FakeSource(), FakeSink(), str(tmp_path), None,
                               store=FakeStore())
    with pytest.raises(ConfigError):
        asyncio.run(uc.execute("47841410"))


def test_anchor_shares_one_throttle_across_albums(tmp_path, monkeypatch):
    """每张专辑共用一个 throttle 实例，保证全局解析节奏。"""
    anchor = _anchor()
    shared = ResolveThrottle(rate=2.0, jitter=0.1)
    seen = []

    async def fake_execute(self, album_id, quality, reporter=None):
        seen.append(self._throttle)
        return AlbumResult(f"专辑{album_id}")

    monkeypatch.setattr(DownloadAlbumUseCase, "execute", fake_execute)
    uc = DownloadAnchorUseCase(FakeSource(), FakeSink(), str(tmp_path),
                               FakeAnchorService(anchor), store=FakeStore(),
                               throttle=shared)
    asyncio.run(uc.execute("x", Quality.HIGH, anchor=anchor))

    assert len(seen) == 3 and all(t is shared for t in seen)


# ---- Facade 装配（主播批次） ----

def test_facade_anchor_albums_returns_anchor():
    albums = [AnchorAlbum("1001", "专辑一", 2)]
    reader = FakeAnchorReader(AnchorAlbumsPage(albums, total=1))
    app = Facade(FakeSource(), FakeSink(), Settings(), anchor_reader=reader)

    anchor = app.anchor_albums("https://www.ximalaya.com/zhubo/47841410")

    assert isinstance(anchor, Anchor)
    assert (anchor.uid, anchor.title, anchor.total) == ("47841410", "读首诗再睡觉", 1)
    assert [a.album_id for a in anchor.albums] == ["1001"]
    assert reader.calls == [("albums", "47841410"), ("identity", "47841410")]


def test_facade_anchor_albums_without_reader_raises_config_error():
    app = Facade(FakeSource(), FakeSink(), Settings())
    with pytest.raises(ConfigError):
        app.anchor_albums("47841410")


def test_facade_download_anchor_wires_quality_throttle_and_cooldown(
        tmp_path, monkeypatch):
    """Facade 无 quality 时用 HIGH，并把 settings 的节流/冷却传给批次用例。"""
    anchor = _anchor()
    captured = {}
    sentinel = object()  # 区分「未传 anchor」与显式传入的 anchor

    async def fake_anchor_execute(self, target, quality, reporter=None,
                                  anchor=sentinel):
        captured["cooldown"] = (self._cooldown_min, self._cooldown_max)
        captured["throttle"] = self._throttle
        captured["quality"] = quality
        captured["anchor_is_same"] = anchor is anchor_obj
        captured["albums"] = [a.album_id for a in anchor.albums]
        return AnchorResult(anchor.title)

    monkeypatch.setattr(DownloadAnchorUseCase, "execute", fake_anchor_execute)

    settings = Settings(
        download_dir=str(tmp_path), resolve_rate_limit=3.0,
        resolve_jitter=0.1, anchor_album_cooldown_min=5.0,
        anchor_album_cooldown_max=15.0,
    )
    reader = FakeAnchorReader(AnchorAlbumsPage([], total=0))
    app = Facade(FakeSource(), FakeSink(), settings, store=FakeStore(),
                 anchor_reader=reader)

    anchor_obj = anchor
    result = app.download_anchor("47841410", anchor=anchor)

    assert captured["quality"] == Quality.HIGH      # 无 quality → 默认 high
    assert captured["anchor_is_same"] is True        # 显式 anchor 原样透传
    assert captured["cooldown"] == (5.0, 15.0)
    assert captured["throttle"] is not None
    assert captured["throttle"]._interval == pytest.approx(1 / 3)
    assert captured["throttle"]._jitter == pytest.approx(0.1)
    assert captured["albums"] == ["1001", "1002", "1003"]
    assert reader.calls == []                        # 显式 anchor → 不再读清单
    assert result.anchor_title == anchor.title


def test_facade_download_anchor_uses_reader_when_anchor_missing(
        tmp_path, monkeypatch):
    """未显式传 anchor 时 Facade 应读一次清单并透传给批次用例。"""
    anchor = _anchor()
    captured = {}

    async def fake_anchor_execute(self, target, quality, reporter=None,
                                  anchor=None):
        captured["anchor"] = anchor
        return AnchorResult(anchor.title)

    monkeypatch.setattr(DownloadAnchorUseCase, "execute", fake_anchor_execute)

    reader = FakeAnchorReader(AnchorAlbumsPage(anchor.albums, total=anchor.total))
    app = Facade(FakeSource(), FakeSink(), Settings(download_dir=str(tmp_path)),
                 store=FakeStore(), anchor_reader=reader)

    app.download_anchor("47841410")

    assert captured["anchor"] is not None
    assert captured["anchor"].uid == "47841410"
    assert reader.calls == [("albums", "47841410"), ("identity", "47841410")]
