# -*- coding: utf-8 -*-
"""主播批次下载：遍历主播发布的全部专辑，逐张复用既有专辑下载引擎。"""
from __future__ import annotations

import asyncio
import os
import random
import threading
from dataclasses import dataclass, field

from ..domain import Anchor, NamingPolicy, Quality
from ..errors import CancelledByUser, ConfigError, XdlError
from ..ports import AnchorAlbumsReader
from .usecases import (AlbumResult, DownloadAlbumUseCase, RetryPolicy,
                       RiskRecoveryPolicy, ResolveThrottle, _note,
                       _sleep_with_stop)


@dataclass
class AnchorResult:
    """一个主播的批次下载汇总。"""
    anchor_title: str
    albums: list[AlbumResult] = field(default_factory=list)
    failed_albums: list[tuple[str, str]] = field(default_factory=list)
    stopped: bool = False

    @property
    def downloaded(self) -> int:
        return sum(len(a.downloaded) for a in self.albums)

    @property
    def skipped(self) -> int:
        return sum(len(a.skipped) for a in self.albums)

    @property
    def failed_tracks(self) -> int:
        return sum(len(a.failed) for a in self.albums)

    def summary(self) -> tuple[str, list[str]]:
        total_failed = self.failed_tracks + len(self.failed_albums)
        lines = [f"主播《{self.anchor_title}》：完成 {len(self.albums)} 张专辑，"
                 f"下载 {self.downloaded}，跳过 {self.skipped}，失败 {total_failed}。"]
        for album, msg in self.failed_albums:
            lines.append(f"  ✗ 专辑《{album}》：{msg}")
        if self.stopped:
            lines.append("  （用户已停止，未完成的专辑可用 xdl resume 续传）")
        return lines[0], lines[1:]

    def summary_text(self) -> str:
        head, details = self.summary()
        if not details:
            return head
        return head + "\n" + "\n".join(details)


class AnchorService:
    """抓取主播专辑清单（与下载解耦，便于 --list 单独核对）。"""

    def __init__(self, reader: AnchorAlbumsReader):
        self.reader = reader

    @staticmethod
    def _raise_if_cancelled(cancel) -> None:
        if cancel is not None and cancel.is_set():
            raise CancelledByUser("用户请求停止读取主播专辑。")

    def refresh(self, target: str, reporter=None, cancel=None) -> Anchor:
        from ..domain import parse_anchor_id
        self._raise_if_cancelled(cancel)
        uid = parse_anchor_id(target)
        page = self.reader.albums(uid)
        self._raise_if_cancelled(cancel)
        title = self.reader.identity(uid)
        self._raise_if_cancelled(cancel)
        anchor = Anchor(uid=uid, title=title,
                        albums=page.albums, total=page.total)
        if not anchor.is_complete:
            raise XdlError("主播专辑列表未取全，请稍后重试。")
        _note(reporter, f"主播《{title}》共 {anchor.total} 张专辑。")
        return anchor


class DownloadAnchorUseCase:
    """逐张专辑复用 `DownloadAlbumUseCase`，全程共用一个 source 会话与任务库。

    单张专辑失败不中断其余专辑：失败收进 `failed_albums`，最后统一回报。
    """

    def __init__(self, source, sink, download_dir: str,
                 service: AnchorService | None = None,
                 *, store, concurrency: int = 1,
                 retry: RetryPolicy | None = None,
                 cancel_event: threading.Event | None = None,
                 risk_recovery: RiskRecoveryPolicy | None = None,
                 throttle: ResolveThrottle | None = None,
                 stop_event: asyncio.Event | None = None,
                 cooldown_min: float = 0.0, cooldown_max: float = 0.0):
        self._source = source
        self._sink = sink
        self._download_dir = download_dir
        self._service = service
        self._store = store
        self._concurrency = concurrency
        self._retry = retry or RetryPolicy()
        self._cancel_event = cancel_event
        self._risk_recovery = risk_recovery or RiskRecoveryPolicy()
        self._throttle = throttle
        self._stop_event = stop_event
        self._cooldown_min = cooldown_min
        self._cooldown_max = cooldown_max

    async def execute(self, target: str, quality: Quality = Quality.HIGH,
                      reporter=None, anchor: Anchor | None = None) -> AnchorResult:
        if anchor is None:
            if self._service is None:
                raise ConfigError("当前装配未提供主播专辑读取能力。")
            anchor = await asyncio.to_thread(self._service.refresh, target)
        result = AnchorResult(anchor.title)
        root = os.path.join(self._download_dir, NamingPolicy.sanitize(anchor.title))
        if reporter:
            reporter.start(anchor.title, len(anchor.albums))
        _note(reporter, f"主播《{anchor.title}》共 {len(anchor.albums)} 张专辑，开始下载。")

        await self._source.open()
        try:
            for index, album in enumerate(anchor.albums, 1):
                # 专辑切换处冷却：模拟真人浏览节奏，给平台计数窗口回落的机会。
                # 第一张不等；仅在两张之间插入，且可被 Ctrl-C / WebUI 停止打断。
                if index > 1 and self._cooldown_max > 0:
                    pause = random.uniform(self._cooldown_min, self._cooldown_max)
                    _note(reporter, f"  ⏸ 专辑间冷却 {pause:.1f}s 后继续…")
                    if not await _sleep_with_stop(
                            pause, self._stop_event, self._cancel_event):
                        result.stopped = True
                        break
                if self._cancel_event is not None and self._cancel_event.is_set():
                    result.stopped = True
                    break
                label = f"[{index}/{len(anchor.albums)}] {album.title}（{album.track_count} 集）"
                _note(reporter, f"开始：{label}")
                try:
                    usecase = DownloadAlbumUseCase(
                        self._source, self._sink, root,
                        concurrency=self._concurrency,
                        retry=self._retry,
                        store=self._store,
                        cancel_event=self._cancel_event,
                        risk_recovery=self._risk_recovery,
                        throttle=self._throttle,
                        stop_event=self._stop_event,
                    )
                    album_result = await usecase.execute(album.album_id, quality)
                except CancelledByUser:
                    result.stopped = True
                    break
                except XdlError as exc:
                    _note(reporter, f"失败：{label}（{exc}）")
                    result.failed_albums.append((album.title, str(exc)))
                except Exception as exc:
                    _note(reporter, f"失败：{label}（{exc}）")
                    result.failed_albums.append((album.title, str(exc)))
                else:
                    result.albums.append(album_result)
                    _note(reporter, f"完成：{label} — {album_result.summary()}")
                if reporter:
                    reporter.update(index, len(anchor.albums))
        finally:
            await self._source.close()

        _note(reporter, result.summary_text())
        return result
