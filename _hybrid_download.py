#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""混合下载：仅 baseInfo 走大陆代理（并发多代理提高命中），CDN 直连下载。

关键发现：
- 927 地域封锁只在 baseInfo 接口
- CDN (a.xmcdn.com) 可从香港直连下载（快 10 倍）
- 代理只需存活一次 ~3s 请求，大幅降低对免费代理稳定性的依赖
"""
import concurrent.futures
import json
import os
import sys
import time

import requests

from xdl.adapters.decoder import Www2Decoder
from xdl.adapters.sign.py_sign import PySignProvider
from xdl.config import platform
from xdl.settings import Settings

CACHE_DIR = os.path.join(os.path.expanduser("~"), ".xdl", "album-cache")
PROXY_SOURCES = [
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/all/data.json",
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&country=CN&proxy_format=protocolipport&format=text",
]
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}


def get_proxies():
    ps = []
    try:
        d = requests.get(PROXY_SOURCES[0], timeout=20).json()
        ps += [x["proxy"] for x in d
               if x.get("geolocation", {}).get("country") == "CN"
               and x.get("proxy", "").startswith("http")]
    except Exception:
        pass
    try:
        t = requests.get(PROXY_SOURCES[1], timeout=15).text
        ps += [x.strip() for x in t.split() if x.strip().startswith("http://")]
    except Exception:
        pass
    ps = list(dict.fromkeys(ps))
    # 关键：并发快速验证，只保留当前可用代理。
    # 未筛选时 125 个候选多数失效，fetch_baseinfo 命中率极低。
    def check(p):
        try:
            r = requests.get("https://www.ximalaya.com/revision/time",
                             proxies={"http": p, "https": p}, timeout=12)
            return p if r.status_code == 200 else None
        except Exception:
            return None
    with concurrent.futures.ThreadPoolExecutor(max_workers=30) as ex:
        good = [p for p in ex.map(check, ps[:140]) if p]
    return good


def fetch_baseinfo(sig, tid, proxies, quality_level=1):
    """并发用多个代理请求 baseInfo，返回第一个成功的 playUrlList。"""
    ts = int(time.time() * 1000)
    url = f"https://mobile.ximalaya.com/mobile-playpage/track/v3/baseInfo/{ts}"
    params = {"device": "www2", "trackId": tid, "trackQualityLevel": quality_level}
    headers = {**UA, "xm-sign": sig}

    def attempt(px):
        try:
            r = requests.get(url, params=params, headers=headers,
                             proxies={"http": px, "https": px}, timeout=15)
            d = r.json()
            pl = (d.get("trackInfo") or {}).get("playUrlList") or []
            if d.get("ret") == 0 and pl:
                return pl
        except Exception:
            pass
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(proxies), 25)) as ex:
        for result in ex.map(attempt, proxies):
            if result:
                return result
    return None


def download_track(tid, sig, proxies, decoder, outdir, title=""):
    """下载单集：代理取地址 + CDN 直连下载。返回路径或 None。"""
    pl = fetch_baseinfo(sig, tid, proxies)
    if not pl:
        return None
    # 选最高音质：按 qualityLevel/type 排序（M4A_64 优先）
    best = sorted(pl, key=lambda p: (
        p.get("qualityLevel", 0),
        {"M4A": 2, "AAC": 2, "MP3": 1}.get((p.get("type") or "").split("_")[0].upper(), 0),
        int((p.get("type") or "0").split("_")[-1]) if (p.get("type") or "").split("_")[-1].isdigit() else 0,
    ), reverse=True)[0]
    enc = best.get("url") or ""
    if not enc:
        return None
    real_url = decoder.decode(enc)
    ext = ".m4a" if "m4a" in (best.get("type") or "").lower() or ".m4a" in real_url else ".mp3"
    safe = "".join(c if c not in '\\/:*?"<>|' else "_" for c in (title or tid))
    path = os.path.join(outdir, f"{tid} {safe}{ext}")
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        return path
    # CDN 直连（不走代理）
    no_proxy_env = {k: v for k, v in os.environ.items()
                    if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    import subprocess
    env = dict(no_proxy_env)
    # 用 requests 在当前进程直连下载
    saved_proxy = {k: os.environ.pop(k, None) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")}
    try:
        r = requests.get(real_url, headers={**UA, "Referer": "https://www.ximalaya.com/"},
                         stream=True, timeout=60)
        r.raise_for_status()
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(65536):
                if chunk:
                    f.write(chunk)
        os.replace(tmp, path)
        return path
    except Exception:
        return None
    finally:
        for k, v in saved_proxy.items():
            if v is not None:
                os.environ[k] = v


def main():
    # 参数：专辑ID（可选），默认全部
    args = sys.argv[1:]
    albums = args if args else [
        "4197660", "4653996", "4654174", "4654328", "120894151",
        "113111963", "20320237", "22660502", "12370064", "56002950",
        "45276524", "32498348", "6531343",
    ]
    s = Settings()
    signer = PySignProvider(device_info_path=s.device_info_path)
    signer.open()
    decoder = Www2Decoder()
    proxies = get_proxies()
    print(f"[启动] 代理 {len(proxies)} 个，专辑 {len(albums)} 张", flush=True)
    if not proxies:
        print("无代理，退出", flush=True)
        return
    last_refresh = time.monotonic()
    while True:
        total_done = total = 0
        # 重新计算进度
        all_done = True
        for aid in albums:
            cache = os.path.join(CACHE_DIR, aid + ".json")
            if not os.path.isfile(cache):
                continue
            data = json.load(open(cache, encoding="utf-8"))
            title = data["title"]
            safe_title = "".join(c if c not in '\\/:*?"<>|' else "_" for c in title)
            outdir = os.path.join("downloads", safe_title)
            os.makedirs(outdir, exist_ok=True)
            existing = sum(1 for f in os.listdir(outdir)
                           if os.path.splitext(f)[1].lower() in (".m4a", ".mp3"))
            total += data["total"]
            total_done += existing
            if existing < data["total"]:
                all_done = False
        print(f"[进度] {total_done}/{total} 集", flush=True)
        if all_done and total > 0:
            print("=== 全部下载完成 ===", flush=True)
            break
        # 刷新代理
        if time.monotonic() - last_refresh > 300:
            fresh = get_proxies()
            if fresh:
                proxies = list(dict.fromkeys(fresh + proxies))[:40]
            last_refresh = time.monotonic()
        # 收集所有未完成集，随机取一个（避免失败时死磕同一集）
        pending = []
        for aid in albums:
            cache = os.path.join(CACHE_DIR, aid + ".json")
            if not os.path.isfile(cache):
                continue
            data = json.load(open(cache, encoding="utf-8"))
            title = data["title"]
            safe_title = "".join(c if c not in '\\/:*?"<>|' else "_" for c in title)
            outdir = os.path.join("downloads", safe_title)
            os.makedirs(outdir, exist_ok=True)
            existing_stems = {os.path.splitext(f)[0].split(" ", 1)[0]
                              for f in os.listdir(outdir)
                              if os.path.splitext(f)[1].lower() in (".m4a", ".mp3")}
            for row in data["tracks"]:
                if row["track_id"] not in existing_stems:
                    pending.append((aid, row["track_id"], row["title"], outdir))
        if not pending:
            continue
        import random
        aid, tid, title, outdir = random.choice(pending)
        sig = signer.sign()  # 直连，缓存复用
        print(f"[下载] {aid} {tid} {title[:30]} (待下载 {len(pending)})", flush=True)
        path = download_track(tid, sig, proxies, decoder, outdir, title)
        if path:
            print(f"  ✓ {os.path.getsize(path)} bytes", flush=True)
        else:
            print("  ✗ 失败，换代理与下一集", flush=True)
            proxies = get_proxies() or proxies
            time.sleep(1)


if __name__ == "__main__":
    main()
