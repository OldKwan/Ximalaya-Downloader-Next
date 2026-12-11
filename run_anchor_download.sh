#!/usr/bin/env bash
# 主播批次下载（走大陆出口代理，含代理轮换/断点续传/sign缓存）
#
# 用法（把 <大陆代理> 换成实际的 http://host:port）：
#   bash run_anchor_download.sh http://123.123.123.123:8080
#
# 脚本会先验证出口是中国大陆，然后自动逐张下载 13 张专辑的全部音频，
# 失败自动换代理重试、已完成集自动跳过，直到 6237 集全部下完。
set -euo pipefail
cd "$(dirname "$0")"

PROXY="${1:-${HTTPS_PROXY:-}}"
if [ -z "$PROXY" ]; then
    echo "用法: bash run_anchor_download.sh http://<大陆代理地址>:<端口>"
    exit 1
fi
export HTTPS_PROXY="$PROXY"
export HTTP_PROXY="$PROXY"

echo "=== 验证代理出口 ==="
.venv/Scripts/python.exe -c "
import requests
d = requests.get('https://ipinfo.io/json', timeout=15).json()
print('出口 IP:', d.get('ip'), '国家:', d.get('country'), '城市:', d.get('city'))
assert d.get('country') == 'CN', '代理出口不是中国大陆，请换大陆出口代理'
print('✓ 出口为中国大陆')
"

echo "=== 启动自动下载守护（代理轮换 + 断点续传）==="
.venv/Scripts/python.exe -u _daemon_download.py
