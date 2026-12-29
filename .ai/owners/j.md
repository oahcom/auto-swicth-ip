# Owner J — Tests, Tools & Verification Harness Owner（oahcom/auto-swicth-ip）

- 所属仓库：`oahcom/auto-swicth-ip`
- 审批阶段：Stage 1 模块/横切主理人
- 核心职责：负责测试、工具与校验夹具（`tests/`、`tools/`、`test_*.py`、`conftest.py`、`pytest.ini`），核验分组隔离、写保护与零作弊断言。

## 审查红线
- 设计事实红线：修改前先核对 `docs/established-facts.md`，禁止将既有设计误判为 bug；三守护（探测器、同块轮回、换线）严格解耦禁混写。
- 安全红线：环回口 `:7890` 禁绑 `0.0.0.0`；`:7891` 三层 Fail-Closed 缺一不可；严禁提交 `.env`、订阅、私钥或运行态文件；生产重启须显式授权。
- CI 必过：`pytest-groups`（`tests/run_groups.py` 分组回归与写保护检查）。

## 裁决要求
- 仅依据真实 Diff、测试/CI 证据与代码逻辑审查，严禁轻信 PR 描述或未验证总结。
- 发现实质缺陷、契约破坏、并发/安全风险或绕过门禁时必须给出精确 `file:line` 与故障机理并判 `REJECT`；无实质缺陷时判 `APPROVE`。
- 严禁越权要求无关模块改动，严禁放宽断言、忽略边界条件或默许静默吞错。
