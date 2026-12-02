#!/usr/bin/env python3
"""通过 Clash API 对所有节点做延迟测速并排名。"""
import concurrent.futures
import json
import sys
import urllib.parse
import urllib.request

API = "http://127.0.0.1:19090"
SECRET = sys.argv[1] if len(sys.argv) > 1 else ""
TEST_URL = "https://www.gstatic.com/generate_204"


def api_get(path):
    req = urllib.request.Request(API + path, headers={"Authorization": "Bearer " + SECRET})
    return json.load(urllib.request.urlopen(req, timeout=15))


def main():
    proxies = api_get("/proxies")["proxies"]
    skip = {"auto", "direct", "GLOBAL", "in"}
    nodes = [n for n in proxies if n not in skip and proxies[n].get("type") == "VLESS"]
    print("待测节点: %d" % len(nodes))

    def delay(name):
        q = "/proxies/%s/delay?url=%s&timeout=5000" % (
            urllib.parse.quote(name), urllib.parse.quote(TEST_URL))
        try:
            return name, api_get(q).get("delay")
        except Exception:
            return name, None

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for name, d in ex.map(delay, nodes):
            results.append((d if d else 99999, name))
    results.sort()
    print("\n=== 延迟排名(ms) ===")
    for d, name in results:
        print("  %6s  %s" % ("超时" if d >= 99999 else str(d), name))
    ok = [n for d, n in results if d < 99999]
    print("\n可用节点数: %d / %d" % (len(ok), len(nodes)))


if __name__ == "__main__":
    main()
