"""Favorite snapshots and account-scoped batches using the existing batch scheduler."""
from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import asdict

from ..domain import AlbumTrack, DownloadTask, NamingPolicy, Quality, TaskState
from ..errors import ApiError, AuthError, CancelledByUser, ConfigError, LoginRequiredError
from ..ports import FavoritesReader, TaskStore
from .usecases import (AlbumResult, DownloadAlbumUseCase, _AlbumWorkItem, _Resolved,
                       _get_track, _note, _sleep_with_stop)


class FavoritesResult(AlbumResult):
    def summary(self) -> str:
        return super().summary().replace("专辑《我的喜欢》", "我的喜欢", 1)


class FavoritesService:
    def __init__(self, reader: FavoritesReader, store: TaskStore):
        self.reader = reader
        self.store = store

    def identity(self, *, refresh=False):
        return self.reader.identity(refresh=refresh)

    def query(self, *, limit=100, offset=0):
        identity = self.identity()
        snapshot = self.store.favorites_snapshot(identity.scope, identity.browser)
        count = snapshot["count"] if snapshot else 0
        limit = max(1, min(200, limit))
        offset = max(0, offset)
        if count and offset >= count:
            offset = (count - 1) // limit * limit
        items = self.store.favorites_items(snapshot["id"], limit=limit, offset=offset) if snapshot else []
        for item in items:
            if item["state"] == "done" and not os.path.isfile(item["target_path"] or ""):
                item["state"] = "missing"
        return {"identity": asdict(identity), "snapshot": snapshot, "tracks": items,
                "page": {"offset": offset, "limit": limit, "total": count},
                "other_pending": self.store.other_favorites_pending(identity.scope)}

    async def refresh(self, reporter=None, cancel=None):
        identity = await asyncio.to_thread(self.identity, refresh=True)
        snapshot_id = uuid.uuid4().hex
        await asyncio.to_thread(self.store.create_favorites_snapshot, snapshot_id, identity)
        seen = set()
        total = None
        try:
            for number in range(1, 10001):
                if cancel is not None and cancel.is_set():
                    raise CancelledByUser("收藏读取已停止，清单未完成，请重新读取。")
                page = await asyncio.to_thread(self.reader.page, number)
                if cancel is not None and cancel.is_set():
                    raise CancelledByUser("收藏读取已停止，清单未完成，请重新读取。")
                if total is not None and total != page.total:
                    raise ApiError("读取期间收藏数量发生变化，请重新读取收藏。")
                total = page.total
                fresh = [track for track in page.tracks if track.track_id not in seen]
                # Dedupe within a page as well as between pages.
                unique = {track.track_id: track for track in fresh}
                fresh = list(unique.values())
                seen.update(unique)
                await asyncio.to_thread(self.store.append_favorites, snapshot_id, fresh, total)
                _note(reporter, f"已读取 {len(seen)}/{total} 条喜欢的音频。")
                if reporter:
                    reporter.update(len(seen), total)
                if not page.has_more:
                    if len(seen) != total:
                        raise ApiError(f"收藏清单未取全（{len(seen)}/{total}），请重新读取。")
                    current = await asyncio.to_thread(self.identity, refresh=True)
                    if current.scope != identity.scope or current.browser != identity.browser:
                        raise LoginRequiredError("读取期间账号发生变化，请重新读取收藏。")
                    if cancel is not None and cancel.is_set():
                        raise CancelledByUser("收藏读取已停止，清单未完成，请重新读取。")
                    await asyncio.to_thread(self.store.finish_favorites_snapshot, snapshot_id, True)
                    return {"snapshot_id": snapshot_id, "count": len(seen)}
                if not fresh or len(seen) >= total:
                    raise ApiError("收藏接口重复返回页面或分页数量异常，请重新读取。")
                if not await _sleep_with_stop(0.3, None, cancel):
                    raise CancelledByUser("收藏读取已停止，清单未完成，请重新读取。")
            raise ApiError("收藏分页超出支持范围，清单未完成。")
        except Exception as exc:
            await asyncio.to_thread(self.store.finish_favorites_snapshot,
                                    snapshot_id, False, str(exc))
            raise

    def prepare(self, snapshot_id, *, all_tracks=False, track_ids=None, exclude_track_ids=None):
        identity = self.identity(refresh=True)
        snapshot = self.store.favorites_snapshot(identity.scope, identity.browser, snapshot_id)
        if not snapshot or not snapshot["complete"]:
            raise ConfigError("收藏快照不完整或不属于当前账号与后端，请重新读取。")
        rows = self.store.favorites_items(snapshot_id)
        wanted = set(track_ids or [])
        excluded = set(exclude_track_ids or [])
        members = {row["track_id"] for row in rows}
        if all_tracks and wanted:
            raise ValueError("全部下载和指定曲目不能同时提交。")
        if excluded and (not all_tracks or not excluded <= members):
            raise ValueError("排除的曲目必须属于当前快照且仅用于全选下载。")
        if not all_tracks and (not wanted or not wanted <= members):
            raise ValueError("请选择当前收藏快照中的曲目。")
        if all_tracks:
            selected = [row for row in rows if row["track_id"] not in excluded]
        else:
            selected = [row for row in rows if row["track_id"] in wanted]
        if not selected:
            raise ValueError("请选择至少一条喜欢的音频。")
        tasks = [DownloadTask(
            track_id=row["track_id"], album_id=row["album_id"], title=row["title"],
            quality="high", album_index=index, scope=identity.scope,
        ) for index, row in enumerate(selected, 1)]
        return identity, self.store.upsert_pending(tasks)

    def prepare_resume(self):
        identity = self.identity(refresh=True)
        tasks = self.store.favorites_tasks(identity.scope, resumable=True)
        return identity, self.store.upsert_pending(tasks)


class DownloadFavoritesUseCase(DownloadAlbumUseCase):
    """Reuse the batch engine, specializing durable paths and strict persistence."""
    def __init__(self, *args, identity, reader, **kwargs):
        super().__init__(*args, **kwargs)
        self.identity = identity
        self.reader = reader

    async def execute_tasks(self, tasks, reporter=None):
        result = FavoritesResult("我的喜欢")
        work = []
        for index, task in enumerate(tasks, 1):
            if task.state is TaskState.DONE and os.path.isfile(task.target_path):
                result.skipped.append(task.target_path)
                continue
            work.append(_AlbumWorkItem(AlbumTrack(task.track_id, task.title, index), task))
        directory = os.path.abspath(os.path.join(
            self._download_dir, "我的喜欢", self.identity.uid, self.identity.backend,
        ))
        failures = await self._run_work_items(work, Quality.HIGH, directory, 0,
                                              len(tasks), reporter, result)
        self._apply_failures(result, failures)
        result.stopped = self._is_stopping()
        if reporter:
            reporter.update(len(result.downloaded) + len(result.skipped), len(tasks))
        _note(reporter, result.summary())
        return result

    async def _resolve_one(self, item, quality, album_dir, width):
        self._raise_if_stopping()
        try:
            track = await _get_track(self._source, item.track.track_id, Quality.HIGH)
        except AuthError:
            # Distinguish account expiry from one track's missing playback permission.
            current = await asyncio.to_thread(self.reader.identity, refresh=True)
            if current.uid != self.identity.uid:
                raise LoginRequiredError("账号发生变化，请切换回任务对应的账号后恢复。")
            raise
        self._raise_if_stopping()
        play = track.select(Quality.HIGH)
        if play is None or not play.url:
            if track.is_paid and not track.is_authorized:
                raise AuthError("当前账号无权播放该音频。")
            raise ApiError("该音频没有可用播放地址。")
        task = item.task
        path = task.target_path
        if not path:
            units = min(180, 240 - len(album_dir.encode("utf-16-le")) // 2 - 1)
            if units < 32:
                raise ConfigError("下载目录过长，请选择更短的下载目录。")
            path = os.path.join(album_dir, NamingPolicy.favorite_filename(
                task.title, task.track_id, play.ext, units,
            ))
        elif os.path.splitext(path)[1].lower() != play.ext:
            raise ApiError("可用格式已变化，为保留已有断点，请删除此任务后重新下载。")
        await asyncio.to_thread(self._store.save_resolution, task.id, path, play.type, play.file_size)
        task.target_path = path
        task.actual_format = play.type
        return _Resolved(item, play.url, Quality.HIGH, path)

    async def _store_call(self, reporter, fn, *args, default=None):
        return await asyncio.to_thread(fn, *args)
