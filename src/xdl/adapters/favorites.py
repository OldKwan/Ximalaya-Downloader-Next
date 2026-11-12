"""The web client's /revision/my/getLikeTracks protocol."""
from __future__ import annotations

import hashlib
import threading

import requests

from ..domain.favorites import FavoriteTrack, FavoritesIdentity, FavoritesPage
from ..errors import ApiError, ConfigError, LoginRequiredError, NetworkError, RiskControlError
from .sign.cookies import (build_cookie_header, extract_cookies_from_profile,
                           filter_cookies_for_domain, is_login_cookie,
                           load_cached_cookies, save_cookies)

BASE = "https://www.ximalaya.com"
PAGE_SIZE = 30


def parse_favorites_page(data: dict, page: int) -> FavoritesPage:
    """Fields verified against the web client's response on 2026-11-12."""
    try:
        rows = data["tracksList"]
        total = int(data["totalCount"])
        actual_page = int(data["pageNum"])
        more = data["hasMore"]
        if (not isinstance(rows, list) or total < 0 or actual_page != page
                or not isinstance(more, bool)):
            raise ValueError
        tracks = []
        for row in rows:
            track_id = str(row["trackId"])
            if not track_id.isdecimal():
                raise ValueError
            tracks.append(FavoriteTrack(
                track_id, str(row.get("trackTitle") or track_id),
                str(row.get("albumId") or ""), str(row.get("albumName") or ""),
            ))
        return FavoritesPage(tracks, total, actual_page, more)
    except (KeyError, TypeError, ValueError) as exc:
        raise ApiError("收藏列表结构或分页异常，请重新读取收藏。") from exc


class BrowserFavorites:
    def __init__(self, settings):
        self.settings = settings
        self._identity = None
        self._fingerprint = None
        self._cookies = []
        self._lock = threading.RLock()

    def identity(self, *, refresh: bool = False) -> FavoritesIdentity:
        with self._lock:
            s = self.settings
            if s.source_backend not in {"http", "pc", "chrome"}:
                raise ConfigError("我的喜欢支持 HTTP、PC、Chrome 后端，请切换后使用浏览器账号登录。")
            cookies = load_cached_cookies(s.cookies_cache_path, max_age_seconds=float("inf"))
            if refresh and not is_login_cookie(cookies or []):
                cookies = extract_cookies_from_profile(
                    s.chrome_profile_dir, s.chrome_path, s.chrome_headless,
                    browser=s.resolved_browser,
                )
                if is_login_cookie(cookies):
                    save_cookies(cookies, s.cookies_cache_path)
            if not is_login_cookie(cookies or []):
                self._identity = None
                raise LoginRequiredError("请先使用当前浏览器登录喜马拉雅，再读取我的喜欢。")
            cookies = filter_cookies_for_domain(cookies, BASE)
            fingerprint = hashlib.sha256(build_cookie_header(cookies).encode()).hexdigest()
            self._cookies = cookies
            if refresh or self._identity is None or fingerprint != self._fingerprint:
                try:
                    data = self._get("/revision/main/getCurrentUser", {})
                except LoginRequiredError:
                    self._identity = None
                    self._fingerprint = None
                    raise
                uid = str(data.get("uid") or "")
                if not uid.isdecimal() or int(uid) <= 0:
                    self._identity = None
                    raise LoginRequiredError("浏览器登录已失效，请重新登录后读取收藏。")
                self._identity = FavoritesIdentity(
                    uid, str(data.get("nickname") or uid),
                    s.resolved_browser, s.source_backend,
                )
                self._fingerprint = fingerprint
            return self._identity

    def page(self, page: int) -> FavoritesPage:
        with self._lock:
            return parse_favorites_page(self._get(
                "/revision/my/getLikeTracks", {"pageNum": page, "pageSize": PAGE_SIZE},
            ), page)

    def session_cookies(self) -> list[dict]:
        with self._lock:
            return [dict(cookie) for cookie in self._cookies]

    def _get(self, path: str, params: dict) -> dict:
        headers = {"Cookie": build_cookie_header(self._cookies),
                   "Referer": BASE + "/my/like", "Origin": BASE}
        try:
            if self.settings.source_impersonate:
                from curl_cffi import requests as client
                response = client.get(
                    BASE + path, params=params, headers=headers,
                    impersonate=self.settings.source_impersonate,
                    timeout=self.settings.resolve_timeout,
                )
            else:
                response = requests.get(BASE + path, params=params, headers=headers,
                                        timeout=self.settings.resolve_timeout)
        except Exception as exc:
            # Network exceptions may embed headers or URLs. Keep credentials out of errors.
            raise NetworkError("读取收藏接口失败，请检查网络后重试。") from exc
        if response.status_code in {401, 403} or "passport.ximalaya.com" in str(response.url):
            raise LoginRequiredError("浏览器登录已失效，请重新登录。")
        if response.status_code == 429:
            raise RiskControlError("收藏读取请求受到频率限制，请稍后重试。")
        if response.status_code != 200:
            raise NetworkError(f"收藏接口返回 HTTP {response.status_code}。")
        try:
            body = response.json()
            ret = body.get("ret")
            message = str(body.get("msg") or "")
        except (TypeError, ValueError, AttributeError) as exc:
            raise ApiError("收藏接口响应无法解析，请重新登录后重试。") from exc
        if ret in {401, 403, 301, 302} or "登录" in message:
            raise LoginRequiredError("浏览器登录已失效，请重新登录。")
        if ret == 1001 or (ret == 3005 and "系统繁忙" in message):
            raise RiskControlError("收藏接口触发风控，请稍后重试。", ret=ret)
        if ret != 200 or not isinstance(body.get("data"), dict):
            raise ApiError(f"收藏接口返回异常（ret={ret}）。", ret=ret)
        return body["data"]
