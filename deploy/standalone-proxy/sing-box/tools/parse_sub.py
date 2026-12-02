#!/usr/bin/env python3
"""解码订阅(base64 URI 列表)并输出节点清单摘要。"""
import base64
import sys
import urllib.parse


def decode(raw: str) -> str:
    raw = raw.strip()
    try:
        return base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "ignore")
    except Exception:
        return raw


def main(path: str) -> None:
    txt = decode(open(path, encoding="utf-8", errors="ignore").read())
    lines = [ln for ln in txt.splitlines() if "://" in ln]
    print("=== %s: %d 节点 ===" % (path, len(lines)))
    for ln in lines:
        scheme = ln.split("://", 1)[0]
        frag = ln.split("#", 1)[1] if "#" in ln else ""
        name = urllib.parse.unquote(frag)
        body = ln.split("://", 1)[1].split("#", 1)[0].split("?", 1)[0]
        host = body.rsplit("@", 1)[-1]
        query = ln.split("?", 1)[1].split("#", 1)[0] if "?" in ln else ""
        q = urllib.parse.parse_qs(query)
        transport = q.get("type", ["-"])[0]
        security = q.get("security", ["-"])[0]
        sni = q.get("sni", [""])[0]
        wshost = q.get("host", [""])[0]
        print("  %-9s %-46s %-13s sni=%-24s ws=%s  %s"
              % (scheme, host, transport + "/" + security, sni[:24], wshost[:22], name[:26]))


if __name__ == "__main__":
    for p in sys.argv[1:]:
        main(p)
