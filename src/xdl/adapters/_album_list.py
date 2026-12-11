# -*- coding: utf-8 -*-
"""专辑曲目清单（免签公开接口）—— `ChromeSource` 与 `HttpSource` 共享的实现。

走「非 v1」getTracksList 接口：纯 HTTP、匿名可取、只回曲目元信息（id/标题/序号，
不含 playUrl），每页固定 30 条。详见 docs/architecture.md「HTTP 音源」的备注。
清单带本地磁盘缓存：曲目清单是静态元数据，抓全一次后复用，避免大批量下载时
反复翻页冲击公开接口（尤其在代理环境下）。
"""
from __future__ import annotations

import json
import os
import time

import requests

from ..config import platform
from ..config.paths import xdl_home
from ..domain import Album, AlbumTrack
from ..errors import NetworkError, ApiError

_MAX_PAGES = 2000
_LIST_TIMEOUT = 30
_LIST_ATTEMPTS = 8          # 代理/网络抖动时每页重试次数（配合代理轮换）


def _cache_path(album_id: str) -> str:
    directory = os.path.join(xdl_home(), "album-cache")
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, f"{album_id}.json")


def _load_cache(album_id: str) -> Album | None:
    """仅在缓存的曲目数达到平台声明总数时才视为完整，避免用半截清单下载。"""
    try:
        with open(_cache_path(album_id), encoding="utf-8") as f:
            data = json.load(f)
        tracks = [AlbumTrack(**row) for row in data["tracks"]]
        album = Album(album_id=data["album_id"], title=data["title"],
                      total=data["total"], tracks=tracks)
        return album if album.is_complete and tracks else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_cache(album: Album) -> None:
    """原子落盘，避免写到一半被中断产生坏缓存。"""
    path = _cache_path(album.album_id)
    tmp = path + ".tmp"
    data = {"album_id": album.album_id, "title": album.title, "total": album.total,
            "tracks": [{"track_id": t.track_id, "title": t.title,
                        "index": t.index, "is_paid": t.is_paid} for t in album.tracks]}
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def fetch_album(album_id: str) -> Album:
    """翻页抓取专辑曲目清单（每页带重试 + 本地缓存，应对代理间歇性故障）。"""
    cached = _load_cache(album_id)
    if cached is not None:
        return cached
    headers = {
        "User-Agent": platform.UA,
        "Referer": platform.ALBUM_URL.format(album_id=album_id),
    }
    tracks: list[AlbumTrack] = []
    title: str | None = None
    total = 0
    for page_num in range(1, _MAX_PAGES + 1):
        body = None
        last_error = None
        # 从环境变量轮换取代理：代理环境下单个代理可能在长翻页中失效，
        # 每次重试换一个出口（由调用方设置 XDL_PROXY_POOL，逗号分隔）。
        proxy_pool = [p.strip() for p in os.environ.get("XDL_PROXY_POOL", "").split(",") if p.strip()]
        for attempt in range(1, _LIST_ATTEMPTS + 1):
            proxies = None
            if proxy_pool:
                p = proxy_pool[(attempt - 1) % len(proxy_pool)]
                proxies = {"http": p, "https": p}
            try:
                resp = requests.get(
                    platform.TRACKS_LIST_URL,
                    params={"albumId": album_id, "pageNum": page_num, "sort": 0},
                    headers=headers, timeout=_LIST_TIMEOUT, proxies=proxies,
                )
                resp.raise_for_status()
                body = resp.json()
                break
            except (requests.RequestException, ValueError) as e:
                last_error = e
                if attempt < _LIST_ATTEMPTS:
                    time.sleep(min(0.3 * attempt, 1.5))
        if body is None:
            raise NetworkError(
                f"获取专辑曲目清单失败（第 {page_num} 页，重试 {_LIST_ATTEMPTS} 次）: "
                f"{last_error}") from last_error
        if body.get("ret") != 200 or not body.get("data"):
            raise ApiError(
                f"获取专辑曲目清单失败（ret={body.get('ret')} msg={body.get('msg')}）。",
                ret=body.get("ret"),
            )
        data = body["data"]
        total = int(data.get("trackTotalCount") or 0)
        batch = data.get("tracks") or []
        if not batch:
            break
        for t in batch:
            tracks.append(AlbumTrack(
                track_id=str(t.get("trackId")),
                title=t.get("title") or str(t.get("trackId")),
                index=int(t.get("index") or len(tracks) + 1),
                is_paid=bool(t.get("isPaid")),
            ))
            if title is None and t.get("albumTitle"):
                title = t["albumTitle"]
        if total and len(tracks) >= total:
            break
        time.sleep(0.3)
    if not tracks:
        raise ApiError("专辑无可下载曲目或不存在。")
    album = Album(album_id=album_id, title=title or album_id,
                  total=total or len(tracks), tracks=tracks)
    if album.is_complete:
        _save_cache(album)
    return album