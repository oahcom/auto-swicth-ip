#!/usr/bin/env python3
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:9097"
SINGBOX_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "singbox-config.json-slot7.json",
)
_CLASH_SECRET = None
TEST_URL = "https://chatgpt.com/cdn-cgi/trace"
REQUIREMENTS_URL = "https://chatgpt.com/backend-api/sentinel/chat-requirements"
SLOT7_PROXY = "http://127.0.0.1:7897"
ACCT_PORT_BASE = 7901

MAX_ACCEPTABLE_MS = 1800
HIGH_DELAY_STREAK_LIMIT = 2
BLOCKED_LOCS = {"HK", "CN", "MO", "RU", "BY", "KP", "IR", "SY"}
QUARANTINE_TTL_SEC = 1800
QUARANTINE_MAX_ENTRIES = 256
MAX_CANDIDATES = 35

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PROXY_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({"http": SLOT7_PROXY, "https": SLOT7_PROXY})
)
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def log(message):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def load_clash_secret():
    global _CLASH_SECRET
    if _CLASH_SECRET:
        return _CLASH_SECRET
    secret = os.environ.get("SLOT7_CLASH_SECRET", "").strip()
    if not secret:
        with open(SINGBOX_CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        secret = cfg.get("experimental", {}).get("clash_api", {}).get(
            "secret", ""
        ).strip()
    if not secret:
        raise RuntimeError(
            "Clash API secret not found in SLOT7_CLASH_SECRET "
            f"or {SINGBOX_CONFIG_PATH}"
        )
    _CLASH_SECRET = secret
    return _CLASH_SECRET


def build_headers():
    return {"Authorization": f"Bearer {load_clash_secret()}"}


def req(path, method="GET", data=None, timeout=6):
    headers = build_headers()
    payload = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(data).encode()
    request = urllib.request.Request(
        BASE + path, headers=headers, method=method, data=payload
    )
    with OPENER.open(request, timeout=timeout) as response:
        raw = response.read().decode()
        return json.loads(raw) if raw else {}


def measure(name, timeout_ms=2500):
    try:
        q = urllib.parse.quote(name, safe="")
        result = req(
            f"/proxies/{q}/delay?timeout={timeout_ms}"
            f"&url={urllib.parse.quote(TEST_URL, safe='')}",
            timeout=4,
        )
        delay = result.get("delay")
        return delay if isinstance(delay, (int, float)) and delay > 0 else None
    except Exception:
        return None


def verify_egress(proxy_url=None):
    opener = PROXY_OPENER
    if proxy_url:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({
                "http": proxy_url, "https": proxy_url
            })
        )
    loc = colo = None
    status = "unavailable"
    headers = {"User-Agent": USER_AGENT, "Accept": "text/plain"}
    try:
        request = urllib.request.Request(TEST_URL, headers=headers)
        with opener.open(request, timeout=8) as response:
            trace = response.read().decode(errors="replace")
        fields = dict(
            line.split("=", 1) for line in trace.splitlines() if "=" in line
        )
        loc = fields.get("loc", "").strip().upper() or None
        colo = fields.get("colo", "").strip().upper() or None
    except Exception as exc:
        return False, loc, colo, status, f"trace failure: {exc}"

    if not loc:
        return False, loc, colo, status, "unreadable location"
    if loc in BLOCKED_LOCS:
        return False, loc, colo, status, f"blocked loc={loc}"

    request = urllib.request.Request(
        REQUIREMENTS_URL,
        data=b"{}",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://chatgpt.com",
            "Referer": "https://chatgpt.com/",
        },
        method="POST",
    )
    try:
        with opener.open(request, timeout=10) as response:
            status = response.getcode()
            response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        if status in (403, 429):
            return False, loc, colo, status, f"chat-requirements HTTP {status}"
    except Exception as exc:
        return False, loc, colo, status, f"requirements failure: {exc}"
    return True, loc, colo, status, "verified"


def ensure_state(state):
    if state is None:
        state = {}
    state.setdefault("node", None)
    state.setdefault("high_delay_streak", 0)
    if not isinstance(state.get("quarantine"), dict):
        state["quarantine"] = {}
    if not isinstance(state.get("acct_slots"), dict):
        state["acct_slots"] = {}
    return state


def prune(state):
    q = state["quarantine"]
    now = time.time()
    for name, expiry in list(q.items()):
        if not isinstance(expiry, (int, float)) or expiry <= now:
            del q[name]
    if len(q) > QUARANTINE_MAX_ENTRIES:
        for name, _ in sorted(q.items(), key=lambda item: item[1])[
            :len(q) - QUARANTINE_MAX_ENTRIES
        ]:
            del q[name]


def quarantined(state, name):
    return state["quarantine"].get(name, 0) > time.time()


def quarantine(state, name, reason, loc=None, colo=None, status=None):
    if not name:
        return
    prune(state)
    state["quarantine"][name] = time.time() + QUARANTINE_TTL_SEC
    prune(state)
    log(
        f"quarantine: {name} reason={reason} loc={loc or 'unknown'} "
        f"colo={colo or 'unknown'} status={status} ttl={QUARANTINE_TTL_SEC}s"
    )


def _bad_name(name):
    low = (name or "").lower()
    return low.startswith("hk-") or "warp" in low


def _proxy_url(index):
    return f"http://127.0.0.1:{ACCT_PORT_BASE + index - 1}"


def _check_account_slots(state):
    slots = {}
    try:
        proxies = req("/proxies").get("proxies", {})
    except Exception as exc:
        log(f"account selector discovery failed: {exc}")
        return
    if not isinstance(proxies, dict):
        return
    found = []
    for tag, info in proxies.items():
        match = re.fullmatch(r"proxy-acct([1-9][0-9]*)", tag)
        if match and isinstance(info, dict):
            found.append((int(match.group(1)), tag, info))
    for index, tag, info in sorted(found):
        slots[tag] = {
            "index": index, "info": info,
            "current": info.get("now", "") or "",
        }
    if not slots:
        return

    assigned = {
        tag: item["current"]
        for tag, item in slots.items()
        if item["current"]
    }
    seen = set()

    for tag, item in slots.items():
        index, info, current = item["index"], item["info"], item["current"]
        other_occupied = {
            name for other_tag, name in assigned.items()
            if other_tag != tag
        }
        slot_state = state["acct_slots"].setdefault(
            tag, {"node": None, "high_delay_streak": 0}
        )
        if slot_state.get("node") != current:
            slot_state["node"] = current
            slot_state["high_delay_streak"] = 0

        duplicate = bool(current and current in seen)
        is_bad_name = _bad_name(current)
        delay = measure(current) if current else None
        ok, loc, colo, status, reason = verify_egress(_proxy_url(index))
        unhealthy = (
            not current or is_bad_name or not ok
            or quarantined(state, current)
        )
        bad = unhealthy or duplicate
        log(
            f"{tag}: current={current} delay={delay}ms loc={loc or 'unknown'} "
            f"colo={colo or 'unknown'} status={status} egress_ok={ok} "
            f"duplicate={duplicate}"
        )

        if bad:
            why = (
                "duplicate acct assignment" if duplicate else
                "HK/WARP name" if is_bad_name else
                reason if not ok else
                "quarantined" if current else "missing current node"
            )
            if unhealthy and current:
                quarantine(state, current, why, loc, colo, status)
            slot_state["high_delay_streak"] = 0
        elif delay is not None and delay <= MAX_ACCEPTABLE_MS:
            slot_state["high_delay_streak"] = 0
            if current:
                seen.add(current)
            continue
        elif delay is not None:
            slot_state["high_delay_streak"] += 1
            if slot_state["high_delay_streak"] < HIGH_DELAY_STREAK_LIMIT:
                log(
                    f"{tag}: high latency debounce {current} {delay}ms "
                    f"[{slot_state['high_delay_streak']}/"
                    f"{HIGH_DELAY_STREAK_LIMIT}]"
                )
                if current:
                    seen.add(current)
                continue
        else:
            slot_state["high_delay_streak"] = 0
            if current:
                seen.add(current)
            continue

        unique = [
            name for name in info.get("all", [])
            if isinstance(name, str) and name and name != current
            and name not in other_occupied
            and name not in seen
            and not _bad_name(name)
            and name.lower() not in ("direct", "block", "dns-out")
            and not quarantined(state, name)
        ]
        shared = [
            n for n in info.get("all", [])
            if isinstance(n, str) and n and n != current
            and (n in other_occupied or n in seen)
            and not _bad_name(n)
            and n.lower() not in ("direct", "block", "dns-out")
            and not quarantined(state, n)
        ]
        groups = [(unique[:MAX_CANDIDATES], False)]
        if unhealthy:
            groups.append((shared[:MAX_CANDIDATES], True))
        switched = False
        for candidates, is_shared in groups:
            probed = []
            for name in candidates:
                candidate_delay = measure(name)
                if candidate_delay is None:
                    continue
                if not bad and delay is not None and (
                    candidate_delay > MAX_ACCEPTABLE_MS
                    or candidate_delay >= delay
                ):
                    continue
                probed.append((candidate_delay, name))
            for candidate_delay, name in sorted(probed):
                if not is_shared and (
                    name in other_occupied or name in seen
                ):
                    continue
                if quarantined(state, name):
                    continue
                confirm = measure(name)
                if confirm is None or confirm > MAX_ACCEPTABLE_MS:
                    continue
                if not bad and delay is not None and confirm >= delay:
                    continue
                try:
                    req(f"/proxies/{tag}", method="PUT", data={"name": name})
                except Exception as exc:
                    log(f"{tag}: switch failed {current} -> {name}: {exc}")
                    continue

                new_ok, new_loc, new_colo, new_status, new_reason = (
                    verify_egress(_proxy_url(index))
                )
                if not new_ok:
                    quarantine(
                        state, name, new_reason, new_loc, new_colo, new_status
                    )
                    log(
                        f"{tag}: verification failed for {name}; "
                        f"restoring {current or 'none'}"
                    )
                    if current and not quarantined(state, current):
                        try:
                            req(
                                f"/proxies/{tag}", method="PUT",
                                data={"name": current}
                            )
                        except Exception as exc:
                            log(f"{tag}: restore failed: {exc}")
                    continue

                slot_state["node"] = name
                slot_state["high_delay_streak"] = 0
                assigned[tag] = name
                seen.add(name)
                switched = True
                log(
                    f"{tag}: rotated {current} ({delay}ms) -> {name} "
                    f"({candidate_delay}ms confirm={confirm}ms; "
                    f"loc={new_loc} colo={new_colo} status={new_status})"
                )
                break
            if switched:
                break

        if not switched:
            if current:
                seen.add(current)
            log(f"{tag}: rotation exhausted; keeping {current or 'unknown'}")


def check_once(state=None):
    state = ensure_state(state)
    prune(state)
    _check_account_slots(state)

    info = req("/proxies/proxy")
    current = info.get("now", "") or ""
    if state["node"] != current:
        state["node"] = current
        state["high_delay_streak"] = 0

    is_hk = current.lower().startswith("hk-")
    cur_delay = measure(current) if current else None
    ok, loc, colo, status, reason = verify_egress()
    bad = is_hk or not ok or quarantined(state, current)
    log(
        f"current: {current} delay={cur_delay}ms loc={loc or 'unknown'} "
        f"colo={colo or 'unknown'} status={status} egress_ok={ok}"
    )

    if bad:
        quarantine(
            state, current, "hk- name" if is_hk else reason,
            loc, colo, status,
        )
        state["high_delay_streak"] = 0
    elif cur_delay is not None and cur_delay <= MAX_ACCEPTABLE_MS:
        state["high_delay_streak"] = 0
        return
    elif cur_delay is not None:
        state["high_delay_streak"] += 1
        if state["high_delay_streak"] < HIGH_DELAY_STREAK_LIMIT:
            log(
                f"high latency debounce: {current} {cur_delay}ms "
                f"[{state['high_delay_streak']}/{HIGH_DELAY_STREAK_LIMIT}]"
            )
            return
    else:
        state["high_delay_streak"] = 0

    prune(state)
    candidates = [
        n for n in info.get("all", [])
        if isinstance(n, str) and n and n != current
        and not n.lower().startswith("hk-")
        and n.lower() not in ("direct", "block", "dns-out")
        and "WARP" not in n.upper()
        and not quarantined(state, n)
    ]
    probed = []
    for name in candidates[:MAX_CANDIDATES]:
        delay = measure(name)
        if delay is None:
            continue
        if not bad and cur_delay is not None:
            if delay > MAX_ACCEPTABLE_MS or delay >= cur_delay:
                continue
        probed.append((delay, name))
    probed.sort()
    if not probed:
        log("no eligible candidates")
        return

    for best_delay, name in probed:
        if quarantined(state, name):
            continue
        confirm = measure(name)
        if confirm is None or confirm > MAX_ACCEPTABLE_MS:
            continue
        if not bad and cur_delay is not None and confirm >= cur_delay:
            continue
        try:
            req("/proxies/proxy", method="PUT", data={"name": name})
        except Exception as exc:
            log(f"switch failed: {name}: {exc}")
            continue
        verified, new_loc, new_colo, new_status, new_reason = verify_egress()
        if not verified:
            quarantine(state, name, new_reason, new_loc, new_colo, new_status)
            log(
                f"verification failed: {name} loc={new_loc} "
                f"colo={new_colo} status={new_status}; trying next"
            )
            if current and not quarantined(state, current):
                try:
                    req("/proxies/proxy", method="PUT", data={"name": current})
                except Exception as exc:
                    log(f"restore failed: {exc}")
            continue
        state["node"] = name
        state["high_delay_streak"] = 0
        log(
            f"rotated: {current} ({cur_delay}ms loc={loc} colo={colo} "
            f"status={status}) -> {name} ({best_delay}ms confirm={confirm}ms "
            f"loc={new_loc} colo={new_colo} status={new_status})"
        )
        return
    log("rotation exhausted: no verified candidate available")


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--loop":
        try:
            interval = float(sys.argv[2])
            if interval <= 0:
                raise ValueError("interval must be positive")
        except ValueError as exc:
            print(f"invalid interval: {exc}", file=sys.stderr)
            sys.exit(2)
        state = {
            "node": None, "high_delay_streak": 0,
            "quarantine": {}, "acct_slots": {},
        }
        while True:
            try:
                check_once(state)
            except Exception as exc:
                log(f"error: {exc}")
            time.sleep(interval)
    else:
        try:
            check_once()
        except Exception as exc:
            log(f"error: {exc}")
            sys.exit(1)


if __name__ == "__main__":
    main()
