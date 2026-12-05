# BASELINE_PROMPT — oahcom/auto-swicth-ip

- Repository: `oahcom/auto-swicth-ip`（仓库名保留历史拼写 `swicth`）
- Default / Active Branches: `origin/main`（默认主分支）；`9router-local` 生产检出 `stable/20261130`，`vm-43-ubuntu` 专用检出 `vm43/specialized-asip-20261201`
- Stack: Python 3 (`daemon.py`, `config.py`, `warp_wg.py`, `warp_blocks.py`, `deploy/render_h2_lines.py`) + sing-box (`:7890` / `:7891`, Clash API `:9090` / `:9091`) + pytest/unittest (`test_*.py`)
- Baseline Date: `2026-12-05`
- Authority Sources: `CLAUDE.md`, `docs/README.md`, `docs/established-facts.md`

## 1. 定位与边界

本仓库是面向 `opencode.ai` 免费层防 429/403 的出口 IP 自动切换与隧道编排系统（`asip`），通过 `daemon.py` 读取 9router SQLite 请求明细并经 Clash API 控制 sing-box 切换出口。

- 三层结构：`9router (:20127)` -> `sing-box (:7890/:7891)` -> `opencode-out`（直连 WARP / H2 / WG / 订阅 proxy 池四类出口）-> `opencode.ai`。
- 三个守护严格隔离职责，严禁混写：探测器（`daemon._start_warp_prober`）只判 IP 好坏；同块轮回（`daemon._node_rotation_pass`）只修线路绑定节点；换线（`daemon.reconnect_warp`）只切当前出口。
- 渠道模型（`warp_blocks.py`）：v4 合并为虚拟块 `ALL` 且必须排在清单最前，防止线路截断。

## 2. 分支与发布规则

- 主线为 `main`；本机与远端生产分支（`stable/20261130`、`vm43/specialized-asip-20261201`）按主机拓扑区分，合入或部署前必须先核对目标分支与主机差异。
- 无 GitHub Actions CI，所有改动必须在本地通过单测与语法/配置校验后再经确认推送或发布。
- 修改 sing-box 端口、认证或出站模板后，必须先重建配置并通过 `sing-box check`；通过 `sing-box check` 仅代表离线校验通过，不等于获得生产重启授权。因变更主动执行生产重启前，必须取得明确授权、核对目标主机/实例、评估在途 SSE 影响并准备回滚方案；未获授权时仅允许离线验证，禁止直接重启生产服务。
- 授权边界与优先级：`CLAUDE.md` 等权威文档中“必须重启才生效”仅说明配置生效机制，不构成生产重启授权，生产授权一律以本文件为准；上述授权前置仅约束人工/AI 主动变更重启，既有 watchdog 自动恢复仍按第 3 节独立条件运行，不得借此扩大人工重启权限。

## 3. 审查与验收红线

- 动代码前必读 `docs/established-facts.md`（既定事实），避免把既有设计决策（如早八点解封、v4 跨 colo 换节点、不启动 `warp-svc`）误判为 bug“修复”。
- 必跑本地校验：
  - `python3 -m py_compile daemon.py config.py warp_wg.py warp_blocks.py`
  - `python3 -m pytest test_warp_blocks.py -q`
  - `python3 test_node_rotation.py`
  - 涉及改动模块对应的 `test_*.py`（如 `test_daemon_unit.py`、`test_config_contract.py`、`test_asip_audit_doc_drift.py`、`test_429_cooldown.py`）。
- 安全红线（局域网入站 `:7891`）：认证文件 `~/.singbox_lan_auth`（`0600`）、route 第 0 条私网来源限制、主机防火墙三层缺一不可，必须 Fail-Closed；环回口 `:7890` 与局域网口 `:7891` 必须保持分离入站。
- 运行态约束：sing-box watchdog 连续 3 次探活失败才重启（避免单次抖动掐断在途 SSE）；`_RESTART_COUNT` 受 `_RESTART_LOCK` 保护。

## 4. 禁止事项

- 严禁在未阅读 `docs/established-facts.md` 的情况下改动解封时间、v4 换 colo 策略或启动 `warp-svc`。
- 严禁将 `.env`、`.extra_subscriptions`、`.bad_nodes.json`、`.monitor_state.json`、`~/.singbox_lan_auth` 等运行态/凭据文件提交入库。
- 严禁把 `:7890` 改为 `0.0.0.0` 或生成引用缺失 `mixed-lan` tag 的悬空路由规则。
- 严禁混用三个守护的职责边界或在未备份的情况下直接覆盖生产运行态配置。
