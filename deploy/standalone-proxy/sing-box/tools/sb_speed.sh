#!/usr/bin/env bash
# 逐个切节点做真实吞吐测试（下载 GitHub release 前 3MB），输出排名。
# 用法: sb_speed.sh <clash_secret> <node1> <node2> ...
set -u
SEC="$1"; shift
API="http://127.0.0.1:19090"
PROXY="http://127.0.0.1:17891"
URL="https://github.com/actions/runner/releases/download/v2.338.2/actions-runner-linux-x64-2.338.2.tar.gz"

for n in "$@"; do
  enc=$(python3 -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1]))" "$n")
  code=$(curl -s -o /dev/null -w "%{http_code}" -X PUT \
    -H "Authorization: Bearer $SEC" -H "Content-Type: application/json" \
    --data "{\"name\":\"$n\"}" "$API/proxies/pick")
  sleep 1
  read -r speed http t < <(curl -x "$PROXY" --http1.1 -sL -r 0-3000000 -o /dev/null \
    --max-time 60 -w "%{speed_download} %{http_code} %{time_total}" "$URL")
  kb=$(awk -v s="$speed" 'BEGIN{printf "%.0f", s/1024}')
  echo "$kb KB/s  HTTP $http  ${t}s  switch=$code  $n"
done
# 收尾：切回自动组
curl -s -o /dev/null -X PUT -H "Authorization: Bearer $SEC" -H "Content-Type: application/json" \
  --data '{"name":"auto"}' "$API/proxies/pick"
echo "--- 已切回 auto ---"
