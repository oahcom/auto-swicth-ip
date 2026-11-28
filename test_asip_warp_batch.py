"""Regression tests for asip-cli WARP unit batch rollback helpers."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parent / "deploy" / "asip-cli.sh"


def _locale_available(name: str) -> bool:
    if not shutil.which("locale"):
        return False
    try:
        result = subprocess.run(
            ["locale", "-a"], capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    normalize = lambda value: value.lower().replace("_", "").replace("-", "")
    wanted = normalize(name)
    return any(normalize(line.strip()) == wanted for line in result.stdout.splitlines())


def _run_batch_case(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    if not shutil.which("bash"):
        pytest.skip("bash is required")
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    units = ("warp-wg-1.service", "warp-wg-2.service")
    for unit in units:
        (unit_dir / unit).write_text(f"original:{unit}\n", encoding="utf-8")

    env_file = tmp_path / "cli.env"
    env_file.write_text(
        "\n".join([
            f"ASIP_LOG={tmp_path}/daemon.log",
            f"ASIP_GATE_LOG={tmp_path}/gate.log",
            f"ASIP_SECRET_FILE={tmp_path}/secret",
            "ASIP_CLASH_API=http://127.0.0.1:1",
            "ASIP_PY=python3",
            f"ASIP_IP_USED_FILE={tmp_path}/ip-used.json",
            f"ASIP_CYCLES_FILE={tmp_path}/cycles.json",
            f"ASIP_LINE_STATE_FILE={tmp_path}/line-state.json",
            "ASIP_SOCKS_HOST=127.0.0.1",
            f"ASIP_UNIT_DIR={unit_dir}",
            "ASIP_SYSTEMD_SCOPE=system",
            f"ASIP_DIR={tmp_path}",
            "ASIP_SERVICE=asip-test.service",
            "ASIP_WARP_SELECTOR=opencode-out",
            "ASIP_POOL_SELECTOR=proxy",
            "ASIP_WARP_MEMBERS='WARP-WG-1 1110 warp-wg-1.service",
            "WARP-WG-2 1111 warp-wg-2.service'",
            "",
        ]),
        encoding="utf-8",
    )
    script = f"""
set -- -h
source "$ASIP_SCRIPT" >/dev/null
_as_root() {{ "$@"; }}
{body}
"""
    env = os.environ.copy()
    env["ASIP_CLI_ENV"] = str(env_file)
    env["ASIP_SCRIPT"] = str(SCRIPT)
    return subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, timeout=10
    )


def test_cmd_warp_stop_start_success_roundtrip(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_singbox() { return 0; }
_sctl() {
  case "$1" in
    is-active) printf 'active\n' ;;
    stop|start|daemon-reload) return 0 ;;
    *) return 0 ;;
  esac
}
_exit_now() { echo proxy; }
sleep() { :; }
bin="$ASIP_DIR/test-bin"
mkdir -p "$bin"
cat > "$bin/curl" <<'SH'
#!/bin/sh
printf 'warp=on\n'
SH
chmod +x "$bin/curl"
PATH="$bin:$PATH"
export PATH
cmd_warp stop || exit 50
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -L "$f" ] && [ -f "$f.asip-bak" ] || exit 51
done
cmd_warp start || exit 52
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -f "$f" ] && [ ! -L "$f" ] && [ ! -e "$f.asip-bak" ] || exit 53
done
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_stop_rolls_back_partial_mask_failure(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_singbox() { return 0; }
_sctl() {
  case "$1" in
    stop|start|daemon-reload) printf '%s\n' "$1" >> "$ASIP_DIR/sctl.log"; return 0 ;;
    *) return 0 ;;
  esac
}
_exit_now() { echo proxy; }
calls=0
_as_root() {
  if [ "$1" = mv ] && [ "$2" = -Tf ]; then
    calls=$((calls + 1))
    [ "$calls" -ne 2 ] || return 99
  fi
  "$@"
}
cmd_warp stop && exit 60
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -f "$f" ] && [ ! -L "$f" ] && [ ! -e "$f.asip-bak" ] || exit 61
done
grep -qx start "$ASIP_DIR/sctl.log" || exit 62
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_start_selector_failure_leaves_masked_units_untouched(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_warp_mask_units || exit 100
_singbox() { return 99; }
_sctl() { echo "$1" >> "$ASIP_DIR/systemctl-called"; return 0; }
cmd_warp start && exit 101
[ ! -e "$ASIP_DIR/systemctl-called" ] || exit 102
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -L "$f" ] && [ -f "$f.asip-bak" ] || exit 103
done
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_start_remasks_when_systemd_start_fails(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_warp_mask_units || exit 90
_singbox() { return 0; }
_sctl() {
  case "$1" in
    start) return 99 ;;
    stop|daemon-reload) return 0 ;;
    *) return 0 ;;
  esac
}
_exit_now() { echo proxy; }
cmd_warp start && exit 91
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -L "$f" ] && [ "$(readlink "$f")" = /dev/null ] && [ -f "$f.asip-bak" ] || exit 92
done
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_stop_restarts_units_when_systemd_stop_fails(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_singbox() { return 0; }
_sctl() {
  case "$1" in
    stop) return 99 ;;
    start) echo started > "$ASIP_DIR/rollback-started"; return 0 ;;
    *) return 0 ;;
  esac
}
cmd_warp stop && exit 93
[ -f "$ASIP_DIR/rollback-started" ] || exit 94
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -f "$f" ] && [ ! -L "$f" ] && [ ! -e "$f.asip-bak" ] || exit 95
done
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_start_remasks_after_partial_restore_failure(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_warp_mask_units || exit 70
_singbox() { return 0; }
_sctl() {
  case "$1" in
    stop|start|daemon-reload) return 0 ;;
    *) return 0 ;;
  esac
}
_exit_now() { echo proxy; }
calls=0
_as_root() {
  if [ "$1" = mv ] && [ "$2" = -f ]; then
    calls=$((calls + 1))
    [ "$calls" -ne 2 ] || return 99
  fi
  "$@"
}
cmd_warp start && exit 80
_as_root() { "$@"; }
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -L "$f" ] && [ "$(readlink "$f")" = /dev/null ] && [ -f "$f.asip-bak" ] || exit 81
done
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_preflight_failure_does_not_switch_selector_or_stop(tmp_path):
    result = _run_batch_case(tmp_path, r"""
rm -f "$ASIP_UNIT_DIR/warp-wg-1.service"
ln -s /dev/null "$ASIP_UNIT_DIR/warp-wg-1.service"
_singbox() { echo called > "$ASIP_DIR/selector-called"; return 0; }
_sctl() { echo "$1" >> "$ASIP_DIR/systemctl-called"; return 0; }
cmd_warp stop && exit 43
[ ! -e "$ASIP_DIR/selector-called" ] || exit 44
[ ! -e "$ASIP_DIR/systemctl-called" ] || exit 45
""")
    assert result.returncode == 0, result.stderr


def test_warp_unit_preflight_rejects_unknown_mask_before_changes(tmp_path):
    result = _run_batch_case(tmp_path, r"""
rm -f "$ASIP_UNIT_DIR/warp-wg-1.service"
ln -s /dev/null "$ASIP_UNIT_DIR/warp-wg-1.service"
_warp_mask_units --check && exit 40
[ -f "$ASIP_UNIT_DIR/warp-wg-2.service" ] || exit 41
[ ! -e "$ASIP_UNIT_DIR/warp-wg-2.service.asip-bak" ] || exit 42
""")
    assert result.returncode == 0, result.stderr


def test_warp_unit_batch_mask_restore_roundtrip(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_warp_mask_units || exit 10
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -L "$f" ] && [ "$(readlink "$f")" = /dev/null ] && [ -f "$f.asip-bak" ] || exit 11
done
_warp_restore_units || exit 12
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -f "$f" ] && [ ! -L "$f" ] && [ ! -e "$f.asip-bak" ] || exit 13
  grep -qx "original:$u" "$f" || exit 14
done
""")
    assert result.returncode == 0, result.stderr


def test_warp_unit_mask_partial_failure_can_be_rolled_back(tmp_path):
    result = _run_batch_case(tmp_path, r"""
calls=0
_as_root() {
  if [ "$1" = mv ] && [ "$2" = -Tf ]; then
    calls=$((calls + 1))
    [ "$calls" -ne 2 ] || return 99
  fi
  "$@"
}
_warp_mask_units && exit 20
_as_root() { "$@"; }
_warp_restore_units || exit 21
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -f "$f" ] && [ ! -L "$f" ] && [ ! -e "$f.asip-bak" ] || exit 22
  grep -qx "original:$u" "$f" || exit 23
done
""")
    assert result.returncode == 0, result.stderr


def test_warp_unit_restore_partial_failure_can_be_remasked(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_warp_mask_units || exit 30
calls=0
_as_root() {
  if [ "$1" = mv ] && [ "$2" = -f ]; then
    calls=$((calls + 1))
    [ "$calls" -ne 2 ] || return 99
  fi
  "$@"
}
_warp_restore_units && exit 31
_as_root() { "$@"; }
_warp_mask_units || exit 32
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -L "$f" ] && [ "$(readlink "$f")" = /dev/null ] && [ -f "$f.asip-bak" ] || exit 33
done
""")
    assert result.returncode == 0, result.stderr



def test_warp_restore_rejects_symlink_backup(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_warp_mask_units || exit 110
f="$ASIP_UNIT_DIR/warp-wg-1.service"
external="$ASIP_DIR/external-unit"
printf 'untrusted-target\n' > "$external"
rm -f "$f.asip-bak"
ln -s "$external" "$f.asip-bak"
_warp_restore_units && exit 111
[ -L "$f" ] && [ "$(readlink "$f")" = /dev/null ] || exit 112
[ -L "$f.asip-bak" ] && [ "$(readlink "$f.asip-bak")" = "$external" ] || exit 113
grep -qx 'untrusted-target' "$external" || exit 114
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_lifecycle_lock_is_held_across_operation(tmp_path):
    result = _run_batch_case(tmp_path, r"""
command -v flock >/dev/null || exit 119
worker='
set -- -h
source "$ASIP_SCRIPT" >/dev/null
_cmd_warp_unlocked() {
  : > "$ASIP_DIR/inside-operation"
  while [ ! -e "$ASIP_DIR/release-operation" ]; do sleep 0.01; done
}
cmd_warp stop
'
bash -c "$worker" &
pid=$!
for i in $(seq 1 200); do
  [ -e "$ASIP_DIR/inside-operation" ] && break
  sleep 0.01
done
[ -e "$ASIP_DIR/inside-operation" ] || { kill "$pid" 2>/dev/null; exit 120; }
flock -n "$ASIP_DIR/.warp/warp-lifecycle.lock" -c true && {
  touch "$ASIP_DIR/release-operation"
  wait "$pid"
  exit 121
}
touch "$ASIP_DIR/release-operation"
wait "$pid" || exit 122
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_start_does_not_mask_when_stop_rollback_fails(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_warp_mask_units || exit 130
_singbox() { return 0; }
_sctl() {
  case "$1" in
    start|stop) return 99 ;;
    daemon-reload) return 0 ;;
    *) return 0 ;;
  esac
}
cmd_warp start && exit 131
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -f "$f" ] && [ ! -L "$f" ] && [ ! -e "$f.asip-bak" ] || exit 132
done
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_stop_cleans_partial_backup_after_cp_failure(tmp_path):
    result = _run_batch_case(tmp_path, r"""
_singbox() { return 0; }
_sctl() {
  case "$1" in
    stop|start|daemon-reload) printf '%s\n' "$1" >> "$ASIP_DIR/sctl.log"; return 0 ;;
    *) return 0 ;;
  esac
}
_as_root() {
  if [ "$1" = cp ] && [[ "$4" == *warp-wg-2.service.asip-bak ]]; then
    printf 'partial backup\n' > "$4"
    return 99
  fi
  "$@"
}
cmd_warp stop && exit 140
for u in $UNITS; do
  f="$ASIP_UNIT_DIR/$u"
  [ -f "$f" ] && [ ! -L "$f" ] && [ ! -e "$f.asip-bak" ] || exit 141
  grep -qx "original:$u" "$f" || exit 142
done
grep -qx start "$ASIP_DIR/sctl.log" || exit 143
""")
    assert result.returncode == 0, result.stderr


def test_warp_unit_preflight_rejects_non_regular_backup_without_reading_it(tmp_path):
    result = _run_batch_case(tmp_path, r"""
f="$ASIP_UNIT_DIR/warp-wg-1.service"
mkfifo "$f.asip-bak"
_warp_mask_units --check && exit 150
_warp_restore_units && exit 151
[ -p "$f.asip-bak" ] || exit 152
grep -qx "original:warp-wg-1.service" "$f" || exit 153
[ -f "$ASIP_UNIT_DIR/warp-wg-2.service" ] || exit 154
[ ! -e "$ASIP_UNIT_DIR/warp-wg-2.service.asip-bak" ] || exit 155
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_rejects_symlinked_state_directory_before_selector(tmp_path):
    result = _run_batch_case(tmp_path, r"""
outside="$ASIP_DIR/outside"
mkdir -p "$outside"
ln -s "$outside" "$ASIP_DIR/.warp"
_singbox() { echo called > "$ASIP_DIR/selector-called"; return 0; }
_sctl() { echo called > "$ASIP_DIR/systemctl-called"; return 0; }
cmd_warp stop && exit 160
[ ! -e "$outside/warp-lifecycle.lock" ] || exit 161
[ ! -e "$ASIP_DIR/selector-called" ] || exit 162
[ ! -e "$ASIP_DIR/systemctl-called" ] || exit 163
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("link_type", ["symlink", "hardlink"])
def test_cmd_warp_rejects_linked_lifecycle_lock_without_touching_target(
    tmp_path, link_type
):
    link_command = (
        'ln -s "$external" "$ASIP_DIR/.warp/warp-lifecycle.lock"'
        if link_type == "symlink"
        else 'ln "$external" "$ASIP_DIR/.warp/warp-lifecycle.lock"'
    )
    body = rf"""
mkdir -p "$ASIP_DIR/.warp"
external="$ASIP_DIR/external-lock-target"
printf 'external lock target\n' > "$external"
chmod 644 "$external"
{link_command}
_singbox() {{ echo called > "$ASIP_DIR/selector-called"; return 0; }}
_sctl() {{ echo called > "$ASIP_DIR/systemctl-called"; return 0; }}
cmd_warp stop && exit 170
grep -qx 'external lock target' "$external" || exit 171
[ "$(stat -c %a "$external")" = 644 ] || exit 172
[ ! -e "$ASIP_DIR/selector-called" ] || exit 173
[ ! -e "$ASIP_DIR/systemctl-called" ] || exit 174
"""
    result = _run_batch_case(tmp_path, body)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("initial_mode", "expected_mode"), [
    ("755", "755"),
    ("777", "700"),
])
def test_cmd_warp_only_tightens_group_or_other_writable_state_dir(
    tmp_path, initial_mode, expected_mode
):
    body = rf"""
mkdir -p "$ASIP_DIR/.warp"
chmod {initial_mode} "$ASIP_DIR/.warp"
_cmd_warp_unlocked() {{ return 0; }}
cmd_warp stop || exit 180
[ "$(stat -c %a "$ASIP_DIR/.warp")" = {expected_mode} ] || exit 181
"""
    result = _run_batch_case(tmp_path, body)
    assert result.returncode == 0, result.stderr


def test_cmd_warp_rejects_fifo_lifecycle_lock_without_blocking(tmp_path):
    result = _run_batch_case(tmp_path, r"""
mkdir -p "$ASIP_DIR/.warp"
mkfifo "$ASIP_DIR/.warp/warp-lifecycle.lock"
_cmd_warp_unlocked() { echo called > "$ASIP_DIR/unlocked-called"; }
cmd_warp stop && exit 190
[ -p "$ASIP_DIR/.warp/warp-lifecycle.lock" ] || exit 191
[ ! -e "$ASIP_DIR/unlocked-called" ] || exit 192
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(
    not _locale_available("sv_SE.UTF-8"),
    reason="sv_SE.UTF-8 locale is not installed",
)
def test_cmd_warp_lock_file_type_check_is_locale_independent(tmp_path):
    result = _run_batch_case(tmp_path, r"""
mkdir -p "$ASIP_DIR/.warp"
: > "$ASIP_DIR/.warp/warp-lifecycle.lock"
LC_ALL=sv_SE.UTF-8
export LC_ALL
_cmd_warp_unlocked() { return 0; }
cmd_warp stop || exit 210
[ -f "$ASIP_DIR/.warp/warp-lifecycle.lock" ] || exit 211
""")
    assert result.returncode == 0, result.stderr


def test_cmd_warp_chmods_open_lock_inode_without_changing_safe_parent(
    tmp_path,
):
    result = _run_batch_case(tmp_path, r"""
mkdir -p "$ASIP_DIR/.warp"
chmod 755 "$ASIP_DIR/.warp"
: > "$ASIP_DIR/.warp/warp-lifecycle.lock"
chmod 666 "$ASIP_DIR/.warp/warp-lifecycle.lock"
_cmd_warp_unlocked() { return 0; }
cmd_warp stop || exit 200
[ "$(stat -c %a "$ASIP_DIR/.warp")" = 755 ] || exit 201
[ "$(stat -c %a "$ASIP_DIR/.warp/warp-lifecycle.lock")" = 600 ] || exit 202
""")
    assert result.returncode == 0, result.stderr
