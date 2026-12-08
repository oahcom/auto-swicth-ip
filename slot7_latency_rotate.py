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
    loc = colo = egress_ip = None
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
        egress_ip = fields.get("ip", "").strip() or None
    except Exception as exc:
        return False, loc, colo, status, f"trace failure: {exc}", egress_ip

    if not loc:
        return False, loc, colo, status, "unreadable location", egress_ip
    if loc in BLOCKED_LOCS:
        return False, loc, colo, status, f"blocked loc={loc}", egress_ip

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
            return (
                False, loc, colo, status,
                f"chat-requirements HTTP {status}", egress_ip,
            )
    except Exception as exc:
        return False, loc, colo, status, f"requirements failure: {exc}", egress_ip
    return True, loc, colo, status, "verified", egress_ip


def _unpack_egress(result):
    if len(result) >= 6:
        return result[0], result[1], result[2], result[3], result[4], result[5]
    return result[0], result[1], result[2], result[3], result[4], None


def ensure_state(state):
    if state is None:
        state = {}
    state.setdefault("node", None)
    state.setdefault("high_delay_streak", 0)
    if not isinstance(state.get("quarantine"), dict):
        state["quarantine"] = {}
    if not isinstance(state.get("acct_slots"), dict):
        state["acct_slots"] = {}
    if not isinstance(state.get("dead_cache"), dict):
        state["dead_cache"] = {}
    blocked_region = state.get("blocked_region")
    if isinstance(blocked_region, dict):
        state["blocked_region"] = blocked_region
    elif isinstance(blocked_region, (list, set, tuple)):
        state["blocked_region"] = {name: True for name in blocked_region}
    else:
        state["blocked_region"] = {}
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
    dead = state["dead_cache"]
    for name, expiry in list(dead.items()):
        if not isinstance(expiry, (int, float)) or expiry <= now:
            del dead[name]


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


def _prepare_delay_cache(names, state, cache):
    from concurrent.futures import ThreadPoolExecutor

    prune(state)
    pending = []
    excluded = set(state["blocked_region"]) | set(state["dead_cache"])
    for name in dict.fromkeys(names):
        if (not isinstance(name, str) or not name or name in cache
                or name in excluded or quarantined(state, name)
                or _bad_name(name)
                or name.lower() in ("direct", "block", "dns-out")):
            continue
        pending.append(name)
    if not pending:
        return cache
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = {pool.submit(measure, name): name for name in pending}
        for future, name in futures.items():
            try:
                delay = future.result()
            except Exception:
                delay = None
            cache[name] = delay
            if delay is None:
                state["dead_cache"][name] = time.time() + 300
    return cache


def _check_account_slots(
    state, delay_cache=None, occupied=None, proxies=None,
    occupied_ips=None, slot_ips=None,
):
    prepare_cache = delay_cache is None
    delay_cache = delay_cache if delay_cache is not None else {}
    occupied = occupied if occupied is not None else set()
    occupied_ips = occupied_ips if occupied_ips is not None else set()
    slot_ips = slot_ips if slot_ips is not None else {}
    node_ips = {}
    if proxies is None:
        try:
            proxies = req("/proxies").get("proxies", {})
        except Exception as exc:
            log(f"account selector discovery failed: {exc}")
            return
    if not isinstance(proxies, dict):
        return
    slots = {}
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

    if prepare_cache:
        _prepare_delay_cache(
            [n for it in slots.values()
             for n in it["info"].get("all", [])],
            state, delay_cache,
        )
    assigned = {
        tag: item["current"]
        for tag, item in slots.items()
        if item["current"]
    }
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

        duplicate = bool(current and current in occupied)
        is_bad_name = _bad_name(current)
        delay = delay_cache.get(current) if current else None
        ok, loc, colo, status, reason, egress_ip = _unpack_egress(
            verify_egress(_proxy_url(index))
        )
        if current and egress_ip:
            node_ips[current] = egress_ip
        if current and loc in BLOCKED_LOCS:
            state["blocked_region"][current] = loc or True
            ok = False
        unhealthy = (
            not current or is_bad_name or not ok
            or quarantined(state, current)
            or current in state["blocked_region"]
        )
        duplicate_ip = bool(
            not unhealthy and egress_ip and egress_ip in occupied_ips
        )
        bad = unhealthy or duplicate or duplicate_ip
        log(
            f"{tag}: current={current} delay={delay}ms loc={loc or 'unknown'} "
            f"colo={colo or 'unknown'} ip={egress_ip or 'unknown'} "
            f"status={status} egress_ok={ok} "
            f"duplicate={duplicate} duplicate_ip={duplicate_ip}"
        )

        high_latency_trigger = False
        if unhealthy or duplicate:
            if current and (is_bad_name or not ok):
                quarantine(
                    state, current,
                    "HK/WARP name" if is_bad_name else reason,
                    loc, colo, status,
                )
            slot_state["high_delay_streak"] = 0
        elif duplicate_ip:
            if delay is not None and delay > MAX_ACCEPTABLE_MS:
                slot_state["high_delay_streak"] += 1
                high_latency_trigger = (
                    slot_state["high_delay_streak"] >= HIGH_DELAY_STREAK_LIMIT
                )
            else:
                slot_state["high_delay_streak"] = 0
        elif delay is not None and delay <= MAX_ACCEPTABLE_MS:
            slot_state["high_delay_streak"] = 0
            if current:
                occupied.add(current)
            if egress_ip:
                occupied_ips.add(egress_ip)
                slot_ips[tag] = egress_ip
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
                    occupied.add(current)
                if egress_ip:
                    occupied_ips.add(egress_ip)
                    slot_ips[tag] = egress_ip
                continue
            high_latency_trigger = True
        else:
            slot_state["high_delay_streak"] = 0
            if current:
                occupied.add(current)
            if egress_ip:
                occupied_ips.add(egress_ip)
                slot_ips[tag] = egress_ip
            continue

        must_switch = unhealthy or duplicate or high_latency_trigger
        unique = [
            name for name in info.get("all", [])
            if isinstance(name, str) and name and name != current
            and name not in other_occupied
            and name not in occupied
            and not _bad_name(name)
            and name.lower() not in ("direct", "block", "dns-out")
            and not quarantined(state, name)
            and name not in state["blocked_region"]
            and name not in state["dead_cache"]
        ]
        shared = [
            n for n in info.get("all", [])
            if isinstance(n, str) and n and n != current
            and (n in other_occupied or n in occupied)
            and not _bad_name(n)
            and n.lower() not in ("direct", "block", "dns-out")
            and not quarantined(state, n)
            and n not in state["blocked_region"]
            and n not in state["dead_cache"]
        ]
        groups = [(unique, False)]
        if unhealthy:
            groups.append((shared, True))
        switched = False
        fallback_candidate = None
        last_put = current
        for candidates, is_shared in groups:
            probed = []
            for name in candidates:
                candidate_delay = delay_cache.get(name)
                if candidate_delay is None or candidate_delay > MAX_ACCEPTABLE_MS:
                    continue
                if not bad and delay is not None and (
                    candidate_delay >= delay
                ):
                    continue
                if not must_switch and node_ips.get(name) in occupied_ips:
                    continue
                ip_known_dup = 1 if node_ips.get(name) in occupied_ips else 0
                probed.append((ip_known_dup, candidate_delay, name))
            for _, candidate_delay, name in sorted(probed):
                if not is_shared and (
                    name in other_occupied or name in occupied
                ):
                    continue
                if quarantined(state, name):
                    continue
                confirm = delay_cache.get(name)
                if confirm is None or confirm > MAX_ACCEPTABLE_MS:
                    continue
                if not bad and delay is not None and confirm >= delay:
                    continue
                try:
                    req(f"/proxies/{tag}", method="PUT", data={"name": name})
                    last_put = name
                except Exception as exc:
                    log(f"{tag}: switch failed {current} -> {name}: {exc}")
                    continue

                new_ok, new_loc, new_colo, new_status, new_reason, new_ip = (
                    _unpack_egress(verify_egress(_proxy_url(index)))
                )
                if new_ip:
                    node_ips[name] = new_ip
                if not new_ok or new_loc in BLOCKED_LOCS:
                    if new_loc in BLOCKED_LOCS:
                        state["blocked_region"][name] = new_loc or True
                    else:
                        quarantine(
                            state, name, new_reason, new_loc,
                            new_colo, new_status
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
                            last_put = current
                        except Exception as exc:
                            log(f"{tag}: restore failed: {exc}")
                    continue

                if new_ip and new_ip in occupied_ips:
                    if must_switch and fallback_candidate is None:
                        fallback_candidate = (
                            name, candidate_delay, confirm,
                            new_loc, new_colo, new_status, new_ip,
                        )
                    continue

                slot_state["node"] = name
                slot_state["high_delay_streak"] = 0
                occupied.add(name)
                if new_ip:
                    occupied_ips.add(new_ip)
                    slot_ips[tag] = new_ip
                assigned[tag] = name
                info["now"] = name
                item["current"] = name
                switched = True
                log(
                    f"{tag}: rotated {current} ({delay}ms) -> {name} "
                    f"({candidate_delay}ms confirm={confirm}ms; "
                    f"loc={new_loc} colo={new_colo} ip={new_ip or 'unknown'} "
                    f"status={new_status})"
                )
                break
            if switched:
                break

        if not switched and fallback_candidate is not None:
            (
                fb_name, fb_delay, fb_confirm,
                fb_loc, fb_colo, fb_status, fb_ip,
            ) = fallback_candidate
            applied = last_put == fb_name
            if not applied:
                try:
                    req(f"/proxies/{tag}", method="PUT", data={"name": fb_name})
                    applied = True
                except Exception as exc:
                    log(
                        f"{tag}: fallback switch failed "
                        f"{current} -> {fb_name}: {exc}"
                    )
            if applied:
                slot_state["node"] = fb_name
                slot_state["high_delay_streak"] = 0
                occupied.add(fb_name)
                if fb_ip:
                    occupied_ips.add(fb_ip)
                    slot_ips[tag] = fb_ip
                assigned[tag] = fb_name
                info["now"] = fb_name
                item["current"] = fb_name
                switched = True
                log(
                    f"{tag}: rotated {current} ({delay}ms) -> {fb_name} "
                    f"({fb_delay}ms confirm={fb_confirm}ms; "
                    f"loc={fb_loc} colo={fb_colo} ip={fb_ip or 'unknown'} "
                    f"status={fb_status} shared_ip=True)"
                )

        if not switched:
            if current and last_put != current and not quarantined(state, current):
                try:
                    req(f"/proxies/{tag}", method="PUT", data={"name": current})
                except Exception as exc:
                    log(f"{tag}: restore failed: {exc}")
            if current:
                occupied.add(current)
            if egress_ip:
                occupied_ips.add(egress_ip)
                slot_ips[tag] = egress_ip
            log(f"{tag}: rotation exhausted; keeping {current or 'unknown'}")


def check_once(state=None):
    state = ensure_state(state)
    started = time.monotonic()
    proxies = {}
    slot_ips = {}
    try:
        prune(state)
        try:
            proxies = req("/proxies").get("proxies", {})
            if not isinstance(proxies, dict):
                proxies = {}
        except Exception as exc:
            log(f"proxy discovery failed: {exc}")
        proxy_info = proxies.get("proxy", {})
        if not isinstance(proxy_info, dict):
            proxy_info = {}
        if not proxy_info:
            try:
                proxy_info = req("/proxies/proxy")
            except Exception as exc:
                log(f"main proxy discovery failed: {exc}")
                return
        current = proxy_info.get("now", "") or ""
        if state["node"] != current:
            state["node"] = current
            state["high_delay_streak"] = 0
        names = list(proxy_info.get("all", []))
        for info in proxies.values():
            if isinstance(info, dict):
                names.extend(info.get("all", []))
        cache = {}
        _prepare_delay_cache(names, state, cache)
        occupied = {current} if current else set()
        occupied_ips = set()
        if proxies:
            _check_account_slots(
                state, cache, occupied, proxies,
                occupied_ips=occupied_ips, slot_ips=slot_ips,
            )

        is_hk = _bad_name(current)
        cur_delay = cache.get(current) if current else None
        ok, loc, colo, status, reason, cur_ip = _unpack_egress(verify_egress())
        if cur_ip:
            slot_ips["proxy"] = cur_ip
        if current and loc in BLOCKED_LOCS:
            state["blocked_region"][current] = loc or True
            ok = False
        bad = (
            is_hk or not ok or quarantined(state, current)
            or current in state["blocked_region"]
        )
        log(
            f"current: {current} delay={cur_delay}ms loc={loc or 'unknown'} "
            f"colo={colo or 'unknown'} ip={cur_ip or 'unknown'} "
            f"status={status} egress_ok={ok}"
        )
        if bad:
            if current and (is_hk or not ok):
                quarantine(
                    state, current, "HK/WARP name" if is_hk else reason,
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
                    f"[{state['high_delay_streak']}/"
                    f"{HIGH_DELAY_STREAK_LIMIT}]"
                )
                return
        else:
            state["high_delay_streak"] = 0

        candidates = [
            n for n in proxy_info.get("all", [])
            if isinstance(n, str) and n and n != current
            and not _bad_name(n) and n.lower() not in ("direct", "block", "dns-out")
            and not quarantined(state, n)
            and n not in state["blocked_region"]
            and n not in state["dead_cache"]
        ]
        unique = [n for n in candidates if n not in occupied]
        shared = [n for n in candidates if n in occupied]
        probed = []
        for name in unique:
            delay = cache.get(name)
            if delay is None:
                continue
            if not bad and cur_delay is not None and (
                delay > MAX_ACCEPTABLE_MS or delay >= cur_delay
            ):
                continue
            probed.append((delay, name))
        if not probed and bad:
            for name in shared:
                delay = cache.get(name)
                if delay is not None and delay <= MAX_ACCEPTABLE_MS:
                    probed.append((delay, name))
        for best_delay, name in sorted(probed):
            if name in state["blocked_region"] or quarantined(state, name):
                continue
            try:
                req("/proxies/proxy", method="PUT", data={"name": name})
            except Exception as exc:
                log(f"switch failed: {name}: {exc}")
                continue
            verified, new_loc, new_colo, new_status, new_reason, new_ip = (
                _unpack_egress(verify_egress())
            )
            if not verified or new_loc in BLOCKED_LOCS:
                if new_loc in BLOCKED_LOCS:
                    state["blocked_region"][name] = new_loc or True
                else:
                    quarantine(
                        state, name, new_reason, new_loc, new_colo, new_status
                    )
                log(
                    f"verification failed: {name} loc={new_loc} "
                    f"colo={new_colo} status={new_status}; trying next"
                )
                try:
                    req("/proxies/proxy", method="PUT", data={"name": current})
                except Exception as exc:
                    log(f"restore failed: {exc}")
                continue
            state["node"] = name
            state["high_delay_streak"] = 0
            proxies["proxy"] = {"now": name}
            if new_ip:
                slot_ips["proxy"] = new_ip
            else:
                slot_ips.pop("proxy", None)
            log(
                f"rotated: {current} ({cur_delay}ms loc={loc} colo={colo} "
                f"ip={cur_ip or 'unknown'} status={status}) -> {name} "
                f"({best_delay}ms loc={new_loc} colo={new_colo} "
                f"ip={new_ip or 'unknown'} status={new_status})"
            )
            break
    finally:
        selected = []
        for tag, info in proxies.items():
            if tag == "proxy" or re.fullmatch(r"proxy-acct[1-9][0-9]*", tag):
                if isinstance(info, dict) and info.get("now"):
                    selected.append(info["now"])
        counts = {}
        for name in selected:
            counts[name] = counts.get(name, 0) + 1
        unique_ips = len({ip for ip in slot_ips.values() if ip})
        log(
            f"cycle_sec={time.monotonic() - started:.2f} "
            f"slots={len(selected)} unique_nodes={len(counts)} "
            f"unique_ips={unique_ips} "
            f"max_shared={max(counts.values(), default=0)}"
        )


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
