# -*- coding: utf-8 -*-
"""主播发布专辑列表（`/revision/user` 公开接口）。

这个接口免签名、可匿名访问，且一次返回主播「发布」的全部专辑（含权威总数
``data.pubPageInfo.totalCount``），不受主页 SPA 里混入的推荐位干扰。
2026-12-11 实测：uid=47841410（读首诗再睡觉）返回 totalCount=13。
"""
from __future__ import annotations

from ..config import platform
from ..domain import AnchorAlbum
from ..errors import ApiError, NetworkError, RiskControlError
from ..ports import AnchorAlbumsPage


def parse_anchor_page(data: dict) -> AnchorAlbumsPage:
    """严格解析 pubPageInfo，字段异常时抛 ApiError（不静默取空）。"""
    try:
        info = data["pubPageInfo"]
        total = int(info["totalCount"])
        rows = info["pubInfoList"]
        if total < 0 or not isinstance(rows, list):
            raise ValueError
        albums: list[AnchorAlbum] = []
        for row in rows:
            album_id = str(row["id"])
            if not album_id.isdecimal():
                raise ValueError
            albums.append(AnchorAlbum(
                album_id=album_id,
                title=str(row.get("title") or album_id),
                track_count=int(row.get("trackCount") or 0),
                is_paid=bool(row.get("isPaid")),
            ))
        if total and len(albums) < total:
            # 接口没分页参数，取不全说明结构变了或被截断，不能当作「全部」。
            raise ValueError
        return AnchorAlbumsPage(albums=albums, total=total or len(albums))
    except (KeyError, TypeError, ValueError) as exc:
        raise ApiError("主播专辑列表结构异常或未取全，请稍后重试。") from exc


class HttpAnchorAlbumsReader:
    """通过公开 HTTP 接口读取主播专辑，无需浏览器登录态。"""

    def __init__(self, settings):
        self.settings = settings

    def identity(self, uid: str) -> str:
        """返回主播昵称；失败不影响下载，仅用于目录命名，故吞掉异常回退 uid。"""
        try:
            data = self._get(platform.ANCHOR_USER_BASIC_URL, {"uid": uid})
            return str(data.get("nickName") or uid)
        except Exception:
            return uid

    def albums(self, uid: str) -> AnchorAlbumsPage:
        data = self._get(platform.ANCHOR_USER_URL, {"uid": uid})
        if data.get("uid") is not None and str(data["uid"]) != str(uid):
            raise ApiError("主播信息返回不一致，请检查链接后重试。")
        page = parse_anchor_page(data)
        if not page.albums:
            raise ApiError("该主播没有发布任何专辑。")
        return page

    def _get(self, url: str, params: dict) -> dict:
        headers = {
            "User-Agent": platform.UA,
            "Referer": platform.ANCHOR_USER_URL + "?uid=" + str(params.get("uid", "")),
            "Accept": "application/json, text/plain, */*",
        }
        timeout = getattr(self.settings, "resolve_timeout", 30)
        # 代理间歇性 502 时重试（curl_cffi 在代理下成功率低，统一用 requests）。
        import requests as req
        resp = None
        last_exc = None
        for attempt in range(5):
            try:
                resp = req.get(url, params=params, headers=headers,
                               timeout=timeout)
                if resp.status_code == 200:
                    break
            except Exception as exc:
                last_exc = exc
            if attempt < 4:
                import time
                time.sleep(min(0.5 * (attempt + 1), 3.0))
        if resp is None or resp.status_code != 200:
            # 网络异常可能带 URL/头，避免泄漏到错误信息里。
            raise NetworkError("读取主播专辑列表失败，请检查网络后重试。") from last_exc
        if resp.status_code == 429:
            raise RiskControlError("主播专辑接口触发频率限制，请稍后重试。")
        if resp.status_code != 200:
            raise NetworkError(f"主播专辑接口返回 HTTP {resp.status_code}。")
        try:
            body = resp.json()
            ret = body.get("ret")
            message = str(body.get("msg") or "")
        except (TypeError, ValueError, AttributeError) as exc:
            raise ApiError("主播专辑接口响应无法解析。") from exc
        if ret == 1001 or (ret == 3005 and "系统繁忙" in message):
            raise RiskControlError("主播专辑接口触发风控，请稍后重试。", ret=ret)
        if ret != 200 or not isinstance(body.get("data"), dict):
            raise ApiError(f"主播专辑接口返回异常（ret={ret}）。", ret=ret)
        return body["data"]
