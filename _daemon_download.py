#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""代理轮换 + 断点续传守护：并發1逐张下载，失败换代理重跑直到全部完成。"""
import glob
import json
import os
import subprocess
import sys
import time

PROXIES = [
    "http://111.192.27.120:8888", "http://123.121.134.74:8888",
    "http://123.121.140.180:8888", "http://101.251.204.174:8080",
    "http://114.249.220.123:8888", "http://114.249.221.91:8888",
    "http://114.246.198.102:8888", "http://114.246.201.73:8888",
]
ALBUMS = ["4197660", "4653996", "4654174", "4654328", "120894151",
          "113111963", "20320237", "22660502", "12370064", "56002950",
          "45276524", "32498348", "6531343"]
EXTS = (".m4a", ".mp3", ".flac", ".wav", ".aac", ".opus")
PY = sys.executable
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".xdl", "album-cache")

def album_status(album_id):
    cache = os.path.join(CACHE_DIR, album_id + ".json")
    if not os.path.isfile(cache):
        return 0, 0
    try:
        data = json.load(open(cache, encoding="utf-8"))
    except Exception:
        return 0, 0
    total = data["total"]
    title = data["title"]
    # 专辑下载目录是 downloads/<净化后专辑名>/
    dirs = glob.glob(os.path.join("downloads", "*"))
    album_dir = next((d for d in dirs if os.path.isdir(d) and
                      os.path.basename(d) in title), None)
    if not album_dir:
        return 0, total
    done = sum(1 for f in os.listdir(album_dir)
               if os.path.splitext(f)[1].lower() in EXTS)
    return done, total

def proxy_ok(proxy):
    import requests
    try:
        return requests.get("https://www.ximalaya.com/revision/time",
                            proxies={"http": proxy, "https": proxy}, timeout=20).status_code == 200
    except Exception:
        return False

def find_working_proxy(start_idx):
    """并发检查代理池，返回第一个可用的代理（避免逐个等待）。"""
    import concurrent.futures
    checked = [(p, (start_idx + i) % len(PROXIES)) for i, p in enumerate(PROXIES)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        futs = {ex.submit(proxy_ok, p): (p, i) for p, i in checked}
        results = []
        for fut in concurrent.futures.as_completed(futs):
            p, i = futs[fut]
            try:
                if fut.result():
                    results.append((i, p))
            except Exception:
                pass
    if results:
        results.sort()
        return results[0][1], results[0][0]
    return None, start_idx

def refresh_proxies():
    """免费代理失效快，定期从多个公开源补充新代理。"""
    import requests
    sources = [
        ("https://api.proxyscrape.com/v4/free-proxy-list/get"
         "?request=display_proxies&country=CN&proxy_format=protocolipport&format=text", "text"),
        ("http://pubproxy.com/api/proxy?country=CN&format=json&limit=20&https=true", "json2"),
        ("https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/all/data.json", "jsongeo"),
    ]
    fresh = []
    for src, kind in sources:
        try:
            r = requests.get(src, timeout=12)
            if kind == "text":
                fresh += [x.strip() for x in r.text.split()
                          if x.strip().startswith("http://")]
            elif kind == "json2":
                for x in r.json().get("data", []):
                    fresh.append("http://" + x["ipPort"])
            elif kind == "jsongeo":
                for x in r.json():
                    if x.get("geolocation", {}).get("country") == "CN":
                        fresh.append(x.get("proxy", ""))
        except Exception as e:
            print(f"[代理源失败] {kind}: {type(e).__name__}", flush=True)
    fresh = list(dict.fromkeys(fresh))
    new = [p for p in fresh if p.startswith("http")]
    if new:
        # 保留全部新代理 + 旧池中仍在新列表里的（去重），上限 40
        merged = list(dict.fromkeys(new + [p for p in PROXIES if p in new]))
        PROXIES[:] = merged[:40]
        print(f"[代理池刷新] 新增 {len(new)} 个，池内 {len(PROXIES)} 个", flush=True)
    else:
        print(f"[代理池刷新] 无新代理（源返回 {len(fresh)} 个）", flush=True)

def main():
    idx = 0
    stall = 0
    last_total = -1
    round_no = 0
    while True:
        round_no += 1
        if round_no % 3 == 1:
            refresh_proxies()
        stats = {aid: album_status(aid) for aid in ALBUMS}
        total_done = sum(d for d, _ in stats.values())
        total_exp = sum(t for _, t in stats.values())
        print(f"[进度] {total_done}/{total_exp} 集 | " +
              " ".join(f"{a}:{d}/{t}" for a, (d, t) in stats.items() if t and d < t)[:200],
              flush=True)
        if total_exp > 0 and total_done >= total_exp:
            print("=== 全部 13 张专辑下载完成 ===", flush=True)
            break
        if total_done == last_total:
            stall += 1
        else:
            stall = 0
            last_total = total_done
        # 找清单已缓存且未完成的第一张专辑
        target = next((aid for aid in ALBUMS if stats[aid][1] and stats[aid][0] < stats[aid][1]), None)
        if not target:
            print("等待清单预热缓存...", flush=True)
            time.sleep(30)
            continue
        # 并发检查代理池（避免逐个等待）
        proxy, idx = find_working_proxy(idx)
        if not proxy:
            print("无可用代理，60s 重试", flush=True)
            time.sleep(60)
            continue
        env = dict(os.environ, HTTPS_PROXY=proxy, HTTP_PROXY=proxy,
                   XDL_PROXY_POOL=",".join(PROXIES),
                   XDL_SIGN_CACHE_TTL="25")  # sign 实测 ~30s 有效，缓存 25s 加速批量
        cmd = [PY, "-u", "-m", "xdl", "--download-dir", "downloads",
               "--concurrency", "1", "album", target, "--quality", "high"]
        print(f"[下载] 专辑 {target} 代理 {proxy} (当前 {stats[target][0]}/{stats[target][1]})", flush=True)
        try:
            subprocess.run(cmd, env=env, timeout=900)
        except subprocess.TimeoutExpired:
            print("[timeout]", flush=True)
        time.sleep(2)

if __name__ == "__main__":
    main()
