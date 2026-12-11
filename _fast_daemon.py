#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""分段并行下载：把每张专辑切成小段，每段独立代理，失败段自动重试。

相比 _daemon_download.py 的改进：
- 不预先检测代理（检测与使用间代理已失效），直接轮换使用
- 每段 25 集，短批次降低单代理暴露时间
- 多段并行（不同代理），单段失败不影响其他段
- 已完成文件自动跳过，反复运行直到全部完成
"""
import concurrent.futures
import glob
import json
import os
import subprocess
import sys
import time

PY = sys.executable
CHUNK = 25
MAX_PARALLEL = 1   # 单进程避免任务库锁冲突；靠短分段+快速换代理提速
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".xdl", "album-cache")
ALBUMS = ["4197660", "4653996", "4654174", "4654328", "120894151",
          "113111963", "20320237", "22660502", "12370064", "56002950",
          "45276524", "32498348", "6531343"]
EXTS = (".m4a", ".mp3", ".flac", ".wav", ".aac", ".opus")

SOURCES = [
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/all/data.json",
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&country=CN&proxy_format=protocolipport&format=text",
]

def fetch_proxies():
    import requests
    ps = []
    try:
        d = requests.get(SOURCES[0], timeout=20).json()
        ps += [x["proxy"] for x in d
               if x.get("geolocation", {}).get("country") == "CN"
               and x.get("proxy", "").startswith("http")]
    except Exception:
        pass
    try:
        t = requests.get(SOURCES[1], timeout=15).text
        ps += [x.strip() for x in t.split() if x.strip().startswith("http://")]
    except Exception:
        pass
    return list(dict.fromkeys(ps))

def album_done(aid):
    cache = os.path.join(CACHE_DIR, aid + ".json")
    if not os.path.isfile(cache):
        return 0, 0, ""
    try:
        data = json.load(open(cache, encoding="utf-8"))
    except Exception:
        return 0, 0, ""
    title = data["title"]
    dirs = [d for d in glob.glob(os.path.join("downloads", "*"))
            if os.path.isdir(d) and os.path.basename(d) in title]
    done = sum(1 for d in dirs for f in os.listdir(d)
               if os.path.splitext(f)[1].lower() in EXTS)
    return done, data["total"], title

def run_chunk(aid, start, end, proxy):
    env = dict(os.environ, HTTPS_PROXY=proxy, HTTP_PROXY=proxy,
               XDL_SIGN_CACHE_TTL="25")
    cmd = [PY, "-u", "-m", "xdl", "--download-dir", "downloads",
           "--concurrency", "1", "album", aid, "--quality", "high",
           "--range", f"{start}-{end}"]
    try:
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=400)
        out = (r.stdout or "") + (r.stderr or "")
        ok = out.count("✓ [") + out.count("✓[")
        return (aid, start, end, r.returncode, ok)
    except subprocess.TimeoutExpired:
        return (aid, start, end, -1, 0)

def main():
    proxies = fetch_proxies()
    print(f"[代理池] {len(proxies)} 个候选", flush=True)
    if not proxies:
        print("无代理，60s 后重试", flush=True)
        time.sleep(60)
    pidx = 0
    while True:
        stats = {aid: album_done(aid) for aid in ALBUMS}
        total_done = sum(v[0] for v in stats.values())
        total_exp = sum(v[1] for v in stats.values())
        print(f"[进度] {total_done}/{total_exp} 集", flush=True)
        if total_exp and total_done >= total_exp:
            print("=== 全部 13 张专辑下载完成 ===", flush=True)
            break
        # 定期补充代理
        if pidx % 60 == 0:
            fresh = fetch_proxies()
            if fresh:
                proxies = list(dict.fromkeys(fresh + proxies))[:40]
                print(f"[代理刷新] 池内 {len(proxies)} 个", flush=True)
        # 构造待下载分段列表（跳过已完成段）
        chunks = []
        for aid in ALBUMS:
            done, total, _ = stats[aid]
            if not total:
                continue
            for s in range(1, total + 1, CHUNK):
                e = min(s + CHUNK - 1, total)
                # 该段已完成的集数
                seg_done = max(0, min(done, e) - s + 1)
                if seg_done < (e - s + 1):
                    chunks.append((aid, s, e))
        if not chunks:
            print("无待下载段，等待...", flush=True)
            time.sleep(30)
            continue
        # 并发跑多个段，每段不同代理
        batch = chunks[:MAX_PARALLEL]
        tasks = []
        for aid, s, e in batch:
            proxy = proxies[pidx % len(proxies)] if proxies else None
            pidx += 1
            if proxy:
                tasks.append((aid, s, e, proxy))
        print(f"[本轮] {len(tasks)} 段并行: " +
              " ".join(f"{a}:{s}-{e}" for a, s, e, _ in tasks), flush=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks) or 1) as ex:
            futs = [ex.submit(run_chunk, a, s, e, p) for a, s, e, p in tasks]
            for fut in concurrent.futures.as_completed(futs):
                aid, s, e, code, ok = fut.result()
                print(f"[段完成] {aid}:{s}-{e} rc={code} 新增~{ok}集", flush=True)
        time.sleep(2)

if __name__ == "__main__":
    main()
