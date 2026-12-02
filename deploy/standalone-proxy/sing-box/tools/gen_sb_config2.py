#!/usr/bin/env python3
"""生成带 selector + urltest 双组的 sing-box 配置。

结构:
  pick (selector) -> 默认指向 auto，可运行时切到任意节点
  auto (urltest)  -> 在候选节点里自动选优（自愈）
  route.final = pick

用法: python3 gen_sb_config2.py <sub_raw> <out.json> [--port N] [--pool 节点名1,节点名2...]
"""
import base64
import json
import sys
import urllib.parse


def decode_sub(path):
    raw = open(path, encoding="utf-8", errors="ignore").read().strip()
    try:
        return base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "ignore")
    except Exception:
        return raw


def parse_vless_ws(uri):
    if not uri.startswith("vless://"):
        return None
    body, _, frag = uri[len("vless://"):].partition("#")
    name = urllib.parse.unquote(frag) if frag else ""
    main, _, query = body.partition("?")
    q = urllib.parse.parse_qs(query)
    uuid, _, hostport = main.rpartition("@")
    host, _, port = hostport.rpartition(":")
    if not uuid or not host or not port.isdigit():
        return None
    if q.get("type", [""])[0] != "ws" or q.get("security", [""])[0] != "tls":
        return None
    sni = q.get("sni", [""])[0] or host
    ws_host = q.get("host", [""])[0] or sni
    path = urllib.parse.unquote(q.get("path", ["/"])[0] or "/")
    fp = q.get("fp", [""])[0] or "chrome"
    return {
        "type": "vless",
        "tag": name,
        "server": host,
        "server_port": int(port),
        "uuid": uuid,
        "tls": {"enabled": True, "server_name": sni, "insecure": False,
                "utls": {"enabled": True, "fingerprint": fp}},
        "transport": {"type": "ws", "path": path, "headers": {"Host": ws_host}},
    }


def main():
    sub_file, out_file = sys.argv[1], sys.argv[2]
    listen_port = 17891
    if "--port" in sys.argv:
        listen_port = int(sys.argv[sys.argv.index("--port") + 1])
    pool = None
    if "--pool" in sys.argv:
        pool = set(sys.argv[sys.argv.index("--pool") + 1].split(","))
    warp_port = None
    if "--warp-port" in sys.argv:
        warp_port = int(sys.argv[sys.argv.index("--warp-port") + 1])

    nodes, seen = [], set()
    for line in decode_sub(sub_file).splitlines():
        line = line.strip()
        if "://" not in line:
            continue
        out = parse_vless_ws(line)
        if not out or "cf" not in out["server"].lower():
            continue
        key = (out["server"], out["tls"]["server_name"], out["transport"]["path"])
        if key in seen:
            continue
        seen.add(key)
        nodes.append(out)

    if not nodes:
        raise SystemExit("没有匹配到 CF 节点")
    if pool:
        nodes = [n for n in nodes if n["tag"] in pool]
        if not nodes:
            raise SystemExit("--pool 过滤后为空")
    tags = [n["tag"] for n in nodes]

    # WARP 直连隧道（usque socks）：免费、不占机场流量，作为首选出口
    warp_out = []
    pick_members = []
    default_pick = "auto"
    if warp_port:
        warp_out = [{"type": "socks", "tag": "warp", "server": "127.0.0.1",
                     "server_port": warp_port, "version": "5"}]
        pick_members = ["warp"]
        default_pick = "warp"

    config = {
        "log": {"level": "warn", "timestamp": True},
        "inbounds": [{"type": "mixed", "tag": "in", "listen": "127.0.0.1",
                      "listen_port": listen_port}],
        "outbounds": warp_out + nodes + [
            {"type": "urltest", "tag": "auto", "outbounds": tags,
             "url": "https://www.gstatic.com/generate_204",
             "interval": "3m", "tolerance": 80},
            {"type": "selector", "tag": "pick",
             "outbounds": pick_members + ["auto"] + tags,
             "default": default_pick, "interrupt_exist_connections": True},
            {"type": "direct", "tag": "direct"},
        ],
        "route": {
            # 分流：api.github.com 直连（代理出口 IP 是共享的，匿名配额早被打满 -> 403）；
            # 国内镜像站直连（省机场流量 + 更快）；其余（github.com/codeload/ghcr 等）走代理
            "rules": [
                {"domain_suffix": ["api.github.com"], "outbound": "direct"},
                {"domain_suffix": [
                    "mirrors.tencentyun.com", "mirrors.cloud.tencent.com",
                    "mirrors.aliyun.com", "registry.npmmirror.com",
                    "pypi.tuna.tsinghua.edu.cn", "mirrors.tuna.tsinghua.edu.cn",
                    "mirrors.ustc.edu.cn", "mirrors.huaweicloud.com",
                ], "outbound": "direct"},
                {"domain_suffix": [".cn"], "outbound": "direct"},
                {"ip_is_private": True, "outbound": "direct"},
            ],
            "final": "pick",
            "auto_detect_interface": True,
        },
        "experimental": {"clash_api": {"external_controller": "127.0.0.1:19090",
                                       "secret": "SBSECRET"}},
    }
    json.dump(config, open(out_file, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("已生成 %s，节点 %d 个: %s" % (out_file, len(nodes), ", ".join(t[:16] for t in tags)))
    if warp_port:
        print("  首选出口: warp (usque socks 127.0.0.1:%d)，机场节点池作为备用 auto" % warp_port)


if __name__ == "__main__":
    main()
