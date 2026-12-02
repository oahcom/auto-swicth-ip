#!/usr/bin/env python3
"""从订阅(base64 vless URI 列表)筛 CF 节点，生成 sing-box 1.13 配置。

用法: python3 gen_sb_config.py <sub_raw_file> <out_config.json> [--port 17891]
筛选规则: vless + ws + tls，且 server 域名含 "cf"（机场的 CF CDN 线路）。
"""
import base64
import json
import sys
import urllib.parse


def decode_sub(path: str) -> str:
    raw = open(path, encoding="utf-8", errors="ignore").read().strip()
    try:
        return base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "ignore")
    except Exception:
        return raw


def parse_vless_ws(uri: str):
    """解析 vless://uuid@host:port?type=ws&security=tls... 返回 sing-box outbound 或 None。"""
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

    transport_type = q.get("type", [""])[0]
    security = q.get("security", [""])[0]
    if transport_type != "ws" or security != "tls":
        return None

    sni = q.get("sni", [""])[0] or host
    ws_host = q.get("host", [""])[0] or sni
    path = urllib.parse.unquote(q.get("path", ["/"])[0] or "/")
    fp = q.get("fp", [""])[0] or "chrome"
    alpn = [a for a in q.get("alpn", [""])[0].split(",") if a]

    out = {
        "type": "vless",
        "tag": name,
        "server": host,
        "server_port": int(port),
        "uuid": uuid,
        "tls": {
            "enabled": True,
            "server_name": sni,
            "insecure": False,
            "utls": {"enabled": True, "fingerprint": fp},
        },
        "transport": {"type": "ws", "path": path, "headers": {"Host": ws_host}},
    }
    if alpn:
        out["tls"]["alpn"] = alpn
    return out


def main() -> None:
    sub_file = sys.argv[1]
    out_file = sys.argv[2]
    listen_port = 17891
    if "--port" in sys.argv:
        listen_port = int(sys.argv[sys.argv.index("--port") + 1])

    txt = decode_sub(sub_file)
    nodes, seen = [], set()
    for line in txt.splitlines():
        line = line.strip()
        if "://" not in line:
            continue
        out = parse_vless_ws(line)
        if not out:
            continue
        if "cf" not in out["server"].lower():
            continue
        key = (out["server"], out["tls"]["server_name"], out["transport"]["path"])
        if key in seen:
            continue
        seen.add(key)
        nodes.append(out)

    if not nodes:
        raise SystemExit("没有匹配到 CF 节点，请检查订阅内容")

    tags = [n["tag"] for n in nodes]
    config = {
        "log": {"level": "warn", "timestamp": True},
        "inbounds": [
            {"type": "mixed", "tag": "in", "listen": "127.0.0.1", "listen_port": listen_port}
        ],
        "outbounds": nodes
        + [
            {
                "type": "urltest",
                "tag": "auto",
                "outbounds": tags,
                "url": "https://www.gstatic.com/generate_204",
                "interval": "3m",
                "tolerance": 80,
            },
            {"type": "direct", "tag": "direct"},
        ],
        "route": {
            "rules": [
                {"ip_is_private": True, "outbound": "direct"},
            ],
            "final": "auto",
            "auto_detect_interface": True,
        },
    }
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump(config, fh, ensure_ascii=False, indent=1)
    print("已生成 %s，CF 节点 %d 个：" % (out_file, len(nodes)))
    for n in nodes:
        print("  - %-28s %s" % (n["tls"]["server_name"][:28], n["tag"][:30]))


if __name__ == "__main__":
    main()
