#!/usr/bin/env bash
# 刷新 CF 订阅并重建 sing-box 配置（订阅里的 uuid/域名会轮换，节点失效时跑这个）
# 用法: bash ~/sing-box/refresh.sh
set -euo pipefail
D=/home/ubuntu/sing-box
SUB_RAW=/tmp/asip_sub.raw
NEW_CFG=/tmp/asip_new.json

# 已实测吞吐合格的节点池（圣何塞 01-07 + 洛杉矶 08，约 1MB/s 级）
POOL="🇺🇸美国圣何塞01-0.1倍,🇺🇸美国圣何塞02-0.1倍,🇺🇸美国圣何塞03-0.1倍,🇺🇸美国圣何塞04-0.1倍,🇺🇸美国圣何塞05-0.1倍,🇺🇸美国圣何塞06-0.1倍,🇺🇸美国圣何塞07-0.1倍,🇺🇸美国洛杉矶08-0.1倍"

URL=$(sed -n 's/^DASHO_SUB_URL=//p' "$D/sub.url")
[ -n "$URL" ] || { echo "错误: $D/sub.url 中未找到 DASHO_SUB_URL"; exit 1; }

echo "[1/4] 拉取订阅"
curl -fL --retry 3 --retry-delay 2 --max-time 60 -s -o "$SUB_RAW" "$URL"

echo "[2/4] 生成配置"
if ! python3 "$D/tools/gen_sb_config2.py" "$SUB_RAW" "$NEW_CFG" --port 17891 --warp-port 2085 --pool "$POOL" 2>/dev/null; then
  echo "  警告: 节点池名称未命中，回退为全部 CF 节点；建议重跑 tools/sb_speed.sh 重新定池"
  python3 "$D/tools/gen_sb_config2.py" "$SUB_RAW" "$NEW_CFG" --port 17891 --warp-port 2085
fi

echo "[3/4] 注入 Clash API 密钥"
python3 - <<'PY'
import json
p = "/tmp/asip_new.json"
c = json.load(open(p))
c["experimental"]["clash_api"]["secret"] = open("/home/ubuntu/sing-box/clash.secret").read().strip()
json.dump(c, open(p, "w"), ensure_ascii=False, indent=1)
PY

echo "[4/4] 校验并热切换"
"$D/sing-box" check -c "$NEW_CFG"
install -m 600 "$NEW_CFG" "$D/config.json"
sudo systemctl restart sing-box
sleep 5
systemctl is-active sing-box
curl -x http://127.0.0.1:17891 --http1.1 -s --max-time 20 -o /dev/null \
  -w "  自检: api.github.com HTTP %{http_code} %{time_total}s\n" https://api.github.com
curl -x http://127.0.0.1:17891 --http1.1 -s --max-time 20 -o /dev/null \
  -w "  自检: github.com    HTTP %{http_code} %{time_total}s\n" https://github.com
rm -f "$SUB_RAW" "$NEW_CFG"
echo "完成。若 runner 侧异常请 systemctl restart actions.runner.*"
