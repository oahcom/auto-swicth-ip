# BASELINE_PROMPT — oahcom/auto-swicth-ip

- Repository: `oahcom/auto-swicth-ip`（保留历史拼写 `swicth`）
- Branches: 默认主干 `origin/main`；`9router-local` 生产检出 `stable/20261130`；`vm-43-ubuntu` 检出 `vm43/specialized-asip-20261201`
- Stack: Python 3 (`daemon.py`, `config.py`, `warp_wg.py`, `warp_blocks.py`, `deploy/render_h2_lines.py`) + sing-box (`:7890`/`:7891`, Clash API `:9090`/`:9091`) + pytest/unittest (`test_*.py`)
- Baseline Date: `2026-12-05`
- Authority Sources: `CLAUDE.md`, `docs/README.md`, `docs/established-facts.md`

## 1. 定位与边界

- 面向 `opencode.ai` 免费层防 429/403 的出口 IP 自动切换与隧道编排系统（`asip`）：`daemon.py` 读 9router SQLite 请求明细，经 Clash API 控制 sing-box 切换出口。
- 链路：`9router (:20127)` -> `sing-box (:7890/:7891)` -> `opencode-out`（直连 WARP / H2 / WG / 订阅池）-> `opencode.ai`。
- 三守护严格解耦，严禁混写：探测器（`_start_warp_prober`）只判 IP 好坏；同块轮回（`_node_rotation_pass`）只修线路绑定节点；换线（`reconnect_warp`）只切当前出口。
- `warp_blocks.py`：v4 合并为虚拟块 `ALL` 且排在最前，防止线路截断。

## 2. 分支、发布与重启授权

- 主线 `main`；两台生产主机按分支区分，合入或部署前先核对目标分支与主机差异。
- 无 GitHub Actions CI，改动必须在本地通过单测与语法/配置校验后再经确认推送或发布。
- 改 sing-box 端口、认证或出站模板后，必须先重建配置并通过 `sing-box check`；`sing-box check` 仅代表离线校验通过，不构成生产重启授权。主动执行生产重启前，须取得明确授权、核对目标主机/实例、评估在途 SSE 影响并备好回滚方案；未获授权仅允许离线验证，严禁直接重启生产服务。
- 授权优先级：`CLAUDE.md` 中“必须重启才生效”仅说明生效机制，生产重启授权一律以本文件为准；该约束针对人工/AI 主动变更重启，既有 watchdog 自动恢复按第 3 节独立运行，不得借此扩大人工重启权限。

## 3. 审查与安全红线

- 改代码前必读 `docs/established-facts.md`，禁止把既有设计（早八点解封、v4 跨 colo 换节点、不启 `warp-svc`）误判为 bug。
- 必跑本地校验：`python3 -m py_compile daemon.py config.py warp_wg.py warp_blocks.py`、`python3 -m pytest test_warp_blocks.py -q`、`python3 test_node_rotation.py`，以及改动模块对应的测试（如 `test_daemon_unit.py`、`test_config_contract.py`、`test_asip_audit_doc_drift.py`、`test_429_cooldown.py`）。
- 局域网入站 `:7891` 三层 Fail-Closed 缺一不可：`~/.singbox_lan_auth`（`0600`）、route 第 0 条私网限制、主机防火墙；环回口 `:7890` 与 `:7891` 必须保持分离入站。
- watchdog 须连续 3 次探活失败才重启（防单次抖动掐断 SSE）；`_RESTART_COUNT` 受 `_RESTART_LOCK` 保护。

## 4. 禁止事项

- 未读 `docs/established-facts.md` 前严禁改动解封时间、v4 换 colo 策略或启动 `warp-svc`。
- 严禁提交 `.env`、`.extra_subscriptions`、`.bad_nodes.json`、`.monitor_state.json`、`~/.singbox_lan_auth` 等运行态/凭据文件。
- 严禁将 `:7890` 改为 `0.0.0.0` 或生成悬空 `mixed-lan` 路由；严禁混用三守护职责或未备份覆盖生产配置。
