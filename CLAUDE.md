# 项目文档

> **新接手先读 [docs/README.md](docs/README.md)（文档地图），
> 再读 [docs/established-facts.md](docs/established-facts.md)（既定事实）。**
>
> 后者列的全是"看起来像 bug、其实是设计"的决定 —— 早八点解封、v4 跨 colo
> 换节点、不启动 warp-svc 等等。动代码之前必须读完，否则会把既有决策当问题
> "修复"掉。本文档继续往下是完整架构与配置细节。

## 代理架构

```
Claude Code / AI Client
    ↓ HTTP/HTTPS
9router (custom-server.js, port 20127)
    ↓ 出站代理来自 settings 表：outboundProxyEnabled=1
    │ outboundProxyUrl=http://127.0.0.1:7890
    │ （旧实现靠 NODE_OPTIONS 注入 proxy-global.js 做 MITM；
    │   该文件已不存在，进程环境里也没有 NODE_OPTIONS）
    ↓
sing-box (mixed inbound :7890 环回 / :7891 局域网, Clash API :9090 Bearer auth)
    另有 asip-h2-singbox 承载 31 条 H2 线，Clash API :9091（daemon 换 H2 节点用）
    ├── route: domain_suffix ["opencode.ai"] → selector opencode-out
    │   → 50 条 WARP 线路（5 直连 + 19 H2 + 22 WG + 4 已停用）
    │      + proxy 池兜底，共 51 个 selector 成员
    └── final: proxy → 订阅池 selector（成员动态 = 订阅节点 + okz 沉睡池
        去重 − 实测判死；见既定事实第 29 条。2026-11-03 两台机器同时观测：
        远端 165 条、本地 25 条。**沉睡池是 okz 旧入口快照**，
        `dormant-outbounds.json` 65 条，手工固化，非自动生成）

daemon.py
    ← 读 9router SQLite requestDetails（只查 provider="opencode"）
    ← 或经 Clash API 切 selector（pool 节点轮换 / opencode-out 换线）
    → 403/429 各达阈值 1 后，还要连错 ≥3 条才换（consec_err 门控，采样/标脏之后）
    → 换线冷却 5s；整窗全为出口级错误（full_err）时绕过冷却
    → 主动轮换（池）：proactive_mode 二选一 —— requests 满 300 格 dsv4（当前）/ fixed 每 60s
    → 自适应策略：normal=延迟优先 / pressure=均匀分散
    → 节点健康检查：每 300s 并发测试（_health_pool, _DEAD_TTL_STAGES）
    → sing-box watchdog：探活连续 3 次失败才重启（`_probe_singbox_with_retry`，
      单次抖动不掐断在途 SSE）
    → 死节点导出：cleanup_dead_ttl() 写 _DEAD_NODES 到共享文件
    → 时间戳统一：_now_ts() int 秒
    → 订阅刷新：每 1h 后台执行，清理旧 node_info
    → 节点调用计数重置：每 20min（pressure 模式跳过）
    → 健康检查前从 Clash API 实时刷新节点列表，避免缓存陈旧
    → Sing-box watchdog：重启计数受 _RESTART_LOCK 保护
    → _RESTART_COUNT 受 _RESTART_LOCK 保护，防多线程竞争
    → 线程池优雅关闭：wait=True + 10s timeout
    → SQLite 连接优雅关闭：atexit 关闭 WAL checkpoint
```

## 局域网入站（:7891）

给同网段的手机/其他机器用的第二个 mixed 入站。**与环回口分成两个入站，而不是把一个口改成
`0.0.0.0`**：环回口服务 9router 与 daemon，它们不该被要求认证；局域网口必须认证。单个入站
无法按来源决定要不要认证。

```
127.0.0.1:7890  mixed-in   无认证   9router / daemon / 本机 curl
0.0.0.0:7891    mixed-lan  users    手机、其他机器（HTTP 407 → 需 Proxy-Authorization）
```

三层约束，缺一层都会变成开放中继：

| 层 | 实现 | 失效后果 |
|----|------|----------|
| 认证 | 入站 `users`（`~/.singbox_lan_auth`，`username:password`，600） | 任何拿到端口的人都能用 |
| 来源 | route 规则 **第 0 条** `logical and [inbound=mixed-lan, source_ip_cidr 私网 invert] → reject` | 可被公网拨入 |
| 主机 | Windows 防火墙 `RemoteAddress=LocalSubnet`（TCP 7891） | 网段外可达 |

**失败即关闭**：认证文件缺失/格式非法 ⇒ 不生成 `mixed-lan` 入站，且不生成引用该 tag 的
来源规则（悬空规则能过 `sing-box check`，是纯垃圾）。改端口/认证后必须重建配置**并重启
sing-box** —— 改文件不重载无效。

来源规则必须是 route 第一条：排在 `sniff`/`resolve` 之后，判据就不再是纯来源地址。
验证方法看**有没有 outbound 行**（不是看客户端收到什么）：被 reject 的连接日志里只有
`inbound/mixed[mixed-lan]`，没有任何 `outbound/...`；被放行的才有。

被拦时客户端看到的是 502 而非 403 —— sing-box 用连接关闭表达 reject，curl 报
`CONNECT tunnel failed, response 502`。排障别把它当上游故障。

```bash
# 局域网设备用法
http_proxy=http://lan:<password>@<主机IP>:7891 curl https://api.github.com/zen
```

9router（:20127）本来就在 `*:20127` 监听且按请求校验 API key，无需改代码；只需防火墙放行。

> **端口不是常量，`NINE_ROUTER_BASE` 必须按单元声明取。** 本机是
> `custom-server.js --port 20127`；远端那份单元写的是 `Environment=PORT=38731`
> （ExecStart 不带 `--port`）。两种写法都要认，取并集。
>
> 2026-11-03 实测踩坑：旧版 `remote-deploy.sh` 按「20127/20128 哪个端口有人应答」
> 探测，而 `127.0.0.1:20128` 跑的是 **`relay-guard/guard.mjs`** —— 它对 `/dashboard`
> 返回 307，探测就把 20128 当成 9router 写进 `.env`。后果是
> `check_9router_health()` 永远对着 relay-guard 返回健康，**9router 真死了这层
> 检查也不会说话**。远端该状态持续了整个部署周期，直到核对时才发现。
>
> 改完 `.env` 必须重启 daemon：`EnvironmentFile=` 只在进程启动时读一次。

## WARP 专用出口（opencode）

> **前提：WARP 出口 IP 池是全用户共享的。** 我们不用这些地址，它们照样会被别人
> 烧进 ban 位。池子健康度随时段变化 —— 08:00~16:00 相对好，傍晚恶化，深夜只剩
> 少数 IP 存活。**不要把"深夜换 IP 后很快又 429"误读成"换 IP 无效"**：那是在用
> 枯水期的水位论证河里没有水。详见 [docs/established-facts.md](docs/established-facts.md) 第 0 条。

```
9router → sing-box:7890 → route: domain_suffix ["opencode.ai"]
        → selector opencode-out（51 成员 = 50 条 WARP 线 + proxy）
              ├── 直连 WARP（5 条在跑）
              │     WARP-CF   :1080  WARP-CF-B :1081  WARP-CF-D :1083
              │     WARP-CF-E :1084  WARP-CF-F :1085      （D/E 是 v4 双保底）
              ├── H2  19 条  WARP-H2-<COLO>-N  :1180-1198  usque-h2-*.service
              ├── WG  22 条  WARP-WG-1..22     :1110-1131  warp-wg-*.service
              ├── 已停用 4 条 WARP-CF-C/G/H/I（仍在 members 里，见既定事实第 26 条）
              └── proxy       轮换池（隧道全不通时兜底）
        → opencode.ai
```

**每条 usque 隧道各自的 Cloudflare 设备凭据独立**（`.warp/usque{,2..24}/config.json`，600，gitignored；
2026-11-03 实测 24 个设备目录，其中 19 个被 H2 线借用，直连只占 5 个）。
2026-10-26 扩容：单元启动参数统一 `-6`（主机原生 v6 路由已就绪），仅留 D/E 两条 v4
保底（v6 路由整体故障时仍可换出口）。台账观测：24h 内出现过 4630 个不同 v6 出口 IP、
分布 ≥20 个 /48 网段——IPv6 池近似无上界，瓶颈在同时在线隧道数与本机 v6 路由，
不在池子容量。
隧道从 5 扩到 10 再到 20 的理由是「备线要跟上 IP 消耗」：24h 复用窗口下每条线用一次就脏，少数线不足以
在换线时总有新鲜出口。**新增隧道必须同时做三件事**，缺一就是「隧道起着但用不上」——
①建 systemd 单元并起进程；②`.warp/warp-outbound.json` 加条目（`make_config` 据此并入
sing-box）；③重新生成/补齐 `singbox-config.json` 并**重启 sing-box 进程**（改文件不重载无效）。

### 第七闸口（代理池兜底，slot-7）

六条常规闸口之外的第 7 台独立 sing-box 进程（端口 7897 / Clash 9097，配置
`singbox-config.json-slot7.json`）。它的「线」不是 WARP，而是**轮换池**：配置
渲染时 `opencode-out` 的 default 指到池 selector `proxy`（`parse_subscription
make_config(default_to_pool=True)`），且 daemon 永远不往它的 selector 里 PUT
WARP 线。**严格兜底**的两条硬保证：

1. **asip 侧**：`_pick_healthy_slot` 的常规候选循环天然跳过它（它的 warp
   selector 指向池，`_slot_current` 返回 `(None, None)`）；只有六个常规闸口
   全都选不出来时，才在候选集为空的分支里显式考虑它（`_proxy_gate_slot`，
   还要求 keeper 标的健康状态为 ok）。槽位路径上它出现在 `/rotate` 回包的
   `switch_to_url=http://127.0.0.1:7897`；主路径（无 egress_proxy_url）上
   等价动作是 `_fast_switch_to_proxy_gate`：主出口 `opencode-out` 翻到
   `proxy`（同一套落池记账，`_proxy_dwell_since` 起表，回切判据照常工作）。
2. **9router 侧**：常规轮询端口来自 `ASIP_LOCAL_PROXY_PORT`（默认
   `7890,7892-7896`，**不含 7897**）—— 正常流量永远轮不到它，只有 asip
   主动把流量指过去。9router 无需任何改动。

它报 429/403 的语义与常规闸口不同：「这个池节点被烧了」→ `_rotate_proxy_
gate_once` 在**它自己的 pool selector** 上换节点（`pick_next_node` 同一套
P2C+预检判据），绝不进 `_repair_slot` 换 WARP 线；若此刻有任何常规闸口恢复
健康，重试目标立刻指回常规闸口（池闸不占坑）。

**池内轮换的归属**：主循环的池轮换（`_rotate_pool_proactive` /
`_rotate_on_error_bg`）只翻**主进程**的 `proxy` selector，翻不到这台进程。
池闸自己的轮换由 `_proxy_gate_keeper`（`proxy-gate-keeper` 线程）负责：
每 `proxy_gate_check_sec`(60s) 刷健康结论（进程活着 + 当前节点未判死 +
`_proxy_pool_healthy_cached` 池采样）、死节点立刻换、在役（最近
`proxy_gate_serving_window_sec`(300s) 内被指为重试目标）时按
`proactive_rotate_sec` 节奏换，待命时不轮换（省节点配额）。开关
`singbox.proxy_gate`（默认开）与 `warp.proxy_fallback_enabled`（关则池闸
同步关闭）。

配置渲染随订阅刷新成组进行（`_config_set_pairs` 覆盖 slot-7 草稿与
promote）；首次上线后下一轮小时刷新会自动落盘 slot-7 配置并拉起进程
（热重载对不存在进程必然失败 → 回退整组重启，正好把它带起来）。

**配置漂移自愈（`slot_drift_heal`，默认开）**：sing-box 的
`PUT /configs?force=true` 热重载**不会重建 outbound**——磁盘配置更新后
进程里的 selector 成员仍是旧的，新线 PUT 只拿 400 not found（2026-11-13
实测：磁盘 147 / 运行时 108，10 条新鲜 OK 线塞不进）。**成员变更必须整
进程重启**。自愈两层：方一 `_reload_config_set` 热载后逐槽校验
`_slot_members_drift`（只认台账里的真实 WARP 线，休眠 tag 不算），漂移槽
滚动 `_restart_slot_process`（serving/repairing 只告警不重启）；方二
`_slot_drift_maybe_heal` 挂在补闸 keeper——补闸连续被挡 ≥3min 且台账有
OK 候选才触发，冷却 15min、失败退避 15→30→60min。判据读不到 API 时返回
None（无法判定），绝不误重启；统计在 `/debug/state` 的 `config_drift`。

**日志与命令（`asip gate`）**：池闸日志有**独立账本 `gate.log`**（项目根目录，
5MB×5 轮转、0600），由 `daemon.py` 的 `_GateLineFilter` 按 `_GATE_LOG_RE`
从 `log()` 分流；`daemon.log` 默认**不再收池闸行**（`slot-7 报 429` 实测约
50 行/min，会把换线告警冲走），`stdout`/journal 仍全量。
`ASIP_GATE_LOG_FILE` 可改路径，`ASIP_GATE_LOG_MIRROR=1` 恢复双写到主日志。
证据仍分散在三处，只看一处会误判 —— `gate.log`（选它 / 报障 / 池内轮换：
`第七闸口`、`秒切兜底`、`slot-7`）、9router journal（`[ASIP] rotate ...
to=slot-7 ... to_url=…:7897` 与 `[EGRESS] retry ... accounted on …:7897`；
**asip 回了 `to=slot-7` 不等于请求真重放**）、`/slots`（健康 / 当前池节点 /
常规闸口还剩几个可选）。

| 命令 | 用途 |
|---|---|
| `asip gate` / `asip gate st [N]` | 状态快照 + 两侧最近日志（默认 12 行），含近 1h 池内轮换 / 秒切兜底 / 指向池闸次数 |
| `asip gate log [N]` | 跟随 `gate.log`（默认回看 200 行，Ctrl-C 退出） |
| `asip gate events [N]` | 只看守护 / 秒切 / 池内轮换事件，滤掉高频 `slot-7 报 429`（实测约 50 行/min） |
| `asip gate 9r [N]` / `asip gate 9r -f` | 9router 侧切线与重放日志（默认 30 行；`-f` 跟随） |

别名 `asip slot7` / `asip g7`；`ASIP_ROUTER_SERVICE` 可覆盖 9router 单元名（默认
`9router.service`），`ASIP_GATE_LOG` 可覆盖独立日志路径（由 `asip-cli-conf.sh`
写入设置；文件未生成时自动回退 `daemon.log`）。全部只读，端口从 `/slots` 读，
脚本不写死站点值。等价手工查法：`tail -F gate.log`、
`journalctl -u auto-switch-ip.service --since "30 min ago" | grep -E '第七闸口|秒切兜底|slot-7'`、
`journalctl -u 9router.service --since "30 min ago" | grep -E 'to=slot-7|7897'`、
`curl --unix-socket run/rotate.sock -H "X-Asip-Token: $(cat run/api-token)" http://localhost/slots`。


- 触发（两类出口级拦截，阈值不同，外加连错门控）：
  - `abuse403` ≥ `warp.block_threshold`（默认 1）—— IP 信誉拦截，出现即说明当前出口已被标记。
  - `rate429` ≥ `warp.rate429_threshold`（默认 **1**）—— **免费层按 IP 的配额限流**，同样换出口即拿到新配额。
    两者都是 1：任何一条出口级拦截出现即进入换线判定。曾把 429 设为 5（担心频繁重启），
    但实测 22:35~22:38 风暴期每多等一条就是继续失败，而换线冷却只有 5s。
  - **连错门控：`consec_err` ≥ 3 才真正换线**（窗口内从最新一条往前数连续**出口级**失败，
    停在第一条成功处）。最近两条请求都报错仍不换，第三条连错才换 —— 用户规则
    「刚切线的 10 秒内允许出现 2 次报错而不切线」。门控放在**采样/标脏之后**：
    连错 1~2 条时出口已收到 403，仍要标脏 IP、记周期样本，只是暂不换线。
  - **窗口至少 3 条**：`count_warp_blocked_since` 取 `max(RECENT_WINDOW, 3)`。config 的
    `recent_window` 是 2（策略侧口径），2 条窗口下连错数最多数到 2，门控恒不成立，
    `full_err`（整窗全错）成了唯一放行条件 —— 两条错误就能切走干净出口。
  - **只认出口级错误**：`abusive traffic`（403 信誉）/ `Rate limit exceeded`（429 配额）。
    上游 402「Endpoint is unavailable」与「maximum context length」记入 `other_err`：
    不计错误、不累加连错、**也不截断**连错（夹在两条 429 中间的 402 不能让两侧断开），
    且整窗只有 other 错误时不构成 `full_err`。判据：换出口解不了这两类，切走纯属白切。
  - 同一 2000 条真实窗口回放：会换线的评估点 **25% → 13%**。拆开看，改分类贡献
    25%→19%，抬窗口贡献 25%→20%（两处独立生效）。
  - 实测 16:24 切 WARP 成员后成功率 3.5% → 9.3%（90s 窗口），429 换线确有效。
  - 两类同时达阈值只换一次线，理由串成 `"abuse403 ×N + rate429 ×M"`。
- **判定不受节点切换时间戳约束**：主循环的主动轮换（每 60s）会刷新 `_last_successful_switch_ts`，若拿它当窗口起点，爆发期间 403 会被整段吞掉（实测 15:47~15:52 共 252 条 403 零换线）。
- **旧路径换线前校验目标出口 IP（新探测器路径不重启目标线，靠 120s 内模型 OK 兜底）**：
  `_WARP_IP_USED` 记录每个出口 IP 最后一次使用时间，窗口
  `ip_reuse_guard_sec`（默认 **86400s = 24h**，`blocked_ttl_sec` 同步）内用过的地址必须先重启目标隧道换会话 IP 再切 ——
  否则等于从一个被限流的出口切到另一个同样被限流的出口，白换一次（实测 16:53:59
  WARP-CF-B 刷出 `19c0:10::3ff:6d`，16:59:27 又切回同一地址，随之 429 爆发）。
  刷新后仍是旧地址就跳过该备线；**已被 403/429 标记的备线不跳过** —— IP 只有重启
  隧道才会换，跳过等于让它永远停在脏地址上。换线时对脏备线直接刷新拿新会话 IP，
  刷不出才按休息时间兜底（见下方「主动轮换」的兜底一条）。
  24h 依据：用户要求「至少要收集 1 天内使用过的 IP，用过的尽量不要用」。实测出口 IP
  可用周期极短（见下方周期采集），几十分钟内切回几乎必然再 403 —— 旧 3600s 窗口下
  25.2 / 28.3 / 49.1 分钟的复用间隔都真的发生过，而 8~11 分钟复用的那些几乎立刻爆发
  （18:58:05 用过的 `2a09:bac5:1efb:281e::3ff:42` 在 10.6 分钟后被原样切回，53 秒后爆发）。
  记录落盘 `.warp_ip_used.json`，跨重启保留。
- 动作（2026-10-26 起）：`warp-prober` 是唯一探测器，持续把每条线的
  `last_ok_ts/last_ok_ip` 写进 per-line 状态表；`reconnect_warp` **只读表**。
  120s 内 OK 的线直接 `PUT /proxies/opencode-out` 切过去；没有新鲜 OK 就先 `notify_all()`
  催醒探测器、再在条件变量上等 `switch_wait_sec`(3s)，**但实际封顶在 1.2s**
（`daemon.py` 的 `_SWITCH_WAIT_CAP_SEC`）——调用方 9router 的 `ASIP_TIMEOUT_MS=2000`，等满 3s 的每一步
都在客户端挂断之后（实测 1521 次可配对的等待里 1042 次走满 3s）。超时本次放弃，不现场探测、不盲切、
  不原地重连、不落 proxy。旧实现只等不催（20s）：实测 74 次换线里 73 次等满 20s 照样
  放弃，空转 24.7 分钟 —— 等待期间没有任何人能让「新鲜度」变好，所以必须催。
  换线路径不再重启目标线；重启只由探测器在**确定失败**时触发。
- 确定失败才重启：`quota/flagged/unreachable/err` 且非整批 `unreachable`（整批视为
  探测通道失明）才走 `_warp_line_restart`。active 线永不重启，只换线。重启入口有
  per-line 锁、5s 冷却、`2/5/10/20/60s` 指数退避（上限 120s）、每小时 20 次上限
  （`restart_hist` 滑动窗口，**计数落在 `systemctl` 调用之前**：失败的重启同样掐断过
  在途连接、同样烧掉一格，只统计成功会让「重启后未就绪」这条路径绕过上限）。
  达上限只停重启、不停探测 —— 压的是有副作用的决策，不是观测。
  实测无上限时单线 76 次/h。
  重启成功只把 IP 写回表，等 5s 后的模型层探测给出 OK 才算新鲜。
- 状态表落盘 `.warp_line_state.json`（`WARP_LINE_STATE_FILE_PATH` 可覆盖），启动加载
  并丢弃过期 OK。`prober_enabled=false` 才回滚到旧 `_start_line_workers` /
  `_start_dirty_line_janitor` 路径。
- 2026-10-26 起**不再落轮换池 `proxy`**（`warp.proxy_fallback_enabled=false`）：
  池内 anytls 节点全部 connection reset，落池等于断流（02:57 实测落池后 egress_log
  停在 `pq.aws67.yydjc.top:443-vl`）。新换线路径根本不会走到落池；旧路径保留仅作回滚。
- **主动轮换两种判据，`proactive_mode` 二选一（互斥，只有一个生效）**：`requests`（**当前生效**，
  当前出口上**成功的 dsv4 调用**累计满 `proactive_after_dsv4_ok`=300 格）与 `fixed`
  （每 `proactive_fixed_sec`=60s）。配置只能是 `fixed`/`requests`；导入时会校验，
  其他值（含遗留的 `lifetime`）直接 `SystemExit` 退出，不再静默回退。
  互斥由分支末的 `return` 保证：两个判据叠加时，fixed 到点那次换线会把 requests 的配额
  计数一起清零，150 格永远跑不到（回归用例 `test_proactive_modes_are_mutually_exclusive`）。
  - **WHY 不用时间轴**：实测按 60s 切走的 204 个主动段，到点时已用掉 dsv4 中位
    **113.5** / p90 175 —— 60s 上限本身就在扔还没用完的配额（右删失下界，真实容量
    至少这么多）。而 429 段存活中位仅 6s。两个分布都不随时钟走，任何固定周期都只能
    在「切早了浪费地址」与「切晚了吃 429」之间瞎猜。
  - **WHY 数成功而不是数请求**：配额按成功的 dsv4 调用扣。按请求条数会把被 429 拒掉
    的请求也算成消耗，风暴里反而切得更勤 —— 那正是最该留在原线路的时候。
  - **150 的实际效果（直连实测，不是回放估算）**：2026-10-22 12:23~12:33 的 5 段里，
    3 段跑满（138s/150 格、167s/151 格、116s/151 格，均由本判据主动换线），1 段在
    86 格时撞 `rate429 ×3` 由错误判据接管，1 段进行中。跑满时每段约 2~2.8 分钟。
    本模式因此确实按配额触发（非旧注释的「多数时段不触发」），效果是把健康段拉到
    约 2 分钟；快限流的段仍由 429 兜底。拒绝旧数据：早先「T=150 仅 3% 段可达」的
    回放取自 fixed 模式，205 段中位段长 61s，150 格来不及跑就被切走 —— 那是右删失，
    不是地址容量。若 429 占比上升，把 `proactive_after_dsv4_ok` 调小即可。
  - **日志按当前判据打，不按旧口径**：健康摘要每 10s 一条，`轮换=` 字段显示当前
    判据与进度（`requests 137/150格` 或 `fixed 57/57s`）；触发换线那一行写
    `主动轮换 已用配额 N 格 dsv4 ≥ 150`，fixed 则写 `主动轮换 固定 57s ≥ 57s（60s −
    提前量 3s）`。**比较的是减掉提前量后的门槛**，早期版本写成 `57s ≥ 60s`，字面上
    57 不小于 60，读日志的人无法判断为何触发。
  - **配置缺键在导入时炸**：`config.py` 末尾校验 `proactive_mode` 取值与
    `requests` 模式必须的 `proactive_quota_model`。`count_dsv4_ok_since` 只吞
    `sqlite3.Error`；早期版本吞 `Exception`，把缺键的 KeyError 一起变成「0 格」——
    requests 判据静默永不触发，日志里只有一行统计失败，看起来和查库失败无异。
  - **必须绕开 `cooldown_ok_sec`(5s)**：换线本身带 1~2s 断流；绕过条件
    `_last_warp_reconnect_ts <= _last_warp_switch_ok_ts`，即只绕「成功换线后」的冷却；
    上次换线失败时 `_warp_cooldown_until` 是 `cooldown_fail_sec`(3s)，那是防隧道
    雷暴的，不绕。并发始终由 `_WARP_LOCK` 保证。

- **429 文案换过版本，分类器必须同时认两版 (T-197)**：免费层现版文案是
  `Free usage limit reached. Subscribe to OpenCode Go...`（type 仍
  `FreeUsageLimitError`），旧版是 `Rate limit exceeded`。只认旧文案时实测最近
  2000 条错误里 1751 条 429 全被判成「非出口级错误」→ `consec_err` 恒 0 →
  **87% 错误率下也永不换线**（生产宕机 2026-10-22 13:45，daemon 重启后落到
  proxy 池不自救）。两个文案都留，`_classify_egress_error` 是所有换线判据的
  唯一入口。
- **选线必须按出口 IP 去重，且不得等于当前出口 (T-198 / T-208)**：重连竞态会让
  两条隧道指向同一会话 IP，两条都进候选池等于「换了隧道但 IP 没变」当换线 ——
  切过去照样 429。`_exclude_active_ip()` 在 `reconnect_warp` 里所有候选来源
  （缓存快速路径、并发探测、同步刷新）汇合之后统一执行：滤掉等于 `old_ip` 的
  和互相重复的，全被滤空时退回原列表（宁可换到旧地址，也不能因此落轮换池，
  池有 3h 冷却）。**放在汇合点而非各分支里**：同步刷新分支会往 `probes` 追加
  条目，early 位置上的去重会被它绕过。
  实测依据：2026-10-22 08:03~17:59 共 817 次换线里 **111 次（13.7%）新出口 ==
  旧出口**，全部由 rate429 触发 —— 每一笔都白重启了一条隧道。当时 20 条隧道
  活探 19 条（1 条瞬时探测失败），IP 全不相同。
- **启动时由探测器接管，不再同步校验出口 (T-199 / 2026-10-26)**：sing-box 重启后
  selector 复位到配置 default（主隧道 WARP-CF），它可能正处 429 惩罚期或被模型层
  判 quota。`prober_enabled=true` 时 `main()` 启动探测器后直接进主循环，由首轮探测
  决定是否换线；`_validate_startup_egress()` 只在 `prober_enabled=false` 的旧路径执行。
  换线是异步线程，校验后不得复探 `active_warp_tag()` —— 读到的是旧线，白等 20s
  还会把低质 IP 写回去。
- **刷新路径的「探测失败」必须复探一次 (T-200)**：短预算（`refresh_probe_timeout_sec`=7s）
  的本意是「刚重启的隧道要么立刻通、要么没起来」，但漏了**首探冷**：实测
  `usque-warp-20` 重启后端口 0.12s 就绪，7s 预算首探 7.01s 到点 rc=28，紧接着同预算
  的探测 1.68s 就返回。旧实现只探一次，这种隧道被记成失败 → 重启同一条线 → 还是冷的
  → 循环：实测 14:58 单分钟 60 次 `systemd Started`；「刷新 #3 失败 → 同线再重启」
  实测 135 次，间隔 65s 的最多（38 次）—— 正是 3 次重启 + 2/5/10 退避的固定节奏。
  全库共 748 条「出口探测失败」。
  `_probe_refresh_egress()` 先短探、失败再用 `ready_timeout_sec` 复探一次；仍失败才是
  真不通。刷新与原地重连两条路径都必须走它，不要再直接调 `warp_egress_ip`。
- **分级选线：四档 + /64 静置 + 冷却线垫底 (T-164~T-166 / T-171 / T-209)**：
  `_warp_ip_rank(ip, now, window)` 返回 `(档位, 段是否刚用过, 排序值)`，调用方用
  `min()` 取最优：
  - **档 0 — 从未出现在台账里**：必然没被 opencode 见过，优先级最高。单列成档
    是因为「从没用过」与「用过但已久」在 `_warp_ip_last_ts` 上都可能返回很小的值，
    混在一起排序会让刚清理掉的旧地址冒充新地址。
  - **档 1 — 探针刚验过 OK**（`probe_ok_ts`）：探测器每条线都在跑，这是唯一
    **此刻**级别的正面证据。**档内越新越优先**（排序值取正，调用方用 `min()`）：
    刚刷出来的 OK 说明这个地址这一刻还没被烧，压着它只是等它过期。
  - **档 2 — 次级优质**：有过成功流量（`last_ok_ts`），且已过对应惩罚期
    （403 6h / 429 24h）。**过了惩罚期不是废址，可以复用** —— 实测「上一次记录是
    已标记」之后再次出现的 6421 次里，96.5% 本次未被标记，只有 3.5% 又被标记。
    档内同样越新越优先。没有新鲜探针结论时，它仍是有过真实成功的那一批。
  - **档 3 — 出现过但从没成功过**：切上去就报错那批（实测 350 条记录里 97 条），
    排在最后，仅作兜底。
  - **档 1 与档 2 的先后在 2026-11-05 按主人要求对调过**：原先「撑过生产」优先，
    但 `last_ok_ts` 只由当前出口挣得、每次重启清零，它奖励的是「一直没被换下」。
    后果是 H2 这类反复重启的线永远进不了档 1，13:00 一小时 34 次换线零选中
    （详见 `docs/analysis-20261105-h2-selection-bias.md`）。
  - **中间位 `/64` 静置**（`_warp_prefix_rest`）：opencode 免费额度按出口段计，
    新 /128 落在刚用过的 /64 里首条请求照样 429。静置 < `prefix_rest_sec`(300s) 的
    段在同档内排后。**跨档不参与比较** —— 档位仍是主判据。
  - **冷却中的线排最后**：选到它 `_refresh_idle_warp` 会直接返回 None，白白把这次
    换线推进落池；兜底分支用 `max(probes, key=lambda p: (_standby_cooldown_left(...) <= 0, ...))`
    把冷却线压到末尾，而不是优先挑它。
  - **模型模式下只有「否决」不生效，「排序」照旧**：`_ip_history_is_truth()` 为假时
    `_ip_disqualified` 恒 False —— 一条线能不能用只认此刻的模型层实测结果，历史
    不否决任何候选。但实测通过的候选仍走 `min(usable, key=lambda p: _warp_ip_rank(...))`，
    四档与 /64 静置继续决定**先选谁**。别据此删掉 `_warp_ip_rank`：它管排序，不管准入。
    历史为什么不当否决项：429 按出口段计、恢复期几小时，启发式经常与事实不一致。
    见 `_ip_history_is_truth` 的 docstring。
  - **探测通道失明时自动退回历史判据**（`_warp_probe_blind`）：一整批探测**全部**
    `unreachable` 时宣布失明 120s，期间 `_ip_history_is_truth()` 反过来返回真，
    四档排序与复用窗口重新生效，也不再发探测（`_warp_model_usable` 直接返回 True）。
    判据必须是「整批」：单条 `unreachable` 是该出口的真实瞬态（TTL 2min 已按此设），
    只有同一批同时全灭才可能是探测通道自己的问题。实测 16:50:18 一批 17 条同一秒
    全灭，重启换 IP 后 16:50:50~52 全部 OK —— 那 17 次重启和配额全是白烧的。
    「测得出来就不猜」的前提是探测器还看得见；它瞎了的时候，用它的结论去否定
    被观测对象，等于拿观测者的故障给线路定罪。
  - **模型模式旁路的只是「复用窗口」，惩罚期照旧排除**（`_ip_disqualified`）：
    `_warp_ip_is_blocked` 在两个模式下都是硬否决 —— 那是「这个地址确实被拦过」的
    确定事实。旁路它等于让脏 IP 设计在模型模式下整体失效：实测 7 个烧毁段里
    648 个 /128 被逐个探测、608 个（94%）判 quota，全是本该在探测前就挡住的。
  - **惩罚期排除必须发生在探测之前，探测之后的观测不再被旧台账复查 (T-222)**：
    两处调用点语义不同 —— `reconnect_warp` 的探测循环里查（挡在烧配额之前，两模式
    都生效，**不要**再挂 `_ip_history_is_truth()` 前置），而选线末尾的 `usable`
    在模型模式下**不再**用 `_ip_disqualified` 过滤 —— 那里的 `probes` 已经是刚实测
    通过的候选，再拿旧台账复查就是用上一段的标记推翻本刻的观测：实测 OK 的地址被
    丢、`probes` 清空、走兜底分支落轮换池（3h 冷却）。原模式照旧按历史过滤。
  - **测试必须隔离落池时刻文件**（`WARP_PROXY_FALLBACK_FILE_PATH`）：`_fallback_to_proxy`
    会把「刚落池」写盘，未隔离时任何走到该分支的用例都会把状态写进生产仓库目录，
    于是**下一次**运行的结论由上一次运行的残留决定（实测同一目录连跑两次：17.02s
    失败 / 0.06s 通过，第二次是靠 3h 冷却走盲切分支才「通过」的假象）。fixture 里
    还要重置 `_last_proxy_fallback_ts` / `_proxy_fallback_ts_loaded` —— 它们是
    进程级全局，只读一次。
  - **模型层判 quota/flagged 必须落进 blocked 台账**（`_MODEL_VERDICT_BLOCK_KIND`）：
    `quota` 就是生产侧的 `rate429`（同一个 FreeUsageLimitError），`flagged` 就是
    `abuse403`（abusive traffic），只是观测来源从生产流量换成了主动探测。只记探测
    缓存的话，那格配额烧完就什么都不剩，下一条线拿到同段新 /128 照样重探一遍。
    记账时传 `forget_probe=False`：同一次观测的产物不该被自己清掉，否则下次调用
    重探一遍、再烧一格（实测同一地址连探两次）。
- **错误触发的换线与主动轮换不得交错**：任一条错误路径换线生效后，主动轮换的计时起点
    都要重置（`_last_warp_switch_ok_ts`）。旧实现只更新 `reconnect_warp` 的切 WARP 路径，
    `_fallback_to_proxy`（落池）与 `_restart_warp_inplace`（原地重连）都不更新 —— 刚落池
    或刚原地重连，主动轮换仍按上一段的已服务时长算账，立刻再切一次（实测 00:12:00 落池，
    22s 后就报「27s≥27s」）。现在三条生效路径都重置，主动轮换必须重新等满一个周期。
  - **被移除的 `lifetime` 模式**：按「实测 IP 可用寿命」裁切点。它的病不在采样
    （v1.14 曾被冷却期截断样本，f68ab66 已修），而在被测量本身：段跨度跟的是
    **请求间隔**（首条成功→末条成功，中位 3.8s），而请求本身 p50 6.5s —— 生效值恒被
    60s 地板顶住，等于一个测不准的固定 60s。
  - **采样必须先于冷却判断**：`maybe_reconnect_warp` 里「标记当前出口 IP + 记周期样本」
    移到 `now < _warp_cooldown_until` 之前。放后面会让冷却期内被烧的 IP 既不标脏
    （下次换线又当干净地址选回来）、也采不到样本。每段只采一次，判据是本段起点之后
    是否已有 `ended_at >= _last_warp_switch_ok_ts` 的样本，不另设标志位。
  - **样本存 `_WARP_IP_CYCLES` 并落盘**：`.warp_ip_cycles.json`（`WARP_IP_CYCLES_FILE_PATH` 可覆盖，
    测试隔离），样本 `{ip, cycle, span, ended_at, ok, blocked}` —— 一次 cycle =「某 IP 成为出口 → 该 IP
    首次出现 403/429」，只保留 24h。周期重算已随 `lifetime` 移除；这份台账现在只用于
    离线诊断与 `sampled` 去重，**不要拿它估单 IP 容量**：它只记错误终止的段，主动轮换
    不留样本（见下方「单次出口 IP 的可请求数」）。
  - **`ok`/`blocked` 是整段累计**（`count_segment_requests`，无窗口上限），不是滑动窗口里的条数。
    窗口 2 条时 `ok` 恒 0/1，实测 4058 条样本 82% 被记成 `ok=0`，「服务过 40 条」被误判成
    「一条没服务过」，段内承载量被系统性记成 0。
  - **重启后段起点从 IP 记录恢复**：`_last_warp_switch_ok_ts` 重启即归零，若拿 0 当窗口起点，
    `count_dsv4_ok_since` 会把重启前已经用掉的那一段配额整段算进来（实测重启 70 秒后就报
    「已服务 63 条」并换线）。改用当前出口 IP 在 `.warp_ip_used.json` 里的使用时刻恢复。
  - **兜底**：只有当所有备线都刷新不出 24h 窗口外的新 IP 时，才按「最久没用过」
    （`now - 上次使用时刻`）从长到短选，切前仍先刷新会话。正常路径永远优先「窗口外的
    新鲜 IP」。WHY 不用「平均休息时间」当判据：实测休息时长与存活无关甚至反向
    （休息 <15min 复用的存活中位 153s，>60min 反而 23s），拿它排序只会更频繁地复用
    同几个地址；日志里早年的「样本平均休息时长」输出也已随该假设一并删除。
- 冷却：`cooldown_ok_sec` 固定 5s，**不随连续失败放大**。WHY：2^n 退避曾在风暴期锁死到
  600s —— 实测 17:02~17:09 九分钟零换线、1752 条请求全废。换线只要目标出口 IP 新鲜
  就值得做，拉长冷却只会让错误持续积累。5s 的依据：新出口首条错误延迟 p25=0.7s /
  p50=1.6s / p75=4.5s，1s 冷却会让 40% 的「刚换就错」冷却后立刻再触发（日志里的
  锯齿来源），5s 覆盖 79%。**例外**：整窗全为出口级错误（`full_err`）时绕过冷却立刻换。
- **落池已禁用（2026-10-26，`warp.proxy_fallback_enabled=false`）**：以下冷却/回切
  逻辑仅在开关为 `true` 时生效。禁用原因：池内节点全挂，落池=断流；WARP 全不可用时
  改原地重连。恢复方式：`warp.proxy_fallback_enabled: true`。
- **落池冷却 `proxy_fallback_cooldown_sec`（默认 3h）**：切到轮换池 `proxy` 后，
  3 小时内即使隧道全挂也不再落池。WHY：proxy 是共享机场池（成员数随订阅和
  实测判死动态变化），落池意味着把流量
  交给成功率 3~5% 的兜底资源（INC-002 的失败模式），而 WARP 换一条线只要一次 PUT。
  冷却期内改为**盲切另一条 WARP 成员**（依次试 `_port_open` 通且 ≠ 当前出口的成员，
  不探 IP 新鲜度 —— 备选是让流量停在正在被拦的出口上，盲切至少换一次会话机会；
  天花板：可能落到已烧的 IP，由下一次 403 触发错误换线兜住）。全部失败才退回原地重连。
  冷却计数只在**真正落池**时更新，冷却期内的盲切不计入 —— 否则一次盲切就把 3h 窗口
  往后推，等于永远不落池。落池时刻落盘 `.warp_proxy_fallback.json` 跨重启保留。
- 换线动作本身失败（两条线都不通）：`cooldown_fail_sec` 3s 后重试（60s 会让一次失败后整分钟停在坏出口）。
- 换线后 `refresh_delay_sec`（20s）刷新被换下的闲置线；刷新前最多等 `idle_wait_sec`
  （90s）让该线闲下来，等不到则**补刷重试**直到 `ip_refresh_retry_sec`（600s）用完。
  WHY 必须补刷：单次超时就放弃会让这条线永远停在旧地址上 —— 实测 WARP-CF-C 被
  换下 8 次仅刷 2 次，13 次换线里 7 次切回同一个 10 分钟前的地址。
- **补刷并发没有全池上限（T-223）**：46 条在线线路互不依赖，`systemctl restart` 各自
  独立，排队换不来任何东西 —— 刷不完的脏线留在池里冒充候选，换线选中它还得当场
  同步刷新，代价更大。唯一互斥的是**同一条线**（`_acquire_refresh_slot` 只认 tag），
  当前出口本身从不被刷。原来的 `refresh_concurrency` 上限已整项删除。
  WHY 必须删而不只是设大：它默认值就等于成员数所以平时不生效；一旦生效，日志里
  报的「N 条在重启」是**上限常量**不是实际集合大小 —— 实测 134 次「名额已满」中
  **128 次（95.5%）是同一个 tag 自己撞自己**，读日志完全分不清「被别的线挤掉」和
  「这条线正在刷」。
  补刷在重启**之前**先查这条线是否已被切成当前出口（换线线程的快照早于本次调度，
  等空闲的这 90s 内它也可能被切成出口）：是则放弃，留给下次被换下时重新调度 ——
  重启会掐断它正在服务的在途连接（upstream connection lost）。判据必须落在重启前，
  放在本轮开头挡不住「等待期间才变成出口」那一段。
  「闲」的判据是**两条或**（`warp_line_busy`），不是连接数：①字节增量（活跃线上
  恒有 7~10 条连接且从不归零，实测单条存活 936s，按连接数等必然超时）；②线上有
  年龄在 `_FIRST_BYTE_WAIT_MAX_SEC`(120s) 内的连接 —— 判据 ② 不可省：流式响应会
  长时间零字节，12:22 实测被重启掐断的 4 条连接各收 ~1MB、年龄 94~116s，只看字节
  增量判闲后重启，客户端收到 upstream connection lost。上限 120s 同样不可省：
  9router 复用连接，实测活跃线上有年龄中位 476s 的长期连接，按连接数判忙会让
  这些线永远刷不到新鲜 IP。
  观察窗分三档（**必须显式传，不能吃默认值**）：后台补刷/脏线守护用
  `busy_window_sec`(12s)，覆盖 SSE token 静默 p90=9.1s / max=10.1s；被切下的主
  渠道排空用 `_DRAIN_BUSY_WINDOW_SEC`(30s)，覆盖静默分布 max=16.1s 并留一倍余量
  （候选线的重启不需要窗口 —— 它不在服务流量，等端口就绪即可）；错误换线路径用
  `_ERROR_PATH_BUSY_WINDOW_SEC`(2s) —— 那条路径每多等一秒，坏出口就多服务一秒失败
  请求，按候选逐条 12s 时最坏 ~120s 才切走。
  **零连接直接判闲，不付观察窗**：一条连接都没有的线不可能被重启掐断。实测 20 条线
  常驻仅 4 条挂连接（某一条就占 11 条），16 条是空壳 —— 不短路的话 88% 的探测都在
  空壳线上白等 12s，把 5s 一轮的守护拖成 60s+ 一轮，而出口 IP 存活中位只有 12.5s。
- **备线是否可重启看连接，不看时间**（`_standby_defer_reason`）：`standby_cooldown_sec`
  (120s) 只是**下限**，且仅在线上还有连接时生效。固定时间两头都错：10s 就排空的线要
  白等 110s；实测 WARP-CF-J 上有 378s 的连接仍在传数据（+259KB/12s），到点重启照样
  掐断。所以放行条件是「冷却已过 **且** 连接判据说不忙」，零连接时冷却直接跳过。
- **备线预热按 24h 流量门控**：每 `prewarm_sec`(120s) 把所有低质备线**全部**排进补刷队列，
  仅当最近 **24 小时**内有 opencode 请求时才做（旧窗口 10 分钟，冷启动/低峰期永不预热）。
  窗口与 `ip_reuse_guard_sec` 对齐：预热要解决的问题是「24h 内用过的 IP 全不算新鲜」，
  判断有没有人在用也该看同一量级。旧实现每轮只取一条最久没被选中的，实测全库只预热过
  11 次且集中在两三条线上。
- **任一隧道疑似脏 IP 就重连，直到换出优质 IP**：低质判据统一为一句
  `_warp_ip_needs_refresh()`：仍在 403/429 惩罚期，或出现过却从未成功服务过（档位 2）；
  全新地址不算低质（否则刚刷出的线被反复重启）。预热、补刷、脏线守护三处同源 ——
  旧实现三处口径各异：预热看 `bool(ip)`、补刷见 IP 就返 ok（实测 239 次 ok 全是空转）、
  脏线守护用的 `_ip_disqualified` 在模型模式恒 False。换线成功时立即把剩余脏备线排进
  补刷队列；巡检在落到 proxy 池期间同样运行，否则池本身也是脏地址时永远回不来。
  全部备线都在重启时本次换线不刷新（等下次错误重试），不落池 —— 否则预热波次会让
  每次换线都撞上「无候选」而落池。
- **`lifetime` 已整模式移除**（连同 `_WARP_MIN_CYCLE_SEC` / `_recompute_min_warp_cycle` /
  地板 60s / `min_cycle_recalc_sec`）：它测的是请求间隔而非 IP 寿命，生效值恒被地板
  顶住，等于一个测不准的固定 60s。`lifetime` 不再作为配置值接受；导入时会 `SystemExit`。
- **换线耗时靠探测缓存压到 ~0**：脏线守护每 ~5s 已经探过每条非当前出口的线，
  `_cached_warp_standby` 直接采信 12s 内的结果，命中即跳过同步探测。实测换线
  p50 2s→0s、p90 7s→0s（命中率 32/33）。**探测阶段不能占用 `_WARP_REFRESHING`**，
  否则换线路径会把干净线也当「不可选」。
- **缓存命中的候选必须全部收下**：`_cached_warp_standby` 已按选线优先级排好序返回
  整个列表，而调用方一度写成 `m, ip = fast[0]` 只取第一条 —— 日志因此恒报
  「备线 1 条」，缓存里其余 9 条白探。5 条隧道时影响有限（候选耗尽还有别的线
  可探测），扩到 10 条后变成致命的空转：明明有 10 条新鲜线，选线只看见 1 条。
  回归测试盯的是日志里的「备线 N 条」——这是唯一能区分两种实现的观测点。
- **脏线巡检是常驻守护线程，不是周期任务**：`_dirty_line_janitor` 是无周期闸门的
  `while True`（5s 只是防打爆，不是调度周期），因为出口 IP 存活中位仅 12.5s，任何
  按分钟计的闸门都意味着脏线滞留远超一个 IP 的寿命。探测阶段用 `_WARP_PROBING` 标记，
  **只有确认脏了才占用 `_WARP_REFRESHING`** —— 后者会被换线路径当作「不可选」，探测中的
  干净线若也算进去，换线会看到「备线 0 条」直接落 proxy 池（实测踩到）。worker 在重启
  前必须复查该线是否已被切成当前出口，否则会掐断在途连接。
- **模型层探测按 /128 记账，TTL 内最多一次**：`probe_warp.probe()` 每次烧掉该出口
  一格 opencode 免费配额，而此前无台账 —— 实测同一 IP 18 分钟内被探 26 次全是 quota，
  CF-I 20 次、CF-D/E 各 16 次重复探测。台账 `_WARP_PROBE_SEEN[(tag, /128)]`
  记录结论，命中即复用（日志 `· TTL 内已探过: quota（跳过）`）。
  **键一律 /128，不按 /64 聚合**：控制变量后（排除日志里没探过但生产流量用过的
  IP），已烧段里的**全新** /128 OK=0/2469（0.0%），未烧段里的全新 /128
  OK=3/152（2.0%）—— 段不是充分条件，判死的是地址自己；段级聚合两头都错。
  **TTL 按结论的「持久性」分档，不是按好坏**：
    - 持久（`quota` / `flagged`）：`probe_persistent_ttl_sec`=**600**。地址自身的配额/信誉
      结论，重探同 /128 有 99.2% 仍 quota，30h 内仅 1 次恢复（间隔 56min）。
      **不要调回 21600**：那会让「结论一落缓存，这条地址 6 小时不再被观测」——
      而它正是最该持续看的对象。重复探测的代价已被入口的惩罚期短路挡住
      （判脏地址根本不探），不需要第二道停探闸。
    - 瞬时（`OK` / `unreachable` / `err`）：`probe_transient_ttl_sec`=120。OK 复现率
      <10s 97.9% → ≥1h 43.2%（N=10113）；`err`/`unreachable` 是探测侧故障而非地址状态
      （日志实测同一地址 err 后 66s 即 OK）。
  长 TTL 不能套到 `err`/`unreachable`：会话代次已删、重连不再作废台账，一次探测抖动
  会让健康线在 6h 内被 `_warp_model_usable` 跳过实测恒判 False，刷新守卫还反复重启它。
  会话代次（epoch）已废：它让每次重连作废全部结论，71% 的探测打在已判 quota 的
  地址上、99.1% 结果仍是 quota。
  **结论必须回灌为刷新判据**：`_warp_ip_needs_refresh` / `_warp_ip_refresh_reason`
  接受 `tag`，命中台账的非 OK 结论即判低质。否则结论只进不出 —— 线永远进不了
  预热/脏线候选，台账永远命中「已探过（跳过）」，脏线焊死原地。
  实测 CF-J 因此 75 分钟无一次重启，日志每分钟刷「已探过: quota」。
- **地址被标脏即作废它的全部探测结论 (T-221)**：`_mark_warp_ip_used(..., blocked=True)`
  成功后调 `_probe_cache_forget(ip)`，按 **IP** 删 `_WARP_PROBE_SEEN` 里所有线的条目
  （被烧是地址属性，同一地址可能被两条线先后持有，只清当前 tag 会留下另一条的 OK）。
  WHY：模型模式下历史不否决候选、只认台账，而 OK 的瞬时档 TTL=120s 远长于实测段寿命
  （凭缓存 OK 选中的段 p50 只有 6~7s）。于是「探过 OK → 被 429 烧 → 又拿那条旧 OK
  切回去」成为闭环：实测 829 次换线里 **170 次（20.5%）是同一 IP 在 120s 内被重新
  选中，且 170/170 都回到同一条隧道**；其中 **158 次的 OK 早于该 IP 的标脏时刻**
  —— 证据比事实旧。作废后必须重新实测：要么拿到 quota 走刷新，要么拿到新的 OK。
  **删表挡不住在途探测**：探测要 1.4~8.7s，回来时照样 `_probe_cache_put` 补写。
  所以同时记墓碑 `_PROBE_BLOCKED_AT[ip]`，`_probe_cache_put(..., started_at=)`
  拒收起手时刻早于墓碑的那次写入，且不记 `last_ok_ts`（否则已烧地址又变成
  「刚成功过」被排回候选首位）。
- **刷新日志答三问：谁在刷、为什么刷、刷了几次**：每次刷新都带
  `原因=<短语>`（由 `_warp_ip_refresh_reason` 从当前出口推导：`abuse403/rate429 惩罚期`、
  `复用窗口内`、`从无成功流量`）与 `（离渠后第 N 次刷，X min，上次成功 Y min 前）`。
  计数语义：某线被换下成为备线时 `_WARP_OFF_AGE` 起算、计数归零；每次真正重启 +1；
  切回成为当前出口即结束清零，下次离渠重新从 0 数。`_track_offline_refresh` 挂在
  `_switch_warp` 的出口变更处（唯一变更点），轮换池同样触发离渠。
  **`X min` 是离渠总时长，不是一次刷新的耗时（T-224）**：它包含成功后的静置期。
  实测 WARP-CF-C 的 `65.4min / 第 29 次刷` 里 **45.6min 是 OK 着不动的**，
  只有 34 秒（0.9%）花在「重启→出结果」上；全套 757 次刷新实测 0% 超过 60s
  （成功 p50=16s / 失败 p50=19s）。只印前两个数会被读成「刷了 65 分钟还是坏的」。
  为此补 `上次成功 Y min 前`（`_WARP_LAST_ACCEPT_TS`）：**地址是 usque 自己在换的**
  —— 同一 N（无重启）下地址也会变，实测同 tag 相邻两次判定间隔 10~30s 时
  99.4% 换了地址、>120s 时只有 28.3% 换。所以「刚 OK 过又判 quota」是那个地址
  被换掉了，不是 OK 结论被无视。13 分钟窗口内 222 次换址发生在 N 不变时。
- **OK 结论单独一档 TTL（T-225，2026-11-02 上调到 1800）**：`probe_ok_ttl_sec`=1800
  （30min），既不属于 2min 的瞬时档（`unreachable`/`err`），也不属于 10min 的
  持久档（`quota`/`flagged`）。
  WHY 不能和 `unreachable` 同档：OK 说的同样**是地址状态**，而同一 `(tag, /128)`
  的重探间隔中位 **212s** —— 2min 的档位命中不到自己，同一地址每轮都重探一遍。
  实测 1980 次「前一次结论是 OK」里 **1831 次（92.5%）结论不变**；600s 时可省
  **33.8%** 的探测量（1748/5166），而 30min 约合 8.5 轮。WHY 不能直接套 6h：
  47 例 OK→quota 的间隔中位
  1267s，长 TTL 只是把「凭旧 OK 选线」的窗口拉宽。**真正的安全网是标脏即作废**
  （`_probe_cache_forget` 在 `_mark_warp_ip_used(blocked=True)` 里即时清 OK），
  那 47 例翻脸里 **45 例期间发生过生产侧 429/403 换线**，走的正是这条路径，
  不依赖本 TTL 兜底（变异验证：把该调用换成 `pass`，回归用例立即转红）。
- **别把 `/64` 段状态当选线判据**：段级静置只用于同档内排序（`_warp_prefix_rest`），
  不能升级成准入或跨档比较。时间序回放（段状态取**探前**台账 `blocked_ts`）：
  T0 落在已烧段 OK=56/1024（5.47%），落在干净段反而只有 1/108（0.93%）；
  T1 已烧段 95.44% / 干净段 98.59%。**干净段里的全新地址并不更好** —— 与本文档
  早先那次受控实验（已烧段全新 /128 OK=0/2469，未烧段 3/152）同向：判死的是
  地址自己，不是段。曾据「24/24 个 quota 地址都在已烧段内」推断段级过滤能省
  1762 格配额，那是**用被判死的探测本身反推段状态**的自证偏差，换成台账口径后
  该结论消失。
- sing-box 重启会把 selector 重置为 default（主线），`restart_singbox()` 会记住并恢复重启前的线路。

**服务托管（系统级）**：`auto-switch-ip` 与 `9router` 都由 `/etc/systemd/system/` 下的系统级 unit 托管；
用户级同名单元已删除并屏蔽。所有状态/重启命令一律用 `sudo systemctl ...`，禁止 `systemctl --user`，
否则会拉起第二个实例抢 `.daemon.lock` / 20127 端口。

**部署约束（勿改）**：sing-box 由 daemon 用 `Popen(start_new_session=True)` 拉起，进程仍属于
`auto-switch-ip.service` 的 cgroup。该 unit 必须保持 `KillMode=process` —— 默认的
`control-group` 会让每次 `systemctl restart auto-switch-ip.service` 连带杀掉 sing-box，
daemon 随即置 bypass 直连，opencode 看到本地 IP 直接返回 abuse 403
（实测 15:31/15:36/15:50 三次重启各触发 50~100 条 403）。

**为什么换线比原地重连好**：Cloudflare 的 WARP 会话地址重连即换，但原地重连有几秒断流；换到备线是秒级且在途请求不断，被换下的线在后台慢慢重连刷新。

**双向兜底（任一炸了，另一个必须察觉并顶上）**

`opencode-out` 成员含 `proxy`（订阅池 selector，成员动态），两个方向都是**主动探测**，不等下游报错：

| 方向 | 触发 | 实现 |
|---|---|---|
| WARP → proxy（**已禁用**） | 仅在 `warp.proxy_fallback_enabled=true` 时生效；默认关闭，全不可用时原地重连 | `_fallback_to_proxy()` |
| proxy → WARP | 三条判据任一成立（每 `proxy_check_sec`(60s) 评估）：①池健康探测**连续** `proxy_fail_streak`(3) 次全失败；②落池后 opencode 仍被 403/429 拦截 ≥ `proxy_blocked_threshold`(5) 条；③黑名单节点占比 ≥ `proxy_dead_ratio`(0.5)。另需 WARP 至少一条能出未标记 IP | `_maybe_failback_to_warp()` |

WHY 反向必须主动探：停在 proxy 上时 `opencode_out_on_warp()` 为 False，错误分支走
`_rotate_on_error()`，只在 83 个节点内部打转 —— 正是 INC-002 的失败模式（全天轮换
成功率 3~5%）。靠下游 429 累计到阈值才动，期间流量全废。

WHY 不按「WARP 探测又通了」回切：探测会抖动，实测 00:02:45 落到 proxy、00:02:52
就因一次探测通过切回（7s），订阅池一条 opencode 请求都没服务过。代理池是兜底
资源，能服务流量就该让它服务完；只有池真的不堪用（上面三条判据）才回切。
池健康采样**随机 3 个节点并发探测**：固定取前 3 个时，这 3 个恰好挂了就把整池判死。

池健康只采样前 3 个节点：全池逐个探测代价过高，而"能连"与"全死"之间没有需要
精确刻画的中间态 —— 有一个通就还能兜底。注意 INC-002 记录过该池的失败模式，
所以它只作**最后兜底**，不作主力。

- 原理：opencode 免费层的 403 有两种文案，9router 命中的是 "abusive traffic from this IP" —— IP 信誉拦截，换干净出口可解；另一种 "only be used from within OpenCode" 是客户端指纹，换 IP 无效。
- WireGuard 版 WARP **直连**不通：到 162.159.192.1:2408 的 UDP 被运营商 ACL 拦（实测在
  27.50.59.99 收到 ICMP type 3 code 13），握手全部超时。但把同一条 UDP 经代理节点中转
  （sing-box endpoint 的 `detour`）后可正常握手并拿到 WARP 出口（实测 104.28.222.43 / SG）。
  原生实现见 `warp_wg.py` 与 `docs/warp-wg-over-proxy.md`，默认关闭
  （`WARP_WG_FAMILIES` 为空）。拓扑是「落地节点 × 渠道」：`WARP_WG_FAMILIES=v4,v6,v6,v6`
  + `WARP_WG_NODES=N` = N 个 colo × 每节点 1 条 v4 + 3 条 v6（端口 1110+）。
  v6 出口重启必换；v4 出口只在 colo 地址池内翻牌，换网段必须 `rebind`，
  daemon 只在 v4 线重试 ≥2 次时才走这条路径。
- 配置来源：`.warp/warp-outbound.json`（600，gitignored），单个对象或数组皆可，`make_config()` 自动并入；文件不存在则整条链路不生成，行为回到旧版。
- 设备凭据：`.warp/usque{,2..10}/config.json`，各自独立注册的 usque 设备（600，gitignored）。
- 10 条 WARP 成员都不在 `proxy` 轮换池里，daemon 的节点轮换不影响 opencode 出口。
- opencode 走 WARP 时换轮换池节点没有意义（错误由 WARP 出口决定），daemon 此时改走 WARP 换线路径（`_rotate_on_error` 仅在该路径下调用）。
- 手动回落：`PUT /proxies/opencode-out {"name":"proxy"}`；手动换线：`POST` 同名接口 `{"name":"WARP-CF-B"}`。
- **WARP 开关**：`asip warp stop`（切 proxy + 停全部隧道）/ `start` / `restart` / `status`。
  单元是 `Restart=always`，`systemctl stop` 后 5s 会重生，因此 stop 走「停 + 把单元文件
  换成 /dev/null 软链 + daemon-reload」，start 从 `.asip-bak` 还原（原文件会被覆盖，
  故停之前先备份）。stop 后 daemon 仍会按回切判据尝试切回 WARP（`_maybe_failback_to_warp`），
  但隧道不可达时它不会动作。

**出口 IP 污染记录**
`.warp_ip_used.json`（gitignored）：`{ip: {ts: 最后使用时刻, blocked: 是否被 403/429 标记}}`。
落盘而非仅进程内 —— 实测 22:22 重启后旧 IP 全变「干净」，22:27 立即切回已被烧的地址，
403 持续 144s。写入点：换线切过去时（`blocked=False`）和触发换线时把当前出口标
`blocked=True`。`_warp_any_reachable()` 要求至少一条线出**未被标记**的 IP 才算可达；
否则「连通探测全过、403 依旧 100%」—— 实测 22:36:28 切到 `2a09:bac1:19c0:18::1d2:c4`
后仍 403 10/10，同段换两个 IP 才恢复。
- 路由规则必须排在 `action: resolve` 之前，且域名写 `opencode.ai`（`.opencode.ai` 匹配不到裸域）。

## 检测与触发机制

```
proxy-global.js 侧（请求级，低延迟）—— 历史存档，文件已不存在:
  该文件曾做 CONNECT 隧道 + 429/5xx/空响应 3 次重试 + BYPASS 直连。
  现 9router 直接用 settings 里的 outboundProxyUrl(http://127.0.0.1:7890)
  走 sing-box，请求级重试由 9router 自身处理，不再有独立重试层。
  排查错误换线时不要引用这一层的判据。

daemon.py 侧（聚合级，高延迟）—— 唯一的自动换线入口:
  - 触发: 403/429 各达阈值 1 + 窗口连错 ≥3（consec_err 门控）→ 换线
  - 冷却 5s；整窗全错且**全为出口级错误**（full_err）绕过冷却
  - 非出口错误（上游 402 / 请求超长）计入 other_err，三轮都不参与：不算错误率、
    不累加连错、不构成 full_err
  - upstream connection lost / context_length_exceeded 等按 status 判定：
    status=success 不计入任何错误判据，绝不因此换线（实测该串 19 行全 success）
  - 403 与 429 一样触发轮换；403 占比仅记录在日志中用于诊断
  - 只查 provider="opencode"（OpenCode Free）
  - 不查 kiro/nvidia/ollama 等（不触发 IP 轮换）
  - 结果: 错误模型名日志（如 "mimo-v2.5-free"）
  - 健康检查前从 Clash API 实时刷新节点列表，避免缓存陈旧
  - consecutive_errors 仅写日志，不参与换线决策
```

### 9router 侧：`Endpoint is unavailable`（402）处置

**2026-10-22 移除了 `oc/longcat-2.5-preview-free`**（`combos` 表的 `9router_hermes` 5→4 席、
`oc-low` 6→5 席；备份 `data.sqlite.bak-rmlongcat-20261022-064837`）。改动后 0 次 402、
0 次 longcat，窗口内 26/26 成功。

移除前的取证（为何它必须走）：
- 402 **全部**来自 longcat：近 1000 条错误里 `rate429` 573 / `e402` 57 / `ctx` 3，
  57 条 402 中 57 条是 longcat。
- 它已经彻底不服务了：`requestDetails` 2000 窗口内 longcat **0/180 成功**；
  `usageHistory` 按天成功数 10-16→10-21 为 1722/156/109/1303/6/103，最后一次成功
  2026-10-21T17:01:56Z，随后持续失败。
- **与请求体大小无关**（不是太长导致）：402 请求体中位 214KB，**低于**成功请求的 328KB。
- 与出口 IP 无关：402 散射在 29 个不同出口上，且这些出口**全部也出现过 429** ——
  换 IP 解不了，这正是它被归为 `other_err` 的依据。
- 9router 的 fallback 是工作的（有它没它都能成）：114 条 402 中 **108 条在 3s 内**
  由 combo 下一模型成功兜住，兜住率 88%（另一口径 46/52）。所以它不致错，**只是拖慢**：
  402 耗时中位 2779ms / p75 4653ms / p90 7932ms / max 23172ms，104 条累计 421s，
  且每个请求都白试一次。

### 单次出口 IP 的可请求数（2026-10-22 实测）

**结论：单 IP 配额不是固定值，「429 段跑了多少条」不能当容量上限读。**
按日志时间轴切段、用 `usageHistory`（只记成功，202k 行）按**开始时刻**归属，
10.8 小时 48617 条成功全部有归属（覆盖率 100%）：

| 段的结束原因 | 段数 | 本段成功数 med | p90 | max | 段时长 med |
|---|---|---|---|---|---|
| 主动轮换（配额未尽） | 204 | **113.5** | 175 | 321 | 62s |
| 被动 429 | 1548 | 10 | 29 | 183 | 7s |

- 主动段 204/204 全部 ok>0，中位 113.5、均值 117.9，**这才是单 IP 实际能服务的量级**。
- 429 段中位 10 条不是「配额 10 条」：429 段之后紧接的下一段（换到新 IP）中位仅 **9** 条，
  而主动段之后出现的 429 段中位 **53** 条。同一批请求流在两条路径上差 5 倍，
  说明 429 段捕捉的是「配额已耗尽后的残段」，段长 = 耗尽时刻 − 换线时刻，与容量无关。
- **不是 /64 共享配额**：588 个唯一 IP 落在 87 个 /64 里，`/64 == /112` 分组结果相同。
  复用同一 /64 的主动段中位 **116** 条，首次使用该 /64 的主动段中位 87 条 ——
  复用组反而更高，`/64 被同段其他 IP 烧掉` 的假说被证伪。
- **不是时间回补**：距上一条成功的间隔 1~3s 的段中位仍有 11 条，与 3~10s 档（8 条）
  无差别；没有「等 N 秒就恢复」的门槛。
- 因此判定配额按**该 IP 自身已消耗量**计，与同段其他 IP、与空档时长均无关。
  段内 ok 分布（新口径 205 条）：p25=3、med=5、p75=8、max=147 —— 该分布来自
  被动段，只能用于观察「残段还剩多少」，不能反推配额上限。

**采集口径注意**：`.warp_ip_cycles.json` 里的样本**全部**来自因 403/429 中断的段
（换线触发的采样点），主动轮换不留样本 —— 直接读该文件会把 189/205 条的 `ok` 中位 5
误读成单 IP 容量。容量必须从日志时间轴切分的主动段取。

**已知缺陷（未修，随时可复发）**：`open-sse/services/combo.js:393` 算出
`checkFallbackError` 的 `cooldownMs`（402 规则是 `COOLDOWN.long` = 2 分钟，见
`errorConfig.js:73`）之后，**只对 502/503/504 生效**（combo.js:400 三个状态才 `await`），
既不记录也不跳过，402 的冷却等于不存在 —— 实测 402 间隔中位仅 **0.9s**（48 分钟内
114 条，仅 1 个间隔 ≥115s）。所以对第二个问题「除了移除，要不要让 402 冷却真正生效」
需要改 combo.js：按 `modelStr` 记 cooldown 并在循环里跳过已冷却的模型。改动在 9router
源码上，升级会被覆盖。回滚只需把 `oc/longcat-2.5-preview-free` 加回两个 combo。

## 共享状态

| 资源 | 写入者 | 读取者 | 格式 |
|------|--------|--------|------|
| `.bad_nodes.json` | **daemon.py 独占写入** (dict) | daemon 自读（proxy-global.js 已不存在，无其他读取者） | `{"host:port|node-name": {"expire": int, "reason": str}}` |
| `sing-box Clash API` | daemon 切换节点 | daemon | REST `/proxies/proxy`、`/proxies/opencode-out` |
| `9router data.sqlite.requestDetails` | 9router | daemon 读 | provider="opencode" |
| `9router data.sqlite.settings` | 9router | 9router 自读 | outboundProxyEnabled=1、outboundProxyUrl=http://127.0.0.1:7890 |

## 配置（config.py）

```python
OPENCODE_FREE_PROVIDER = "opencode"            # 9router provider key
# thresholds
recent_window: 2                              # 策略侧错误率窗口（条）；换线窗口另取 max(此值, 3)
opencode_min_success_rate: 0.9                 # 错误率 > 10% → 轮换
pressure_error_rate: 0.3                       # 正常→压力模式阈值
normal_error_rate: 0.1                         # 压力→正常模式阈值
reject_window: 50                              # 403 客户端拒绝占比统计窗口
node_test_timeout_ms: 15000                    # 节点测试超时
# intervals
monitor_sec: 0.05                              # 主循环节奏（让出 CPU，非节流）
clash_poll_sec: 0.5                            # Clash selector 快照刷新
proactive_rotate_sec: 60                       # 池节点主动轮换间隔（WARP 出口不用它）
cooldown_after_switch_sec: 60                  # 切换后冷却（主动/错误触发共用）
429_cooldown_sec: 60                           # 429 节点让开时长
proxy_check_sec: 60                            # 落池后回切判据评估间隔
proxy_fail_streak: 3                           # 池连续探测失败 N 次 → 回切 WARP
proxy_blocked_threshold: 5                     # 落池后仍被拦截 N 条 → 回切 WARP
proxy_dead_ratio: 0.5                          # 黑名单节点占比 ≥N → 回切 WARP
node_health_sec: 300                           # 健康检查间隔 (5min)
singbox.max_restart_attempts: 3                # 最大重启次数
singbox.mixed_port: 7890                       # 环回 mixed 入站（无认证）
singbox.lan_port: 7891                         # 局域网 mixed 入站（0=关闭，需认证文件）
singbox.lan_cidrs: [192.168.0.0/16, 10.0.0.0/8, 172.16.0.0/12]  # 局域网入站允许来源
singbox.proxy_gate: True                       # 第七闸口（代理池兜底 slot-7，见上节）
intervals.proxy_gate_check_sec: 60             # 池闸维护节奏（健康结论/死节点/在役轮换）
intervals.proxy_gate_serving_window_sec: 300   # 池闸「最近被指为重试目标」算在役的窗口
gate_log_file: gate.log                        # 第七闸口独立账本（ASIP_GATE_LOG_FILE 可覆盖）
gate_log_mirror: False                         # 1=池闸行同时写回 daemon.log（ASIP_GATE_LOG_MIRROR）
bad_nodes.ttl_sec: 300                         # bad node TTL (5min)

# warp（换线核心）—— **完整配置说明见 docs/reference/config.md**
#
# 这一节 2026-11-03 之前是 config.py 的手抄副本，实测已有 8 项与代码不符
# （probe_concurrency 4→32、line_probe_cadence_sec 60→0、restart_max_per_hour_per_line
# 20→0、rate429_guard_sec 86400→60 等）。手抄副本必然过期，不再维护第二份。
#
# 只看当前生效值：
#   python3 -c "import config,json;print(json.dumps(config.CFG['warp'],ensure_ascii=False,indent=1))"
#
# 只知道这几个「改了会坏」的就够日常：
#   · line_probe_cadence_sec / probe_max_per_min / restart_max_per_hour_per_line
#     在 2026-10-28 按主人要求归零（探测去限流，吞吐 36 → 52.3 条/分钟）。
#     **不要"恢复"这些上限** —— 理由见 reference/config.md §1.2。
#   · cooldown_ok_sec 固定 5s，不随失败放大（2^n 退避曾锁死到 600s）。
#   · proxy_fallback_enabled=false（2026-10-26，池内节点全挂，落池=断流）。
#   · channel_ban_reset_hour=8 是 opencode 官方的配额重置时刻，不是闹钟。
#   · prober_enabled=true 时旧路径（_start_line_workers / _dirty_line_janitor）不启动。
# 连错门控不是配置项，是代码常量：consec_err < 3 → 不换线（daemon.py maybe_reconnect_warp）
# _DEAD_TTL_STAGES: _generate_ttl_stages() 算法生成（30s→7d），非手写列表
_POOL_MIN_RATIO = 0.3                          # 允许 70% 节点被拉黑（daemon.py 常量）
```

## proxy-global.js 关键设计（历史存档 — 文件已于 2026-10 前移除）

> 下表保留在 git 历史与本文档中仅为排查旧日志用。`~/.9router/proxy-global.js` 与
> `bootstrap-undici.js` 均已不存在，9router 也无 NODE_OPTIONS 注入。不要按本表改代码。

| 修复 | 说明 |
|------|------|
| `_nodeCount` 显式声明 | `let _nodeCount = 56`，启动时从 Clash API 初始化 |
| `_markBadEntry` 共享函数 | 统一 bad node 标记逻辑，per-key 80% 安全阀 |
| `triggerNodeSwitch` 并发保护 | `_switching` Promise chain，并发调用者等待切换完成 |
| PUT 响应校验 | `putRes.ok` 检查，失败返回 false |
| 重试退避 | `sleep(500*attempt)` 指数退避 |
| URL 校验 | `new URL(proxyUrl)` try/catch fallback |
| `fakeReq.write` guard | `writableEnded` 检查 |
| TOCTOU 修复 | `loadBadNodes` 先 stat 再读，读完二次确认 |
| TTL/路径统一 | 支持 `BAD_NODES_TTL` / `BAD_NODES_FILE_PATH` 环境变量 |
| `tlsTunnel` 记录成功 | CONNECT 成功调 `recordProxyConnectResult(true)` |
| `makeRetryableRequest` 429/5xx | else 分支加 status 检查 + 重试 |
| **server_error 识别** | `_shouldRetryFetch` regex 加 `server_error\|upstream\|connection` |
| **SSE error 同步** | `_isSseChunkError` 同步加 `server_error\|upstream` |
| **锁竞争修复** | `triggerNodeSwitch` 返回 false → 直接返回 502 |
| **`res.headers` scope 修复** | error handler 用 `_headersOnError \|\| {}` 而非 `res.headers` |
| **过度匹配修复** | `_shouldRetryFetch` 只匹配 `error.message` 而非整个对象 |
| **console.log 数组修复** | 去掉数组括号 |
| `_markBadEntry` 只读 | `proxy-global.js` 只读，daemon.py 独占写入 |
| `secret` 权限检查 | `_readSingboxSecret` 加 `stat.mode & 0o077` 警告 |
| `secret` 自动刷新 | mtime 检测自动刷新 |
| `triggerNodeSwitch` 并发等待 | Promise chain，并发调用者等待切换完成 |
| Socket body 消费 | `res.resume()` 防止泄漏 |
| `markBadNode/Singbox` 写 dict | 统一格式 `{expire, reason}` + 清理过期 |
| `loadBadNodes` TOCTOU | 先 stat 命中缓存，读完二次确认 mtime |
| `triggerNodeSwitch` PUT 校验 | `putRes.ok` 检查 |
| `_shouldRetryFetch` regex | 同步追加 `streaming response` |
| SSE `_isSseChunkError` regex | 同步追加 `server_error\|upstream` |
| `res.headers` scope 修复 | error handler 用 `_headersOnError \|\| {}` |
| 过度匹配修复 | 改 `String(error.message)` 仅匹配 message |
| `console.log` 数组修复 | 去掉数组括号 |
| `_markBadEntry` 只读 | `proxy-global.js` 只读，daemon.py 独占写入 |

## daemon.py 关键设计（当前迭代）

| 修复 | 说明 |
|------|------|
| 错误检测只查 opencode | 排除 kiro/nvidia/ollama 干扰 |
| 迟到 429 按发出时刻定罪 | `/rotate` 带 `request_started_at`（9router 在 `executeInner` 入口取 `Date.now()`）。`_warp_line_at` 用三态回溯：`None`=不知道（早于首条历史）→ 按旧行为用当前线；`(None, None)`=那一刻在轮换池 → 谁都不标；`(tag, ip)`=那一刻是这条线且地址是 ip。地址必须随记录一起存，不能事后问 `_warp_line_ip(tag)` —— 那条线在几十秒里大概率已被重启换了地址 |
| `was_blocked` 只看当前出口 | 它与「这条 429 记到谁头上」是两个口径。回溯会把 `old_ip` 指向历史线，而同一函数刚把它标脏，拿它判 `was_blocked` 是自证 → 恒真 → `_rotate_gap` 对每一批迟到请求全部失效（实测 4 次调用 4 次换线，对照 2 次）。故另存 `cur_ip` 专供该判据 |
| 合并窗在记账之后 | 迟到 429 成批涌来：第一条换线成功后其余全落进 800ms 合并窗。合并分支若在记账前返回，真正发出请求那条线一条都标不到，下一批又原样选回来。合并不换线，但证据必须照收 |
| 回溯前置只取发出时刻 | 停在轮换池时 `current_tag` 与 `old_ip` 都是 None，任一当前值做前置都会让池上回来的 429 整个跳过回溯，把一条没承载过它的线记成坏地址 |
| 连错门控 | `consec_err ≥ 3` 才换线（窗口内从最新往前数连续失败，停在第一条成功处）；门控在采样/标脏之后、冷却判断之前；`consecutive_errors` 仅写日志 |
| 时间戳统一 | `_now_ts()` int 秒 |
| 死节点导出 | `cleanup_dead_ttl()` 导出到 `.bad_nodes.json` |
| 死变量清理 | `_last_switch_country` / `last_switch_ts` 删除 |
| 静默吞异常修复 | `test_node_delay` / `_load_shared_bad_nodes` 加 log |
| 缓存时序修复 | `_shared_bad_check_ts` 移到缓存成功填充后 |
| NULL guard | `json_set(COALESCE(data, '{}'), ...)` |
| 自适应策略 | `_p2c_select` 支持 normal/pressure 双模式 |
| 正常执行无需 sql 注释 | 原本代码中的sql注释是代码注释而不是sql注释 |
| CLI 入口重复 | 清理死代码 `cli_rotate` 重复调用 |
| 优雅关闭 | SIGTERM handler + SystemExit |
| 线程池优雅关闭 | `wait=True` + 10s timeout |
| SQLite 连接关闭 | atexit 关闭 WAL checkpoint |
| 订阅刷新清理旧节点 | 每 10min 清理 `node_info` 过期记录 |
| 健康检查前刷新节点列表 | 直接从 Clash API 刷新，避免缓存陈旧 |
| `_RESTART_COUNT` 线程安全 | `_RESTART_LOCK` 保护多线程读写 |

## 关键文件

| 文件 | 行数（2026-10-21 实测 wc -l） | 说明 |
|------|------|------|
| `daemon.py` | 8290 | 节点管理 + 错误检测 + 轮换 + WARP 主备换线（夜锁策略已拆到 `warp_night.py`）|
| `config.py` | 262 | 共享配置常量（CFG dict） |
| `singbox-config.json` | 1732 | sing-box 代理节点配置（83 池节点 + 10 WARP + opencode-out） |
| `.bad_nodes.json` | 动态 | 坏节点文件（daemon 只读；self_evolve 用 flock + 原子写更新） |
| `self_evolve_checkpoint.py` | 326 | 自进化巡检引擎（每 10min 由 asi-selfcheck.timer 触发，写 .monitor_state.json）|
| `.egress_log.jsonl` | 动态 | 出口节点归属日志（每次成功切换 append (ts,node)，供 per-egress 错误率归因）|
| `asi-selfcheck.timer` | — | systemd 用户定时器：每 10min 触发 asi-selfcheck.service 跑巡检引擎 |
| `test_daemon_unit.py` | 4177 | 确定性单测（无网络，198 个用例：错误率/策略/评分/坏节点/看门狗/WARP 换线门控）|
| `test_subscription_parse.py` | — | 订阅解析回归单测（无网络）：vless/trojan transport、单源失败、rc 检查、URL 文件传参、局域网入站与来源守卫、**源快照**（一次性链接失效时回退上一轮、按源隔离、0600 且文件名不含 token、没快照仍抛）|
| `test_daemon_autodiag.py` | — | 刷新后自动实测的**调度**单测（9 例）：只挑无 colo 节点、按源轮转、上限、跳过 selector/direct、台账缺失不炸；设备不足才注册、**接着最大槽位编号**、每轮 ≤3 台、429 即停 |
| `test_warp_refresh.py` | 1243 | WARP 刷新/换线门控单测（22 个用例）|
| `verify_rotation.py` | 360 | 轮换健康验证（7890 端口 / IP 切换 / 切换合理性），结束时恢复原选择，`--quick` 约 20s |
| `deploy/install.sh` | — | 部署脚本：生成密钥 + 注册 usque 成员（当前 9 条）+ 由 config.py 推导并写入 `auto-switch-ip.service` / `asi-selfcheck.{service,timer}` + enable + 生成 asip 设置与入口。WG/H2 单元分别由 `deploy/wg-lines-install.sh`、`deploy/h2-install.sh` 生成 |
| `deploy/members.py` | — | 把 `CFG["warp"]["members"]` 渲染成 `tag port service dir family`，供 install.sh 用 |
| `deploy/asip-cli-conf.sh` | — | 从 `config.py` 推导 asip CLI 设置，写 `~/.config/asip/cli.env`（16 项 + 隧道清单）；`--print` 只打印 |
| `deploy/asip-cli.sh` | — | asip 运维 CLI 源文件（本项目为唯一副本，`~/.local/bin/asip` 是指向它的软链）；自身不含任何站点设置 |
| `test_portability.py` | — | 可移植性回归（20 例）：路径不越出仓库、运行期文件无硬编码家目录、成员可部署、单元渲染全覆盖、CLI 设置随 config 变化 |
| `test_asip_tools.py` | 73 | asip 工具单测（5 例）：Clash 选择码/密钥轮换、脱敏、原子写权限 |
| `test_proxy_gate.py` | — | 第七闸口（代理池兜底 slot-7）单测（19 例）：严格兜底选槽、主路径落池秒切、池内换节点/合并/收口、恢复即回常规闸口、不进 WARP 线机制、keeper 健康与轮换节奏、配置层端口/默认值 |
| `asip/` | — | 可复用无副作用工具：`atomic_io`（唯一临时名 + fsync 原子写、`append_line`、`update_json`）、`redact`、`clash_client`（`request_json`/`selector_state`/`delay`/`delays`/`connections`）、`egress`（`probe_egress` 保留失败原因）、`proc`（强制超时、无 shell）、`http`（`status=None` 区分传输失败）；daemon 同名门面委托 |
| `test_asip_*.py` | — | 共享层离线单测：`test_asip_{proc,http,egress,atomic,clash}.py` + `test_asip_integration.py`（daemon 边界）；无 `test_asip_unit.py` 文件 |
| `warp_line_worker.py` | — | 每条 WARP 隧道常驻 worker：`_plan` 决策与执行分离，`dry_run` 只读；由 `warp.line_worker` 开关接管三个旧守护 |
| `warp_blocks.py` | 340 | **渠道模型**：块 = colo，渠道 = (类型, 块, 序号)。纯函数（不测量/不写盘，CLI 除外）：`channels()` / `plan_lines()` / `night_line_tags()` / `build_map()`。设计见 `docs/warp-channel-allocation.md` |
| `warp_night.py` | 80 | **夜锁策略**：`window` / `active` / `restart_allowed` / `label`。纯函数，不读配置不打日志；daemon 保留同名门面处理 IO |
| `warp_diag.py` | 230 | **单节点 WARP 承载诊断**：配置只从 `warp_wg.build_line_config` 生成（不复刻），失败分 config/port/handshake/ok 四类。`--job` 输入 `{tag,node,egress_ip}` |
| `test_warp_blocks.py` | — | 上面两个纯模块的单测（22 例）：块的切法、稳定性判定、夜间取舍、探针故障不计入节点履历 |
| `tools/channel_report.py` | — | **渠道健康报表**（`asip chan`）：成功率/ban 率/成功失败数/物理落点/colo/**出口段**/段指纹落点/订阅源/脱敏订阅地址。出口段列写 `/32//48//64//128` 四级个数，明细表**按 colo 合并**（同 colo 的线共用同一池子，逐条印是同一份），每个 colo 一行给出口段、池（`/48/64/128` 三级去重，收全日志含已下线 tag）、指纹落点（`ipv6_segments.colo_of()` 反推，与声明的 colo 是两件事）、/32 细分与成员 tag。纯只读，`--hours` / `--html` / `--json` / `--by` |
| `test_channel_report.py` | — | 报表纯函数单测（16 例）：verdict 口径、窗口夹零点、在册渠道、tag 漂移按 host:port 兜底、沉睡池节点标 okz 旧入口快照、出口段按 /64 去重、`/128` 单独留一份、`/32//48//64//128` 四级不会混、按 /32 分组、同 colo 合并去重、池按指纹归并三级去重、十六进制排序、`—`≠`0`、重启数取窗口内、段指纹映射、≠ 只标主落点 |
| `tools/block_view.py` | — | **块视图**（`asip blk`）：每个 colo 块的节点清单、类别、实测握手、出口 IP、延迟（`--delay` 现测）、当前绑定线 / 块模型选中。`--channels` 换成渠道视角（每条渠道选中的节点、候选池大小、**与哪条渠道撞同一物理出口**），`--pools` 打印完整候选池 |
| `test_block_view.py` | — | 块视图纯函数单测（11 例）：按 colo 分组与排序、在用优先于缺 diag（含 H2）、计划≠在用、延迟「没测」≠「不通」、host:port 多义不反查、CJK/emoji 对齐、渠道视角、同一物理出口去重 |
| `requirements.txt` | — | 运行期依赖：requests / urllib3 / PyYAML（+ pytest 供测试） |

## 部署与可移植性（2026-10-22）

**问题**：此前所有路径写死 `/home/administrator/...`，systemd 单元只存在于本机的
`~/.config/systemd/user/`（不入库），换用户/换目录/换机器直接失效。

**现在**：

| 类别 | 规则 | 覆盖方式 |
|------|------|----------|
| 项目内文件 | 相对 `config.py` 自身定位 | `PROJECT_DIR`，无环境变量也正确 |
| 项目外文件 | 家目录为基准 | `pwd.getpwuid(os.getuid()).pw_dir`（不用 `~`：`sudo -u` 时 HOME 可能是 /root） |
| 订阅地址 | 环境变量优先 | `OKZ_SUB_URL` / `HD23N_SUB_URL` / `DASHO_SUB_URL` / `DASHO_ALT_SUB_URL` |
| 路径覆盖 | 环境变量优先 | `NINE_ROUTER_DB_PATH` / `SINGBOX_SECRET_FILE_PATH` / `SINGBOX_LAN_AUTH_FILE_PATH` / `SINGBOX_BINARY` / `SINGBOX_CONFIG` / `ASIP_LOG_FILE` / `OPENCODE_FINGERPRINT_JS` |

`.env`（gitignored，模板见 `.env.example`）同时被 `start-auto-switch-ip.sh` 与
`auto-switch-ip.service` 的 `EnvironmentFile=-` 读取。

**部署单元由代码推导，不手写**：`deploy/install.sh` 从 `config.py` 的
`warp.members` 里 kind 为空的 usque 成员生成隧道单元（当前 9 条），再加 `auto-switch-ip.service` + `asi-selfcheck.{service,timer}`。
WG 线（22 条）与 H2 线（19 条）由各自的 install 脚本生成，不在 `install.sh` 里。
单元名必须与 `members[].service` 一致，否则 daemon 的 `systemctl restart` 打空。
改 `members` 后跑 `./deploy/install.sh --units-only` 重生成（不重启）。

> **改完 daemon.py 必须 `sudo systemctl restart auto-switch-ip.service` 才生效。**
> 2026-11-03 实测：本地 daemon.py 03:04 改完，进程仍是前一晚 22:28 起的那个 ——
> 新代码一行没跑，而日志看起来完全正常。

**asip 运维 CLI 的设置同样由代码推导**：`deploy/asip-cli.sh` 里没有一处路径、端口或
单元名，启动时 source `deploy/asip-cli-conf.sh` 生成的 `~/.config/asip/cli.env`。
该文件在 install.sh 末尾自动生成，并把 `~/.local/bin/asip` 软链到项目内的脚本 ——
所以改 `warp.members`、换 clone 目录、换用户，CLI 都自动跟上。
设置缺失时 CLI 直接报错并提示部署命令，不会静默用空清单（那会让 `warp status`
什么都不显示，看起来像「隧道全没了」）。

WHY 不再手抄：旧版把 10 条隧道的端口/单元名写死在脚本里，而 `members` 实际是 20 条，
`_warp_members()` 的 sed 又按双引号格式解析（config 用单引号）于是永远回落到写死那份。
症状是 `warp stop` 只停了 10 条、另 10 条照跑，看起来像屏蔽失效。

**systemd 作用域由探测决定，不写死 `--user`**：单元已从 `~/.config/systemd/user/`
迁到 `/etc/systemd/system/`（带 `User=` drop-in）。对系统级单元跑 `systemctl --user`
会返回 0 而什么也不做 —— `asip warp stop` 报成功、隧道照跑，比报错更难查。
`asip-cli-conf.sh` 在生成时探测 `/etc/systemd/system/auto-switch-ip.service` 是否存在，
据此写 `ASIP_SYSTEMD_SCOPE`；CLI 再据此选 `systemctl` / `sudo -n systemctl`。
两种部署并存，CLI 跟着实际落点走。`ASIP_SYSTEM_UNIT_DIR` 可覆盖探测目标（测试用）。

**`members[].ipv6`**：`True` → 期望走 `usque socks -6`（MASQUE over IPv6，出口 SJC），
其余走 v4（出口 LAX）。这不是装饰 —— 换协议版本即换出口地理位置，实测 5 条 `-6` 线
不可省。

**但 `ipv6` 只是「期望」，不是「必须」（`deploy/usque-launch.sh`）**：单元不再直接
`exec usque`，而是经启动包装脚本，由它在启动瞬间用 `ip -6 route get 2606:4700:103::2`
判断本机能不能路由到 Cloudflare 的 v6 端点，不能就自动降级走 v4。判定按路由而不按握手：
没有 v6 默认路由时内核在 sendmsg 就失败，usque 仍每秒重试一次。

WHY 必须在单元层判：地址族是 usque 的进程启动参数，运行中改不了；而 daemon 每次刷线
都 restart 单元，于是判一次就跟着网络变化自动纠正，`daemon.py` 不必知道 `ipv6` 字段
（它至今零处引用）。实测 2026-10-22 20:00~21:15 WSL 侧无 v6 路由（eth1 `accept_ra=0`，
手机热点不上 v6），5 条 `-6` 线 30 分钟内被拉起 44~57 次、零次成功，daemon 日志
5 分钟 92 条「出口探测失败」里 91 条来自这 5 条。加包装后同一批线 21:16 起
立即连通（各拿到出口 IP），失败归零。

诊断：`journalctl --user -u 'usque-warp*' | grep usque-launch` 每行给出
`期望=-6 实走=v4` 或 `实走=v6` —— 这是事后判断某条线当时走哪个族的唯一依据。

**`.warp/warp-outbound.json` 必须存在**：它被 gitignore（内含隧道结构），
却是 `parse_subscription` 生成 WARP 出口的唯一依据。缺了它 → 配置里没有
`opencode-out` selector → daemon 所有换线都打空。`deploy/members.py
--write-warp-outbound` 从 `config.py` 重建它，install.sh 在缺失时自动调用。

**仓库不含两个外部二进制**（`sing-box`、`.warp/usque/usque`）：前者是 Linux x64
二进制（1.13.0），后者是第三方 MASQUE 客户端。`install.sh` 前置检查会报缺哪个。
`.warp/usqueN/usque` 是指向 `../usque/usque` 的符号链接，clone 后需重建
（`deploy/install.sh` 的注册步骤会创建目录，注册时需先建好符号链接）。

**`parse_subscription.py` 无参数时使用 `config.subscription_urls()`**：环境变量优先，
且没有内置 token 默认值；`.env` 缺失订阅源时刷新会明确失败，与 daemon 每小时刷新同一份清单。

## provider 多样性约束（2026-07-08 确认）

**根因**：目前 `9router_hermes` → `op` combo 仅包含 3 个 opencode.ai 免费模型（`oc/deepseek-v4-flash-free`、`oc/nemotron-3-ultra-free`、`oc/mimo-v2.5-free`），全走同一 Public 账户。

**限制**：其他 provider（nvidia、openrouter、pollinations、alicode 等）虽配置了 API key，但有硬配额限制，**无法通过代理 IP 轮换绕过配额**。只有 opencode.ai 的免费接口能通过 sing-box 代理轮换 IP 来绕过限额。

> **更正（2026-10-19 实测）**：上文"换 IP 对配额无效"的说法对 **429 限流不成立**。
> opencode 免费层的 `FreeUsageLimitError`（429 "Rate limit exceeded"）**按出口 IP 判定**，
> 换出口即拿到新配额。实测 16:24 手动切 WARP 成员后成功率 3.5% → 9.3%（90s 窗口）。
> 因此"配额耗尽就无解"的判断被推翻：根本解法是**出口级换线**，不只是多 key。
> 现在 daemon 对 abuse403 与 rate429 都自动换线（阈值均为 1，另受连错门控 consec_err ≥3）。
> 只有 abuse403 中"客户端指纹"那一类（"only be used from within OpenCode"）换 IP 真无效。

**结论**：不能简单在 combo 添加其他 provider 作为 fallback，因为一旦 opencode 配额耗尽，fallback 到的 provider 同样会立即触发配额限制。根本解决路径是：
1. 维护 sing-box 节点池健康（确保 IP 轮换有效）
2. 出口级换线已覆盖 abuse403 与 rate429，是目前对免费层限额唯一有效的手段
3. 如需 provider 多样性，必须获取可付费/可续费的 API key（alicode renew、openrouter 付费等）

## 测试工作流要求

**所有代码变更必须经过 Codex CLI 审查流程：**

1. **代码修改后** → 运行 `codex review` 对变更文件进行审查
2. **测试文档更新** → TEST_PLAN.md 同步更新测试点
3. **语法验证** → `python3 -m py_compile daemon.py config.py asip/*.py warp_line_worker.py`（proxy-global.js 已移除，无 JS 侧检查）
4. **Codex CLI 审查通过** → 输出 `PASS` 或 `PASS_WITH_NOTES` 才可合并
5. **测试执行** → 按 TEST_PLAN.md 执行 P0/P1 测试点；共享层改动至少跑 `pytest test_asip_*.py test_warp_line_worker.py -q`

**禁止**：
- 直接修改代码跳过 Codex CLI 审查
- 直接修改 TEST_PLAN.md 而未同步代码变更
- 跳过语法验证直接提交

## 双层验证规范与变更纪律（2026-12-03 确立）

**铁律：通用基线只保底，新逻辑必须做专项正负收益验证。** 严禁只看几十秒 `9router` 整体成功率或 `Traceback=0` 就判定通过。

1. **第一层：通用基线验证（每次必查）**
   - 语法与单测：`python3 -m py_compile ...` + 相关 `pytest` 全部通过，仓库无残留 Git 冲突标记（`<<<<<<<` / `>>>>>>>`）。
   - 进程与资源：`auto-switch-ip.service` / `nine-router-src.service` 为 `active`，`VmRSS` / 线程数 / FD 正常，`Traceback` / `异常` / `池满` / `丢弃任务` / `拒绝覆盖` 为 `0`。
   - 业务大盘：`9router` 分钟级成功率与错误分布（区分 `429` 与自重启/超时引起的 `503`）。
2. **第二层：新逻辑专项验证（按改动机制逐项追踪）**
   - **必查负向副作用指标**（至少观察 10～20 分钟完整窗口）：
     - `trap 线短禁` 触发次数 / 独立 IP 数 vs `异步复测 OK` 比例（排查是否因并发/非出口故障误杀好线）；
     - `duplicate` 槽位撞线次数 & `no_healthy_slot` / `无可用闸口` 次数（排查备槽自毁或抽干）；
     - `/rotate` 真实耗时分布与 `回传超时` / `overloaded`（拿锁前与持锁内下游 API 均须受预算约束）；
     - `/slots` 实时状态（`slot-1~8`）与 `.warp_line_state.json` 新鲜 OK 线数（`fresh_ok <= 120s`）。
   - **必查持久状态与隧道分布**：
     - 任何触及 `H2 colo`、`usque-launch`、`singbox` 配置的改动，必须核对 `.warp/h2/channels.json` 实际 Colo 分布是否偏离 `member_tag` 原始权重（`HKG=24 / LAX=24 / TPE=19 / SJC=17 / SIN=16 / PHX=10` 等），**禁止未经确认将黄金 Colo 平均摊薄到冷门 Colo**。
     - **代码回退时必须同步核对磁盘持久状态**（`.warp/h2/channels.json`、`.warp/h2/colo-rebalance-state.json`、`usque` `config.json`、`singbox-config*.json`），防止旧代码残留的持久状态继续影响回退后的基线。
3. **控制变量与运维纪律**
   - 一次只合入一个独立机制，跑够完整观测窗口并完成上述两层验证后再推进下一批。
   - **未经用户明确同意，严禁擅自执行 `systemctl restart` 或静默改动线上拓扑。**
