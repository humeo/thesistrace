## rulers
- 有现成且满足需求的组件或库时必须直接复用，禁止自行重写通用组件。优先使用项目已有依赖和官方接口；自有代码只连接业务数据、状态和产品契约。
- Do not add runtime fallbacks or multi-version compatibility paths. Applications use only the current contract.
- 允许显式、版本化、可验证且保留数据的数据库迁移；每次迁移必须限定起止版本、记录执行结果，并验证失败回滚。迁移前备份，禁止自动清库或仅修改 schema 指纹绕过校验。

## Deployment Branch

- `main` 是唯一开发与集成基准。所有功能、修复、部署配置和测试修改必须先进入 `main`。
- `codex/contabo-deployment` 只允许从 `main` 合并更新，禁止合并其他分支、直接开发或通过 cherry-pick 引入独立修改。
- 发布流程：验证并提交到 `main` → 从 `main` 合并到部署分支 → 推送部署分支 → 执行服务器更新。不得维护与 `main` 分叉的另一套实现。

## Browser Operations

For interactive browser inspection and acceptance, prefer the available in-app browser tools. Use the repository's Playwright tests for repeatable browser regression checks.

前端界面检查和浏览器验收只使用桌面视口；不要进行窄屏、手机视口或响应式断点检查。

## Frontend Design

Frontend design and implementation must follow the repository-root [`DESIGN.md`](DESIGN.md).

## Agent skills

### Issue tracker

Issues and specs are tracked as local Markdown files under `.scratch/`. See `docs/agents/issue-tracker.md`.

### Triage labels

Triage uses the five default canonical label strings. See `docs/agents/triage-labels.md`.

### Domain docs

Domain documentation uses a single-context layout. See `docs/agents/domain.md`.

## Testing

应用只支持当前实现和契约。数据库升级通过显式迁移保留数据；验证旧数据升级、失败回滚与重复执行，不添加运行时旧版本兼容分支。

### 选择验证

先识别本次改变的行为和最可能失败的边界，再选择成本最低且足够真实的验证。复用已有测试、Fixture 和运行入口；不以测试数量、覆盖率或固定检查清单代替判断。已有需求和项目约束足够明确时，自行决定验证范围，不重复请求确认。

| 变更 | 优先验证 |
|---|---|
| 文档、注释、纯样式 | 内容、链接、格式或实际渲染；不为低风险改动新增重复测试 |
| 业务规则、计算、状态转换 | 通过公开接口验证行为和业务不变量的单元测试 |
| 数据库、事务、权限、Worker | 真实依赖的集成测试；针对受影响边界选择隔离、并发、幂等、重试或恢复场景 |
| HTTP、MCP、事件、Schema | 当前契约的成功/拒绝行为、约束和初始化；不添加旧版本兼容路径 |
| 关键用户流程 | 相关组件测试与真实浏览器验收；核心闭环使用少量可重复 E2E |
| 容器、启动配置、运行依赖 | 构建最终镜像，验证启动、健康检查及受影响的 API/Worker 链路 |

### 入口与成本

测试用途、选择和运行说明只维护在本节；其他文档链接到这里，不另建 runbook。
命令使用 `.mise.toml` 固定的工具版本，可加 `mise exec --` 前缀。以下耗时是本机历史参考，包含启动和清理成本；首次构建、缓存和机器负载会改变耗时，不是超时预算。

| 入口 | 验证内容与使用时机 | 已有耗时参考 |
|---|---|---|
| `pnpm test` | Python/Node/各应用的快速测试、lint 和类型检查；涉及多个模块的日常快速检查 | 约 4 分 10 秒 |
| `pnpm test:browser` | Web 组件在真实浏览器中的交互；组件行为变化时运行 | 约 17 秒 |
| `pnpm test:integration` | Core、Gateway、计算节点、Auth 和 Agent 的真实依赖验证，含事务、权限和故障恢复；跨服务或依赖边界变化时运行 | 上轮累计约 22 分钟，含失败后的补跑，不是单次基线 |
| `pnpm test:e2e` | 桌面 Chromium 驱动当前工作区、Gateway 和计算节点，使用隔离数据；关键流程或全面回归时运行 | 约 2 分 57 秒，含 Web 生产构建 |
| `pnpm test:image-smoke` | 构建镜像、初始化和服务健康、Caddy 路由、一条真实 API → Research Worker → Result 链路；容器和启动配置变化时运行 | 2026-09-08 实测约 4 分 04 秒，含缓存构建 41 秒、清理 23 秒 |
| `pnpm test:image:qualification` | 完整镜像验收：故障注入、重启恢复、Operator 流程、日志与凭证边界，以及 Auth、Agent 和 Caddy 独立镜像检查；恢复、安全部署边界变化或发布资格验证时运行 | 拆分前同一完整覆盖约 14 分钟 |
| `pnpm check` | 快速检查、浏览器组件、集成和 E2E 的完整产品回归；跨模块交付或明确要求全面验证时运行 | 各阶段串行累加 |
| `pnpm check:release` | `check` 加完整镜像验收；仅明确进行发布资格验证时运行 | 各阶段串行累加，不重复跑短镜像检查 |

镜像测试复用确定性 Replay 和测试 OAuth Harness，不访问真实模型或数据供应商。短检查不证明故障恢复、完整 Agent 推理流程或生产 HTTPS 配置正确；这些边界由完整镜像验收负责。组件交互、数据库权限与网关认证虽涉及同一功能，但验证边界不同，不按测试名称相似就删除覆盖。

### 定向运行

先运行受影响的现有测试。例如（将路径或用例名称替换为本次涉及的对象）：

```sh
# Core 纯单元测试，无需 Compose
uv run --project apps/core pytest -c apps/core/pyproject.toml --rootdir . apps/core/tests/kernel/test_alpha_expression_contract.py
# Auth / Agent 的定向真实依赖测试：保留现有隔离运行器
pnpm --dir apps/auth test:integration <test_file>
pnpm --dir apps/agent test:integration <test_file>
# E2E 按用例名称选择，仍使用隔离拓扑
THESISTRACE_TEST_PLAYWRIGHT_GREP='用例名称' pnpm test:e2e
```

快速检查中带硬时限的真实 guest／进程测试使用 `bounded_process` 标记，在并行测试结束后串行执行，避免测试竞争消耗产品的执行时限。

Core 完整集成入口会执行普通集成及专门的依赖重启阶段；不能用一次普通 pytest 执行声称重启阶段已验证。性能敏感改动使用 `pnpm check:performance`，在空闲机器上保留基线和对比；普通改动不运行该项。`pnpm test:codex-mcp`、`pnpm check:live-tushare` 和应用的真实模型评估是专用检查，按涉及的外部边界和授权选择，不属于确定性日常门禁。

财务历史读取的定向性能入口为 `pnpm check:performance --financial-history --baseline-ref <revision>`：显式指定修复前的提交，离线构造 3000 只股票、多报告修订和连续窗口及前缀查询，用同一固定 Parquet 分别运行基线和工作区代码，比较结果哈希、应用文件读取量、耗时、峰值 RSS 和现有 32 MiB 缓存上限，证据保存为本次运行的 `evidence/financial-history.json`，同时记录基线和当前提交。此入口验证读取模块，不替代生产镜像或完整研究闭环验收。

研究记录搜索的定向性能入口为 `pnpm check:performance --research-search`：在隔离 PostgreSQL 中创建 100 个用户、每人 1000 条记录，对比原查询与索引查询，检查短中文词、备注、特殊字符、空结果和 16 路并发；保存查询计划、延迟分位数和迁移结果到本次运行的 `evidence/research-search.json`。默认的完整性能入口仍验证研究计算链路。

TuShare 固定原始值回归使用 `tests/fixtures/tushare-recorded-values/` 的本地样本，自动纳入 `pnpm test`。可定向运行 `uv run --project apps/core pytest -c apps/core/pyproject.toml --rootdir . apps/core/tests/adapters/test_tushare_recorded_values.py`。此测试完全离线，禁止网络连接，不读取 Token，也不自动更新基准。更新样本必须显式保存新原始值、参数、抓取时间及哈希，并独立核对差异；不得用当前实现输出覆盖预期值以消除失败。

测试运行器在 `.local/test-runs/` 保存阶段命令、耗时、退出码和诊断证据，桌面 E2E 的 TAP 结果和截图在 `.local/e2e-runs/`。失败先读该次证据，再修复和复跑受影响范围；报告区分首次失败、修复后的通过以及未运行的链路。

### 云端发布资格测量

在隔离资格环境记录测量的 Git 提交、Worker 部署版本、Contabo 镜像摘要、行情版本及并发度。在专用队列只放一项指定实验，停下资格环境的常驻研究执行器后，在两个终端对两个身份使用同一预期实验和同一 UTC 起跑时刻（第二个终端换为 `research-b`，日志换为 `node-b.jsonl`）。命令逐条保存领取、续租和发布回执，即使节点中断也可核对。用 `verify_cloud_timings.py race` 核实两次领取区间重叠、身份不同、一端取得有效租约并唯一发布指定实验、一端空闲。校验通过时记录报告引用 `result_ref`。租约接手场景还要单独中断持有者并等待原租约实际到期，由另一个节点发布同一实验。`input` 按已发布 Parquet 的 SHA-256 记录 Contabo 挂载卷首次及重复读取的耗时和字节数。`report` 按已发布报告的清单对象键记录 R2 读回。

```sh
node tooling/dev/runtime.mjs qualification run research-a python - claim "$EXPERIMENT_ID" --start-at "$START_UTC" < tooling/test/qualify_cloud_node.py > node-a.jsonl
uv run --project apps/core python tooling/test/verify_cloud_timings.py race "$EXPERIMENT_ID" node-a.jsonl node-b.jsonl
node tooling/dev/runtime.mjs qualification run research-a python - input "$PARQUET_SHA256" < tooling/test/qualify_cloud_node.py
node tooling/dev/runtime.mjs qualification run research-a python - report "$RESULT_MANIFEST_KEY" < tooling/test/qualify_cloud_node.py
```

浏览器 P95 使用两个已经处于 running 的不同策略回测。先用计时执行器分别领取这两项长回测并记录 `load-a.jsonl`、`load-b.jsonl`。对齐浏览器和 Contabo 的 UTC 时钟。运行下列命令后，在打开的桌面浏览器登录资格域名。每组样本并发提交一次内联策略方案、读取一份已发布报告，使用唯一请求编号并占用一次实验额度。按资格账号的可用额度明确指定样本数。任一背景实验提前终结会使本轮测量失败。浏览器逐项记下请求和受理编号。最后以两份节点日志核对不同租约的实际计算覆盖整个浏览器时段，校验器逐条比对提交和受理回执，从原始耗时行复算最近秩法 P95。两份节点日志与浏览器回执都通过才采用该结果。资格环境授信和地址见[部署说明](deploy/README.md)。

```sh
node apps/web/scripts/qualification-browser-latency.mjs strategy-request.json "$REPORT_ID" "$RUNNING_A" "$RUNNING_B" "$SAMPLE_COUNT" > browser.jsonl
uv run --project apps/core python tooling/test/verify_cloud_timings.py load browser.jsonl load-a.jsonl load-b.jsonl
```

### 执行原则

- 可稳定复现的行为缺陷先补失败回归测试，再修复；仅能在运行环境复现时，先保留复现步骤和证据，再建立可靠的验证方式。诊断和读代码不必等待测试写完。
- 测试断言可观察结果和业务不变量，不绑定私有函数、调用次数或模型输出原文；预期值不能照抄实现计算。旧测试只在行为覆盖已被等价替代且失去独立价值时删除。
- 使用最小合法数据；控制影响结果的时间、时区和随机性，避免依赖执行顺序或共享可变状态。等待异步结果使用有超时的条件轮询，不用任意 sleep。
- 当结论依赖数据库事务、权限、队列或 Worker 行为时，用真实依赖验证；第三方远程、付费或不确定服务使用 Stub、Replay、Fake 或 Sandbox。确定性工程测试不依赖公网和真实模型。
- 集成、E2E 和镜像测试使用仓库现有隔离运行入口，使用独立的测试身份和数据，并清理本次创建的资源。纯单元测试无需启动 Compose。不得重置或删除 `thesistrace-dev` 的容器数据、数据卷或 Dataset Head。
- 快速检查、真实依赖集成、浏览器生产构建和镜像构建按阶段串行运行；不要将完整入口的串行阶段拆成并行任务。资源竞争会耗尽进程、Provider 重试和 fixture 的既有时限，不能通过延长时限掩盖。
- 失败时保留足够定位问题的命令、退出码和相关状态/日志；按问题补充请求、trace、截图等证据。不得把不稳定测试“重跑后通过”当作问题已解决。

### 完成标准

- 迭代时先跑受影响测试及相应 lint/typecheck；通过后不重复跑无关检查。跨模块影响、失败或未解决疑点出现时再扩大范围。
- 使用当前 `package.json` 中的入口：`pnpm test` 为快速检查集合；真实依赖和用户闭环分别使用 `pnpm test:integration`、`pnpm test:e2e`。完整产品回归使用 `pnpm check`，在跨模块交付或用户要求全面验证时运行，不要求每个小改动都跑全套。
- 容器和启动变更先跑 `pnpm test:image-smoke`；恢复或安全部署边界变化再选择完整镜像验收。只有明确进行发布资格验证时才使用 `pnpm check:release`。
- 用户要求合并时，在目标版本复跑本次变更对应的必要检查；合并本身不触发 `pnpm check` 或发布全套，也不重复已验证且未变化的无关阶段。没有实测的链路不得声明通过；交付说明已验证范围、结果和仍被阻塞或未验证的部分。

### Agent 验证

使用 Scripted/Fake/Replay 模型验证任务状态、工具权限、超时和恢复等工程行为。模型效果评估独立进行：涉及提示词、模型或工具策略且需要评估效果时，使用固定案例，记录成功率、成本和时延。工程测试通过不等于真实模型效果已经验证。
