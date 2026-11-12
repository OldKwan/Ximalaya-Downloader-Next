"""Discover account-selectable quality levels from the official playback metadata."""
from __future__ import annotations

import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from ..config import platform
from ..errors import LoginRequiredError, NetworkError, RiskControlError

try:
    from curl_cffi.requests.exceptions import RequestException as CurlRequestError
except ImportError:  # pragma: no cover
    CurlRequestError = requests.RequestException


def quality_url(track_id: str) -> str:
    return platform.TRACK_QUALITY_URL.format(track_id=track_id, ts=int(time.time() * 1000))


def highest_available_level(body: dict, default: int = 1) -> int:
    """Use only explicitly selectable levels; missing metadata retains the old level."""
    if not isinstance(body, dict):
        return default
    ret = body.get("ret")
    message = str(body.get("msg") or "")
    if ret == 1001 or (ret == 3005 and "系统繁忙" in message):
        raise RiskControlError("音质查询触发风控，已停止继续请求。", ret=ret)
    if ret in {401, 403, 301, 302} or "登录" in message:
        raise LoginRequiredError("音质查询登录已失效，请重新登录。")
    if ret not in {0, 200}:
        return default
    data = body.get("data")
    options = data.get("trackQualities") if isinstance(data, dict) else None
    if not isinstance(options, list):
        return default
    levels = []
    for option in options:
        if not isinstance(option, dict) or option.get("canChoose") is not True:
            continue
        level = option.get("qualityLevel")
        if isinstance(level, int) and not isinstance(level, bool) and level >= 0:
            levels.append(level)
    return max(levels) if levels else default


def response_highest_level(response) -> int:
    status = getattr(response, "status_code", 200)
    if not quality_response_ok(status):
        return 1
    try:
        body = response.json()
    except (ValueError, TypeError) as exc:
        raise NetworkError("音质查询响应解析失败，请稍后重试。") from exc
    return highest_available_level(body)


def quality_response_ok(status: int) -> bool:
    if status == 429:
        raise RiskControlError("音质查询受到频率限制，请稍后重试。")
    if status in {401, 403}:
        raise LoginRequiredError("音质查询登录已失效，请重新登录。")
    if status == 408 or status >= 500:
        raise NetworkError(f"音质查询暂时失败（HTTP {status}），请稍后重试。")
    return status == 200


def discover_highest_level(get, track_id: str, headers: dict) -> int:
    try:
        response = get(quality_url(track_id), {}, headers)
    except (requests.RequestException, CurlRequestError) as exc:
        raise NetworkError(f"音质查询请求失败，请稍后重试。{exc}") from exc
    return response_highest_level(response)


def playback_quality_url(url: str, track_id: str, level: int) -> str:
    """Change the selected level on this track's normal browser playback request."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if query.get("trackId") != str(track_id):
        return url
    query["trackQualityLevel"] = str(level)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
