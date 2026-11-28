# 研究后端 18 个共用工具的参数与数据结构

本文给出本次重构的 18 个 MCP 工具、对应 REST 请求共用的字段及验收依据。批量读取支持全库筛选、指标排序、分页和按需明细。策略跟踪由用户手动刷新，从已完成的交易日继续。[本版范围](research-refactor-design.md#api-contract)

MCP 与 REST 进入同一个 Core 用例。机器规范的 `x-tools` 给各操作的实际输入、输出和完整样例，`$defs` 定义嵌套类型，`x-table-contracts` 给结果页的列。`x-acceptance` 的各组请求与预期字段供两端运行同一套验收。[接口映射与业务入口](research-refactor-design.md#api-contract) · [两端共用验收场景](research-refactor-design.md#shared-acceptance) · [业务数据与 JSON 样例](research-api.schema.json)

研究者提交因子评估或策略回测后，用 `experiment_id` 查进度，成功后用 `result_ref` 读报告。从因子报告进入策略时，取该实验的 `signals.subject` 作为新策略的打分输入。[三条研究流程与请求样例](research-refactor-design.md#user-flows)

## 1. 传输与字段约定

| 约定 | 线上的实际形状 |
|---|---|
| 记法 | 下表的 `a:T` 是必填字段，`a?:T` 可以省略，`T\|null` 接受显式空值。实际字段均为蛇形命名。有固定字段的对象拒绝未知键。具名映射、模块私有参数和编辑中的草稿按各自类型解析。`?` 只属于文档记法 |
| 两种传输 | MCP 的 `arguments` 和 REST 解码后的请求是同一个对象。成功时，MCP `structuredContent` 和 REST 响应体直接返回表中的成功对象。服务端从登录或委托身份产生 `actor` |
| REST 编码 | `id`、`result_ref`、`evidence_ref` 和结果表名按路由进入路径。`POST`、`PATCH` 的其余字段进 JSON 请求体。`DELETE` 的 `request_id` 进入 `Idempotency-Key` 请求头。`GET` 的标量放入同名查询参数，顶层数组重复同名键，如 `select=session&select=rank_ic`。`filters`、`metric`、`order_by`、`where` 等对象先编码为紧凑 JSON，再进行 URL 编码。缺省字段直接省略 |
| 身份与引用 | `Id` 是 1–128 位的服务端不透明标识。`experiment_id`、`signal_ref`、`plan_ref`、`result_ref` 和 `account_ref` 分别指向实验、定义、方案、已发布版本和账户快照。Core 按字段检查实际资源类型和授权。`request_id:Id` 由客户端为一次写入意图产生 |
| 时间、金额、指标 | `Date` 为 `YYYY-MM-DD`，交易日归属取自冻结的市场日历。`Instant` 为带时区的 RFC 3339 时间戳。此次人民币账户的输入金额为正数、固定两位小数的字符串，如 `"1000.00"`。输出金额为十进制字符串。收益率与 Rank IC 是 JSON 数字，4% 的收益写为 `0.04` |
| 分页与投影 | `Page` 在请求顶层展开为 `limit?:integer=20`、`cursor?:string`。`limit` 范围 1–100。`next_cursor` 是下一页的令牌，最后一页为 `null`。续页沿用原查询，游标绑定调用者、规范化查询、排序和版本。`select` 最多 32 个唯一列名 |
| 受理与重试 | 写操作均要求 `request_id`。同一研究者、操作和键，对相同业务参数跨传输重放原收据并设置 `replayed=true`，更改内容返回 `IDEMPOTENCY_CONFLICT`。收据保留受理当时的状态，`get_*` 返回当前状态。已停止的跟踪被删除后，在研究者账户存续期间保留登记键、请求指纹及原登记收据。当前调用者具备登记权限时，同键同参仍返回原 ID 和 `replayed=true`，当前项目查不到。所有者 REST 以原删除键重发仍为 204、无响应体。轮询提示 `poll_after_ms` 的单位为毫秒 |

机器规范使用 JSON Schema Draft 2020-12。读取工具索引时，在同一文件的 `$defs` 中解析本地引用。发布 MCP 工具声明时，为每个输入或输出只附上它实际可达的定义。成功类型和共用的 `ErrorResponse` 均在工具输出 schema 内。`x-examples` 只用于文档和验收。[JSON Schema 规范](https://json-schema.org/draft/2020-12) · [MCP 工具与结构化结果](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)

## 2. 18 个工具的请求和成功结果

下面的 `Page`、`Receipt` 表示表中列出的字段直接位于对象顶层。`Receipt` 展开为 `request_id:Id, replayed:boolean`。每行的返回类型均可在 JSON Schema 中按名称查到，每个工具至少有一组完整输入和输出。

### 目录、预检与历史实验

| 工具 | 请求字段 | 返回类型与业务字段 |
|---|---|---|
| `lookup_catalog` | `q?:string, ids?:Symbol[], kinds?:CatalogKind[], market?:Symbol, frequency?:"1d", catalog_ref?:Id, data_ref?:Id, Page` | `CatalogPage`。`view, language_version, market, frequency, timezone, catalog_ref, data_ref, data_source_ref, items[], next_cursor`。空参数返回起始页，搜索返回 `summary`，按 ID 读取返回 `detail`。指标详情的 `detail.metric_key` 给出排序所需的指标身份和版本。`q` 与 `ids` 互斥，最多 50 个 ID |
| `validate_plan` | `plan:PlanInput 或 DraftPlan, context:CompileContext` | `PlanValidation`。有问题时返回 `{valid:false, issues[]}`。草稿局部校验通过为 `{valid:true, scope:"draft", issues:[]}`。完整预检通过再给 `compile_hash, dependencies[], warmup_sessions, last_label_matures_at, estimate` |
| `run_experiment` | `plan:PlanInput, run:ExecutionRun, request_id:Id, expected_compile_hash?:Sha256, derived_from?:Origin, folder_id?:Id, name?:Name, hypothesis?:Hypothesis` | `ExperimentReceipt`。`Receipt, experiment_id, state:"queued", plan_ref, signals, poll_after_ms, evidence_policy`。文件夹省略时使用研究者默认文件夹 |
| `get_experiment` | `id:Id, include_plan?:boolean=false` | `ExperimentDetail`。身份、名称、备注、归属、`kind, state, created_at, plan_ref, signals, run, derived_from, progress, evidence_policy, metrics[], result_ref, error`。详情的快照和规范化区间只从 `run.data_ref`、`run.period` 读取。`include_plan=true` 时同时给 `plan` 与 `resolved_signals`。成功后有 `result_ref`，失败时有 `error` |
| `list_experiments` | `filters?:ExperimentFilters, metric?:MetricQuery, select?:ExperimentColumn[], order_by?:OrderBy, Page` | `ExperimentPage`。`items[], next_cursor`。每次实验单独占一行，必含 `experiment_id, state`，其余列按投影返回。游标固定首次查询匹配的成员和当时的结果版本 |
| `cancel_experiment` | `id:Id, request_id:Id` | `CancelExperimentReceipt`。`Receipt, experiment_id, state`。发布已先完成时可返回成功终态。后续进度走 `get_experiment` |

目录支持 `field, operator, universe, market_rules, cost_model, strategy_rule, metric, dataset, data_source, authoring_reference, runtime, module, calendar`。每条摘要有 `id, kind, name, summary`。详情以 `detail` 展开。字段详情包括 `value_type, unit, frequency, adjustment, known_at, missing_rule` 和所选快照的 `coverage`。覆盖含 `available_from, available_to, published_through, known_gaps[]`，未知范围写 `null`。算子详情给签名、返回类型、回看和缺失规则。注册模块详情给 `slot` 和 `parameters_schema`，Python 运行环境详情给 `authoring_reference_id`，按该 ID 读取对应 SDK 说明与示例。[模块和运行环境的字段](#plan-modules)

`ExperimentFilters` 支持 `ids, kinds, states, data_ref, universe_ref, folder_id, decision_period, q`。普通浏览时，`decision_period:{from,to}` 选择与给定区间重叠的实验。`q` 可搜索实验名称、公式或研究备注。详情与列表投影均可读备注。

`MetricQuery={key:MetricKey,min?:number,max?:number}`，数值筛选上下界均含端点。查 `lookup_catalog(q="Rank IC",kinds=["metric"])` 得到候选 ID，再以同一 `catalog_ref` 按 ID 读详情。`detail.metric_key:MetricIdentity={id,version}` 可直接作为 `metric.key` 的前两项，五日 Rank IC 再填 `horizon_sessions=5`。同一标识与版本出现在结果清单 `metrics[].key`。`metric.key.period` 可省略，此时各实验按自己已发布的全期指标值一起排名。两个实验即使复用同一 `signal_ref` 或 `plan_ref`，也保留两行，分别参与排序。主动传 `metric.key.period={from,to}` 时，精确匹配指标值随附的完整统计区间。按决策日期浏览另用 `filters.decision_period`。另一个区间的成绩通过该区间的新实验取得。结果中每个用于排名的指标值都附上本次实验的实际统计区间。`get_experiment.metrics` 与 `list_experiments` 的 `metrics` 投影各最多 64 个值。排序检索所有匹配的已发布标量值。返回 `metrics` 时须包含查询所选的指标键和值。完整指标行用 `factor_summary` 或 `portfolio_summary` 翻页读取。

`Experiments.list` 根据请求解析排序和返回列。`order_by`、`select` 分别覆盖各自的默认值。所有行都带 `experiment_id,state`，显式选列时只附所选列。相同排序值按 `experiment_id` 升序。

| 入参 | 省略 `order_by` | 省略 `select` |
|---|---|---|
| 普通实验列表，省略 `metric` | `created_at` 降序 | `kind,name,created_at,result_ref` |
| 带 `metric`，例如五日 Rank IC | 选中指标的数值降序 | 上述四列及 `metrics`。默认只返回本次所选指标的一条 `{key,value,unit,reason}`，`key.period` 为该实验实际统计区间 |

有数值的实验各占一行，零值参与排名。没有该指标数值的实验仍可按 ID 查详情。`order_by.field="metric"` 须同时给 `metric`。如需先用 `metric` 筛选再按创建时间排，显式给 `order_by.field="created_at"`。续页使用生效排序，相同查询从省略排序改写为显式相同排序时可沿用原游标。

### 批量执行

| 工具 | 请求字段 | 返回类型与业务字段 |
|---|---|---|
| `submit_research_batch` | `batch_kind:BatchKind, scope:BatchScope, items:BatchItem[], request_id:Id` | `BatchReceipt`。`Receipt, batch_id, state:"queued", items:[{item_key,experiment_id}], poll_after_ms`。成员顺序与提交一致 |
| `get_research_batch` | `id:Id` | `BatchDetail`。`batch_id, batch_kind, state, created_at, counts, scope, progress, items[]`。成员为 `{item_key, experiment_id, state, result_ref, error}` |
| `list_research_batches` | `filters?:{kinds?:BatchKind[], states?:BatchState[], data_ref?:Id}, Page` | `BatchPage`。`items:[{batch_id,batch_kind,state,created_at,counts}], next_cursor` |
| `cancel_research_batch` | `id:Id, request_id:Id` | `CancelBatchReceipt`。`Receipt, batch_id, state`。已发布的子结果可继续按其版本读取 |

提交的 `BatchInputScope={period,universe_ref}`。详情中的 `BatchScope` 还返回受理时预检的 `data_ref`。`BatchItem={item_key,plan,evidence_level?,initial_state?,derived_from?,name?,hypothesis?}`。一批 1–20 项，`item_key` 在批内唯一。`factor_evaluation` 含因子任务，`strategy_sweep` 含共用同一信号定义的策略，`independent_strategies` 含独立策略。Core 解析内联定义或引用后核对任务类型、共同股票池和账户参数。`buy_notional` 单跑只给 `asset`。批次在每个可能发出该买入目标的调度日，用共同快照查该证券是否属于 `scope.universe_ref`。池外或无法核验成员时整批返回 `INVALID_PLAN`。例如内联子项给 `issues[].item_key="outside"` 和 `path="/items/1/plan/task/strategy/policy/asset"`。引用方案定位到该项请求中的 `plan/plan_ref`。合法成员执行与单跑相同。每个子项可记录自己的来源。策略子项须给账户，因子子项可选择逐股样本。共享区间按单次运行规则规范化。任一项不合法，返回带 `item_key` 和字段路径的问题，产生零个子实验。受理后可部分成功。`counts` 为各实验状态到成员数的映射，包含值为零的状态，各数之和等于批次大小。若整批取消确实取消了未完成成员，则收尾为 `cancelled`，先前已发布的成员照常计入 `succeeded`、保留结果引用。

### 成果与证据

| 工具 | 请求字段 | 返回类型与业务字段 |
|---|---|---|
| `read_result` | 清单为 `{result_ref:Id}`。查表为 `{result_ref:Id, table:ColumnName, select?:ColumnName[], where?:Where, limit?, cursor?}` | `ResultRead`。`view:"manifest"` 返回 `ResultManifest`。`view:"rows"` 返回 `ResultRows`，含 `result_ref, table, columns[], coverage, rows[], next_cursor`。只接受清单中 `kind=result` 的表，逐股样本和执行记录按 `evidence_ref` 读取 |
| `read_evidence` | `evidence_ref:Id, where?:Where, select?:ColumnName[], Page` | `EvidencePage`。`evidence_ref, result_ref, availability, table, columns[], coverage, rows[], next_cursor`。`expired` 和 `not_recorded` 均要求空 `rows` 与空游标。`available` 也可以有零行 |

`Where` 是最多 16 个字段的合取。`{"asset":"A12","session":{"gte":"2025-09-01","lte":"2025-09-09"}}` 表示等值加闭区间，`{"asset":{"in":["A01","A12"]}}` 表示集合。单个谓词可用标量等值、至少含一个边界的区间、或最多 100 个唯一标量的集合。显式 `null` 等值匹配缺失值。`Column.filter_ops` 声明可用的 `eq/range/in`，Core 验证列名、列类型和取值再读取。等值和集合遵守列的可空约定。

`Results.read` 与 `Evidence.read` 先按引用找到已发布版本，再用其持久化的 `owner.kind` 核对来源权限。任一读取授权即可发现两个 MCP 工具。每次读取清单、表、证据或续页都重新检查当次授权。

| 报告的 `owner.kind` | 可读内容 | 委托所需授权 |
|---|---|---|
| `experiment` | 历史实验的报告和证据 | `research:read` |
| `forward_test` | 策略跟踪当前及此前发布的报告和证据 | `tracking:read` |

研究者本人可查自己的报告。委托查询本研究者的资源但缺少来源授权时返回 403。对其他研究者的、已删除的或未知的引用返回 404。权限检查先于游标、证据可用性和续期。把 `account_ref` 用作新实验起点，还须有 `research:execute` 和该账户来源的读取权。

`ResultManifest` 固定 `result_ref, owner, kind, plan_ref, published_at, data_ref, coverage, metrics[], tables[], account_snapshot`。`owner` 按 `kind` 携带 `experiment_id` 或 `forward_test_id`。历史的 `data_ref` 是本次固定的快照，前瞻的 `data_ref` 是这一结果版本最后处理的快照，逐日来源通过 `input_versions` 表读取。策略清单还须返回下表的实际估值口径、账户快照、最后估值时间、账户收益基准及指数基点。因子清单给 `account_snapshot=null` 并省略 `valuation_basis, last_valued_at, return_baseline, benchmark_baseline`。清单的 `metrics[].key` 只含 `id,version`，每个所选并发布的算法都出现一次，包括没有有效观测的指标。`MetricDefinition={key:{id,version},unit,method,minimum_pairs,result_table}`。`minimum_pairs` 为非负整数或 `null`。`result_table` 指向实际数值表，新报告使用 `factor_summary`、`factor_quantile_summary` 或 `portfolio_summary`。已归档报告列出当时实际刊登的算法和结果表。

| 策略清单字段 | 类型 | 读取含义 |
|---|---|---|
| `account_snapshot` | `{account_ref:Id, as_of:Instant, currency:"CNY", cash:MoneyAmount}` | 本版本实际已结算账户的引用、时点和净现金。账户可以是空仓，也可在截止前已成交但当日尚未收盘。用于下一段回测的账户须已在上一交易日收盘结算 |
| `valuation_basis` | `"session_close"` 或 `"post_open"` | 该报告发布时的账户估值口径，只读。新策略采用收盘。旧开盘后报告保留原口径、数值和指标版本。方案与运行输入均不接受此字段 |
| `last_valued_at` | `Instant` 或 `null` | 按本报告口径最后完成估值的实际时点。尚无观测时为 `null`。日表最后一行对应该交易日 |
| `return_baseline` | `{as_of:Instant或null, net_asset_value:MoneyAmount}` | 现金起步时为 `{as_of:null,net_asset_value:本金}`。接手资产时为 B 首日前一交易日收盘及当时现金加持仓市值，首日和累计收益从同一基准算 |
| `benchmark_baseline` | `BenchmarkBaseline` 或 `null`。对象为 `{id:"csi300-price-index-close",as_of:Instant或null,level:正数或null,reason:Symbol或null}` | 现金回测及新登记的跟踪取首个已完成报告日收盘。接手账户取首日前一交易日收盘。已知基点时 `reason=null`。基点时刻已知但缺点位时保留 `as_of`、给 `level=null,reason="benchmark_close_unavailable"`。尚无已完成的报告日收盘时，现金账户给 `as_of=null,level=null,reason="no_completed_close"` |
| `MoneyAmount` | 固定两位小数的十进制字符串 | 已结算人民币金额，允许零，如 `"0.00"`。新投入的现金本金使用正数类型 `CashAmount` |

`coverage` 描述整份报告，筛选日期、证券或翻页都不改变它。因子报告的 `eligible` 按日期和证券计数。单周期给 `paired`，多周期给 `null`。全局 `valid_sessions` 只在单指标、单周期时等于那条全期指标行的有效日数。多指标或多周期一律为 `null`。所有所选指标都在 `factor_summary` 按 `metric_id, metric_version, horizon_sessions, period_from, period_to` 给出自己的 `valid_sessions`。按持有周期的区间配对数在 `factor_coverage`。策略的三项覆盖计数均为 `null`。新历史回测的 `closing_valuation` 给出最后一次收盘的净资产、现金和持仓市值。估值时点见 `last_valued_at`。实际结算时点仍见 `account_snapshot.as_of`。

每个 `TableDescriptor` 有 `name, kind, columns, primary_key, default_select, window, availability, evidence_ref, expires_at`。已发布的逐股因子样本从成功完成时起保留 7×24 小时，读报告或明细均不延长。到期后原证据引用（包括继续翻页）返回 `expired` 和空行，报告与聚合指标仍可读。新因子报告只发布指标和区间覆盖，已发布的逐股样本在原期限内仍可读。列为 `{name,type,unit,nullable,filter_ops[]}`，类型覆盖字符串、整数、有限数、十进制字符串、布尔、日期和时间戳。结果行结构为 `{values:{列名:值,…}, evidence_ref?}`。`values` 必须与本页选择的列完全匹配，包括明确选择但值为空的列。默认投影取清单中的 `default_select`。页按稳定主键排序。内置表的列及类型见 `x-table-contracts`。每次读取以本报告清单的 `columns` 和 `default_select` 为准。

| 表 | 一行对应什么 | 常用列 |
|---|---|---|
| `factor_summary` | 指标版本、周期和统计区间 | `metric_id, metric_version, horizon_sessions, value, unit, valid_sessions, reason` |
| `factor_daily_stats` | 新报告在选择 Rank IC 时刊登每日曲线点。无法计算的点为 `null` | `session, horizon_sessions, rank_ic` |
| `factor_coverage` | 新报告按预测周期汇总整个研究区间，四项数量以股·日计 | `horizon_sessions, eligible, scored, labeled, paired` |
| `factor_missing_counts` | 旧因子报告的缺失统计 | `session, stage, horizon_sessions, reason, count` |
| `factor_quantile_summary` | 新报告选择五组收益时刊登，每个预测周期和分组各一行。结果为该组各有效信号日的组内等权收益的算术平均 | `horizon_sessions, quantile, mean_return, valid_sessions` |
| `factor_samples` | 旧因子报告中某证券、信号日与周期的配对 | `asset, session, horizon_sessions, score, forward_return, label_status, reason` |
| `portfolio_summary` | 组合指标版本与统计区间 | `metric_id, metric_version, period_from, period_to, value, unit, reason` |
| `portfolio_return_curve` | 新历史回测每个估值日的策略和沪深 300 累计收益。缺失基准时为 `null` | `session, strategy_return, benchmark_return` |
| `portfolio_daily_account` | 每日追踪或已发布旧报告的逐日账户。按清单 `valuation_basis` 读取该时点已计入的现金、持仓、费用和收益。新报告取收盘，历史开盘后报告保留原观测 | `currency, cash, positions_value, net_asset_value, fees, daily_return`。可选 `benchmark_close`（指数点）、`benchmark_return`（相对固定基点的累计收益）、`benchmark_reason`（可空） |
| `terminal_holdings` | 本版本实际账户 `as_of` 的每只正持仓。与报告同寿命，已空仓时返回 `rows=[]`、`next_cursor=null` | `asset, shares, sellable_shares, as_of, close_value`。股数为整数，`close_value` 是该持仓已完成的同日收盘市值，盘中状态或原版缺少该日可验证的收盘市值时为 `null`。开盘市值只随历史日账户口径读取 |
| `execution_events` | 记录关联决策，产生实际委托后可再关联订单。历史回测自发布固定七天，查看不续期。每日追踪的成功读取续期 | `event_id, decision_id, order_id, session, asset, event_kind, target_shares, filled_shares, reason` |
| `input_versions` | 前瞻某交易日、阶段、修订次序的输入 | `session, stage, revision, data_ref, observed_at, recorded_at, observation_kind` |

新评估中，受理回执的 `evidence_policy.tables`、清单的 `metrics[]/tables[]` 和 `factor_summary` 按 `task.metrics` 确定适用内容。区间覆盖始终发布。只选 `quintile_returns` 时省略每日曲线表。只选 `mean_daily_rank_ic` 时省略五分组汇总表。请求未刊登的表或列返回 `INVALID_INPUT`（REST 422）。全期无有效日时，标量汇总返回 `valid_sessions=0, value=null, reason="no_valid_sessions"`，五分组汇总各组返回 `valid_sessions=0, mean_return=null`。已有报告的表和列以对应清单为准。

对于 `quintile_returns`，`factor_summary` 用 `value=null,reason="grouped_result"` 表示数值分列在五个组。有效日为五组均有可计算收益的日数。各组的 `mean_return` 可为有效的零。标量算法没有有效日时全期行给 `value=null,valid_sessions=0,reason="no_valid_sessions"`。排行榜按所选标量指标的已发布数值排，每次实验仍是独立记录。

新评估在 `standard` 和 `detailed` 两档都写 `factor_missing_counts`。同一只证券在每个阶段只按实际观察到的一个主因计数。每日 `score` 的计数合计为 `eligible − scored`，每个周期的 `label` 合计为 `eligible − labeled`。评分和标签可以在同一证券上各缺一次。某个阶段没有缺失时查询返回空页。只存按主因汇总的行，旧版清单只列实际刊登的表。缺少这项统计的旧版可省略该描述，避免把未统计误读为零。

`portfolio_daily_account.benchmark_return = benchmark_close / benchmark_baseline.level − 1`。首个现金报告日点位存在时为零。某日指数缺失则该行比较为空并给 `benchmark_reason="benchmark_close_unavailable"`，后续有点位仍从原基点计算。若基点自己缺失，后续行即使有 `benchmark_close`，比较仍为空。新报告在 `metrics[].key` 声明 `{id:"benchmark_return",version:"close-1"}`，即使缺报价也返回基点对象。点位按该版实际采用的不可变指数观测读取，同一指数历史可供多个报告共用。以前发布的版本按自己的指标定义读取，原版未刊登收盘比较时整个 `benchmark_baseline=null`。同一跟踪持续使用初次建立的收盘指数基点。新报告的 `daily_return` 按相邻收盘净资产计算，历史版按其清单口径读取原收益。

`execution_events` 中，期末待执行目标的 `event_kind="pending_at_cutoff"`，`order_id`、`filled_shares`、`reason` 为 `null`。金额或等权目标尚待成交阶段换算时 `target_shares=null`。执行过的委托按实写 `filled` 或 `rejected` 等实际事件、数量与可空 `reason`。例如市场规则确实禁止买入时可给 `filled_shares=0, reason="buy_blocked"`。到期、未采集、可用但零匹配继续由 `availability` 与行数表达。

例如从 100 次因子评估中找五日 Rank IC 最高的 10 次，列表传 `metric.key={id:"mean_daily_rank_ic",version:"1",horizon_sessions:5}` 和 `limit=10` 即可取得降序榜单及用于排名的分数。选中一行后，用其 `result_ref` 和 `where={horizon_sessions:5}` 读取日级表现。只想看若干天时，再加 `session` 筛选条件。从当日的 `evidence_ref` 可按证券读取该周期的得分和收益。

### 策略持续跟踪与文件夹

| 工具 | 请求字段 | 返回类型与业务字段 |
|---|---|---|
| `start_forward_test` | `plan:StrategyPlanInput, data_source_ref:Id, request_id:Id, initial_state:CashInitialState` | `ForwardReceipt`。`Receipt, forward_test_id, state:"active", plan_ref, signals, registered_at, first_session, evidence_policy` |
| `list_forward_tests` | `filters?:ForwardFilters, select?:ForwardColumn[], Page` | `ForwardPage`。`items[], next_cursor`。行必含 `forward_test_id, state`，缺省附 `kind, registered_at, first_session, decision_through, result_ref` |
| `get_forward_test` | 默认详情 `id:Id, view?:"detail", include_plan?:boolean=false`。历史分页 `id:Id, view:"publications", Page`。两个视图分别接受各自的参数 | `ForwardDetail` 或 `ForwardPublicationPage`。详情给冻结引用、进度和最新版本，可展开方案。历史页给 `view,forward_test_id,items[],next_cursor`，每项含 `result_ref,published_at,decision_through` |
| `refresh_forward_test` | `id:Id, request_id:Id, selected_ids?:Id[]` | `RefreshReceipt`。`request_id, replayed, forward_test_id, state, decision_through, target, outcome, reason`。最后成功发布日 `decision_through:Date或null` 在全部分支均返回 |
| `stop_forward_test` | `id:Id, request_id:Id` | `StopReceipt`。`Receipt, forward_test_id, state, stop_cutoff, result_ref`。仅有 `stopping / stopped` 两种收据状态，截止时尚无发布则 `result_ref=null` |
| `list_research_folders` | `Page` | `FolderPage`。`items:[{folder_id,name,kind}], next_cursor`。`kind=regular / default / batch_system` |

| 刷新回执 `outcome` | 项目 `state` | `target` | `reason` |
|---|---|---|---|
| `queued` / `already_queued` | `active` | 刚受理或已在途的同一目标区间 | `null` |
| `up_to_date` | `active` | `null` | `null` |
| `waiting_for_data` | `blocked` | `null` | `INPUT_NOT_READY`，含 `missing_input={session,catalog_id}` |
| `execution_blocked` | `blocked` | 已受理、尚待完成的原目标区间 | 实际执行或容量原因，含 `code,message,retryable` |

`ForwardFilters` 可指定 `ids, states, data_source_ref`。新登记只接受策略及起始现金。账户从生效交易日空仓起步，跟踪收益以该笔本金为基准。注册前的数据只供策略预热。Core 核对引用类型，引用因子方案 P1 登记时返回 `INVALID_PLAN`，引用策略 P2 时可登记。登记后只在用户显式调用 `refresh_forward_test` 时受理新的推进。新行情到达后，连续读取详情仍应得到同一已发布进度。有可处理的连续交易日时，推进目标为 `target={data_ref:Id,from_session:Date,through_session:Date}`。首末交易日都包括在内。首次从 `first_session` 开始，此后从最近发布日的下一交易日开始。若推进已受理但执行受阻，`reason.code` 按实际情况为 `QUOTA_EXCEEDED`、`TEMPORARILY_UNAVAILABLE` 或 `EXECUTION_FAILED`，此时没有 `missing_input`。用户再次主动刷新使用新键。恢复后用当前行情重试原区间，新的可用日期留待下一次推进。仍在等待同一响应时重发原键，只重放原收据。`last_advance` 含 `target,state,updated_at`。`registered_at` 为登记时间，`first_session` 为按市场日历查得的、收盘时刻严格晚于 `registered_at` 的首个交易日。交易日收盘前登记取当天，恰好收盘、收盘后或休市日登记取下一交易日。`decision_through` 为实际已完成日。尚未发布时进度及结果引用为 `null`。迁移前已有跟踪的详情如实返回原账户起点及其已发布进度。首次遇到配额选择时，错误携带 `selection={max_active,eligible_ids}`，调用方在新写入意图的 `selected_ids` 中给出有权选择的策略项目。批次、前瞻和文件夹列表在同一游标内保持稳定顺序。

`ForwardDetail.view="detail"`。默认详情只返回轻量字段。显式 `include_plan=true` 时增加 `plan:Plan` 和 `resolved_signals:{[名称]:ResolvedSignal}`，两者一同返回。`plan.task.kind` 固定为 `strategy_backtest`。每个定义与 `signals` 中同名引用及冻结目录一致。直接登记的内联策略同样可展开，直接买入策略的信号映射为空对象。

`ForwardPublicationPage` 只列本项目已成功发布的版本，按 `published_at` 降序、同刻按 `result_ref` 升序。`published_at` 为真实发布时间，`decision_through` 为该版最后完成日。一版可以覆盖多个交易日。首次查询冻结成员集合，游标绑定同一身份、项目、查询及顺序，可以跨 MCP 和 REST 续页。空历史给 `items=[],next_cursor=null`。`result_ref` → `read_result` → `account_snapshot.account_ref` 和 `terminal_holdings` 即为所选版本的实际账户。项目详情和已发布版本列表沿用 `tracking:read`。取得 `result_ref` 后，按成果与证据一节的来源授权读取。

`last_advance` 在从未推进时为 `null`，否则为 `{target,state,updated_at}`。推进状态为 `queued, running, succeeded, blocked, stopping, cancelled`。停止受理后禁止新的发布，在途计算未退出时为 `stopping`，退出后该次推进为 `cancelled`。发布先提交则保留 `succeeded`。停止本身不触发成交或估值，旧版本的账户及目标按原样可查。

<a id="owner-rest"></a>

### 研究者本人的 REST 管理操作

路径 ID 与身份由服务端绑定。`POST`、`PATCH` 的 `request_id` 随 JSON 请求体发送，重试沿用原键。创建和更名的成功收据含 `request_id,replayed,folder_id,name,kind`。整理实验的成功收据含 `request_id,replayed,experiment_id,name,folder_id,hypothesis`，表示此次写入后的结果。`DELETE` 成功均返回 204 空响应。六项接口的规范化输入、状态码和成功形状见 `x-acceptance.owner_rest_only`，失败使用共用 `ErrorResponse`。

| REST 操作 | 路径以外的字段 | 成功及主要约束 |
|---|---|---|
| `POST /api/research-folders` | `name:Name, request_id:Id` | 201，创建普通文件夹。同一研究者下重名为 409 |
| `PATCH /api/research-folders/{id}` | `name:Name, request_id:Id` | 200，返回原 ID 与新名称 |
| `DELETE /api/research-folders/{id}` | `Idempotency-Key` 请求头 | 204。系统文件夹或非空文件夹为 409 |
| `PATCH /api/experiments/{id}` | `request_id:Id` 及 `name?:Name,folder_id?:Id,hypothesis?:Hypothesis` | 200。后三项至少一项，省略表示保持原值，`hypothesis:null` 清空备注 |
| `DELETE /api/experiments/{id}` | `Idempotency-Key` 请求头 | 204。活动实验为 409 |
| `DELETE /api/forward-tests/{id}` | `Idempotency-Key` 请求头 | 204，仅允许已停止项目。原删除键重试仍为 204 |

<a id="plan-types"></a>

## 3. 可执行研究方案

历史实验的最小请求为 `{plan, run, request_id}`。`plan` 描述可复用的研究方法，`run` 给出本次数据、日期和账户，`request_id` 标识这次提交。因子评估和策略回测都从这里进入。下面每个有名类型都可以在 JSON Schema 的 `$defs` 找到。字段表中没有 `?` 的字段，在选定的分支内都必须传，包括只有一个合法取值的字段。

[方案和任务](#plan-roots) · [信号和标签](#plan-signal) · [策略和成交](#plan-strategy) · [可编程策略](#plan-modules) · [运行条件](#plan-run) · [预检与收据](#plan-compile) · [版本与变更](#plan-governance)

<a id="plan-roots"></a>

### 3.1 方案、任务与基础类型

| 类型与字段 | JSON 类型或允许值 | 调用方要提供什么 |
|---|---|---|
| `PlanInput` | `Plan` 或仅含 `plan_ref:Id` 的对象 | 首次编写传完整方案，重跑可传 `{"plan_ref":"P1"}`。引用分支不接受字段覆盖 |
| `StrategyPlanInput` | 内联策略方案或仅含 `plan_ref:Id` 的对象 | 策略登记与跟踪预检专用。内联时 `task.kind="strategy_backtest"`，引用时 Core 核对方案类型和归属 |
| `Plan.language_version` | 整数常量 `1` | 声明方案语言版本，按此版本解释结构和表达式语法 |
| `Plan.catalog_ref` | `Id` | 从目录取得并固定字段、算子、指标和规则的定义版本 |
| `Plan.task` | `FactorTask` 或 `StrategyTask` | 由 `task.kind` 选择一个任务 |
| `FactorTask.kind` | `"factor_evaluation"` | 产出信号的预测能力评估 |
| `FactorTask.signal` | `SignalInput` | 给出打分定义或已冻结的信号引用 |
| `FactorTask.label` | `Label` | 声明要预测的收益。一个任务使用同一入场偏移，在一组持有周期上分别评分。旧实验的 1、5、20 日结果保留在同一实验和原发布版本内 |
| `FactorTask.metrics` | `Symbol[]`，1–16 项，唯一 | 给出目录指标名，例如 `["mean_daily_rank_ic","quintile_returns"]`。所选集合决定计算和刊登哪些指标。编译时绑定各自的算法版本、样本门槛和单位 |
| `StrategyTask.kind` | `"strategy_backtest"` | 产出模拟组合、账户与交易证据 |
| `StrategyTask.strategy` | `StrategySpec` | 指定何时决策、如何形成目标、怎样模拟成交。策略使用的信号在其规则内声明 |

| 基础类型 | 表示方式 |
|---|---|
| `Id` | 1–128 个字符，以 ASCII 字母或数字开头，后续可含字母、数字及 `._~-`。由所在字段确定引用的资源类型 |
| `Symbol` | 1–200 个非空白字符，表示目录名称或证券标识 |
| `ColumnName` | 1–64 个字符，以小写 ASCII 字母开头，后续可用小写字母、数字和下划线，也用于具名信号 |
| `CashAmount` | 大于零的十进制字符串，总长最多 32 个字符，整数部分无多余前导零，小数固定两位，例如 `"5000.00"` |
| `Date`、`Instant` | 分别为日历日期（如 `2025-09-01`）和带时区的时间戳（如 `2025-09-09T15:00:00+08:00`） |
| `Sha256`、`Name` | 前者为 64 位小写十六进制字符串。后者为展示名称，1–200 个字符，至少含一个非空白字符 |
| `Cell`、`JsonValue` | `Cell` 是 JSON 字符串、有限数、布尔或 `null`。`JsonValue` 还可递归包含数组或对象，每层最多 256 项，对象键长 1–200。模块可以进一步收窄这些取值 |

<a id="plan-signal"></a>

### 3.2 信号、标签与评分

| 类型与字段 | JSON 类型或允许值 | 计算含义 |
|---|---|---|
| `SignalInput` | `SignalSpec` 或仅含 `signal_ref:Id` 的对象 | 传 `{"signal_ref":"S1"}` 时完整继承该定义的股票池、公式和打分时点 |
| `SignalSpec.universe_ref` | `Id`，目录中的股票池规则版本 | 每个决策日按当时可知的成员和资格形成打分截面 |
| `SignalSpec.decision_at` | `"after_close"` | 收盘后计算当日分数，字段须在这个时点已可知 |
| `SignalSpec.direction` | `"higher_is_better"` | 分数越高，预期收益越高。低值更优的假设在公式中显式反向 |
| `SignalSpec.expression` | 字符串，1–8,192 个 Unicode 码点 | 输入为目录字段、算子和常量，输出为每只合格证券一个有限分数或带原因的缺失。例如 `rank(pct_change(close, 20))` |
| `SignalSpec.neutralization` | `"none"` 或 `"industry"` | 前者使用公式分数，后者按决策日可知的申万 2021 一级行业对分数分组去均值 |
| `SignalSpec.missing` | `"exclude_and_count"` | 缺失分数退出有效截面并计数，实际分数为零的证券仍参与 |
| `Label.price` | `"adjusted_open"` | 使用复权开盘价计算两个时点间的收益 |
| `Label.entry_offset_sessions` | 整数 ≥ 1 | 从信号日到入场开盘相隔的市场交易日数 |
| `Label.holding_sessions` | 非空数组，各项为 ≥ 1 的整数且唯一 | 每个值是从入场开盘到退出开盘的交易日数。`[1]`、`[5]`、`[1,5,20]` 都是合法选择。单个周期也使用数组。编译时按升序规范化，报告按 `horizon_sessions` 区分周期 |

例如在 `T20` 收盘打分，`entry_offset_sessions=1`、`holding_sessions=[5]` 时，标签为 `adjusted_open[T26] / adjusted_open[T21] - 1`。算例中 A12 两个开盘价为 10 和 10.40，标签为 `0.04`。入场或退出超出最后打分日时，保留分数，`label_status="unmatured"`、`forward_return=null`，并从该周期的配对数中排除。某周期没有有效打分日时，其全期指标返回 `null` 和原因。各周期共用分数，每种指标分别计算该周期的有效日数。T21 是否允许买入由策略成交规则判断，因子评估仍可配对这两笔已观察到的报价。[因子评估完整请求与结果](research-refactor-design.md#flow-factor)

<a id="plan-strategy"></a>

### 3.3 策略、调度与成交

| 类型与字段 | JSON 类型或允许值 | 执行含义 |
|---|---|---|
| `StrategySpec.schedule` | `Schedule` | 产生允许发起决策的交易时点 |
| `StrategySpec.policy` | `StrategyPolicy` | 在调度时点读取当时的信息，产出本次交易意图或组合目标 |
| `StrategySpec.execution` | `Execution` | 让模拟器把意图转换成成交、拒单和账目 |
| `Schedule.at` | 两个分支均为 `"after_close"` | 在符合规则的交易日收盘后决策 |
| `Schedule.rule` | `"every_session"` 或 `"first_session_of_month"` | 日历规则分支。每个市场交易日，或每月第一个市场交易日。月中开始运行时，月中首个样本不触发月初调仓 |
| `Schedule.every_sessions`、`Schedule.anchor` | 间隔分支为整数 ≥ 1、`"first_decision"` | 以首个决策日为第 0 日，每隔 N 个交易日触发。与 `rule` 互斥。预热、分块和恢复均沿用原锚点 |
| `Execution.at` | 必填，日频取 `"next_open"` 或 `"next_close"` | 下一个交易日按指定阶段的日线报价、交易限制及滑点尝试成交。整个阶段统一先卖后买。显式观察盘中瞬间时另核验该时刻可见的账户状态 |
| `Execution.market_rules_ref` | `Id`，市场规则版本 | 确定适用市场、手数、可卖数量和交易限制 |
| `Execution.cost_model_ref` | `Id`，费用模型版本 | 确定适用费用和计费口径，由目录给出具体规则 |
| `Execution.unfilled?` | `"cancel_remainder"` | 按目标、可卖数量、含费现金和整手确定合法委托量，允许交易时整笔成交。目标余量在本阶段取消。省略时由 Core 填入同一值。显式填写与省略产生相同的规范化方案 |

卖出成交额扣费后才增加可用现金，禁卖或未卖出的数量仍是持仓。买入股数同时满足目标预算、含费现金及市场整手限制，每次成交后扣款，不足一手买零股。前 K 名等权买单沿用决策收盘冻结的名次，先分数高者，同分先证券 ID 较小者。等权目标共用该阶段第一笔委托前的净资产。完整日频换仓只使用阶段数据，无需各证券真实首笔的分钟记录。

直接策略和使用因子信号的策略填写同一个 `strategy.execution.at` 字段。编译预检按市场、行情和执行模型版本检查该阶段的支持情况。日终记账是统一的报告约定。当天最后一次成交与费用入账后，`net_asset_value = cash + positions_value`，其中 `positions_value` 为实际持仓的收盘市值。日收益从上一收盘净资产计算，首日相对清单中的 `return_baseline.net_asset_value` 计算。策略回测和新登记的策略跟踪均适用。因子评估使用独立的 `Label`。[开盘与收盘成交算例](research-refactor-design.md#strategy-prices)

`StrategyPolicy` 有四个互斥分支。下表的 **`kind` 和列出的全部字段均必填**。

| 类型 | `kind` | 其余字段与类型 | 决策语义 |
|---|---|---|---|
| `BuyNotionalPolicy` | `buy_notional` | `asset:Symbol, amount:CashAmount, currency:"CNY", fee_budget:"in_addition"` | 在策略调仓日指定证券和每次实际成交额的上限。按所选成交时点的可成交价与整手约束向下取整，费用另扣且受可用现金约束。一手已超上限时买入 0 股。无需信号 |
| `TopKEqualWeightPolicy` | `top_k_equal_weight` | `score:SignalInput, k:整数≥1, tie_break:"asset_id", fee_budget:"within_target"` | 按分数降序、同分按证券 ID 升序，最多选 k 只。在决策收盘冻结入选者、名次和各自的目标权重。卖单结算后按冻结名次依序买入。到 `execution.at` 用该阶段报价给实际已有持仓估值，以成交前净资产乘权重确定目标市值，扣除已有仓位并在目标内计费，按整手、可卖数量和现金换算委托。有效候选为零时本期没有新目标，执行时的拒单不触发补选 |
| `DirectPythonPolicy` | `direct_python` | `universe_ref:Id, program:PythonProgram` | 直接程序用当时可读的数据和账户生成决策 |
| `FrameworkPolicy` | `framework` | `universe_ref:Id, signals:对象, modules:FrameworkModules` | 在声明的股票池上运行四个步骤。`signals` 把 0–32 个 `ColumnName` 映射成 `SignalInput`，没有具名输入时显式给 `{}` |

例如 `k=10` 时仅有三只有效候选，当日目标给三只各分配三分之一。所选成交时点的价格、交易限制、费用与手数决定实际成交和剩余现金。若决策时有效候选为零，则本次没有新的调仓指令。

<a id="plan-modules"></a>

### 3.4 可编程策略与模块参数

`FrameworkModules` 必须包含下面四个键。每个值都是 `FrameworkModule`。Core 逐项检查模块能否放入该步骤、参数与版本是否匹配，以及引用的具名信号是否存在。各步骤共享一个模拟账户。

| 字段 | 输入及输出 |
|---|---|
| `universe_selection` | 从当日合格成员中选出候选证券 |
| `alpha` | 针对候选证券产出有时点的信号，可使用 `FrameworkPolicy.signals` 中的具名定义 |
| `portfolio_construction` | 由信号和账户形成组合目标 |
| `risk_management` | 对本次目标放行、限制或调整，交给同一个执行器 |

| 类型与选择 | 字段与约束 | 谁定义具体行为 |
|---|---|---|
| `FrameworkModule` 的注册模块 | `kind:"registered", module_ref:Id, params:object`。`params` 最多 128 个键，键长 1–200。值是 `JsonValue`，可为 JSON 标量、数组或对象，嵌套容器每层至多 256 项 | `module_ref` 固定一个模块版本，该条目给出 `slot` 和完整 `parameters_schema`。无参数的模块也显式传 `params:{}` |
| `FrameworkModule` 的 Python 模块 | `kind:"python", program:PythonProgram` | 所在的键决定需要返回候选、信号、组合目标或风控决定。Core 按该步骤核对程序入口和输出 |
| `PythonProgram` | `runtime_ref:Id, source:string`。源码非空，Schema 上限 65,536 个码点，Core 另校验 UTF-8 编码最多 65,536 字节 | `runtime_ref` 绑定 SDK、可调用入口和运行环境，`source` 随方案冻结。直接策略和四个模块共用此类型 |
| `RegisteredModuleDetail` | `definition_ref:Id, slot:枚举, semantics:string, parameters_schema:object` | `lookup_catalog` 的 `kind="module"` 详情。`slot` 取上表四个键之一。`semantics` 为 1–4,096 字符。`parameters_schema` 是以 `type:"object"` 为根的 JSON Schema，声明该版本接受的字段、类型、必填项和范围 |
| `PythonRuntimeDetail` | `definition_ref:Id, semantics:string, authoring_reference_id:Symbol` | `lookup_catalog` 的 `kind="runtime"` 详情。`definition_ref` 填入 `runtime_ref`。用同一 `catalog_ref` 和 `ids:[authoring_reference_id]` 读取所绑定 SDK 的入口签名、输出及源码示例 |

例如下面的 `FrameworkPolicy` 把已有动量信号交给组合模块。示例目录 `C1` 里的 `MP1` 定义 `k` 为 1–100 的必填整数，`MA1` 定义 `signal` 为必填名称。`k:"10"`、`k:0` 或把 `MP1` 放进 `risk_management` 都应定位到具体的模块字段。每个模块的私有字段由该模块定义。机器契约的 `lookup_catalog` 样例给出了本段全部模块的目录定义。

```json
{
  "kind": "framework",
  "universe_ref": "U30",
  "signals": {"momentum": {"signal_ref": "S1"}},
  "modules": {
    "universe_selection": {"kind": "registered", "module_ref": "MU1", "params": {}},
    "alpha": {"kind": "registered", "module_ref": "MA1", "params": {"signal": "momentum"}},
    "portfolio_construction": {"kind": "registered", "module_ref": "MP1", "params": {"k": 10}},
    "risk_management": {"kind": "registered", "module_ref": "MR1", "params": {}}
  }
}
```

同一目录中的 `PY1` 指向 `sdk.python.daily`。下面的 `DirectPythonPolicy` 使用该条目的最小源码，本次决策没有新目标。正式历史提交仍须给 `schedule`、`execution` 和初始账户。预检能核对源码入口、已知依赖和运行环境。多日 Python 程序的动态读取和输出还需在执行时验证，抽样前缀检查不能证明任意源码均满足因果性。[Python 计算与决策约定](adr/0258-batch-python-computation-and-account-decisions.md)

```json
{
  "kind": "direct_python",
  "universe_ref": "U30",
  "program": {"runtime_ref": "PY1", "source": "def decide(data, account, state):\n    return None\n"}
}
```

<a id="plan-run"></a>

### 3.5 运行条件、账户与来源

| 类型与字段 | JSON 类型或允许值 | 必填条件与含义 |
|---|---|---|
| `RunSpec.data_ref?` | `Id` | 该字段用于独立预检和执行详情。提交实验时由执行器选版，首次排队的详情省略此字段。每次领取任务时核对当前快照是否覆盖方案和日期，执行中及成功后的详情返回该次使用的版本。同键重发返回原实验收据，重新领取则从头计算 |
| `RunSpec.period` | `Period` | 必填。给出打分或决策的首末交易日，以及适用于该任务的行情截止 |
| `RunSpec.evidence_level?` | `EvidenceLevel`，`"standard"` 或 `"detailed"` | 仅因子评估可传，省略时生效值为 `standard`。`detailed` 额外采集逐证券最终分数与对应标签，成功发布后固定保留 7×24 小时。策略的历史、批次、前瞻预检及登记均使用固定报告，策略输入拒绝此字段 |
| `RunSpec.initial_state?` | `InitialState` | 策略必填，因子省略。历史和批次子项按解析后的任务类型判定。新策略跟踪只接受现金分支 `CashInitialState` |
| `Period.decision_from`、`Period.decision_to` | 两个 `Date` | 必填，首末交易日均含端点，首日须早于或等于末日。研究者说“测到六月底”时，最后打分日取当年六月最后一个交易日。预热可读首日之前的数据 |
| `Period.observe_through?` | `Instant` | 两类任务均可省略，Core 按冻结市场日历取本次 `decision_to` 收盘。因子只接受这个收盘，策略可显式延长，含截止时刻的成交或估值。尾段只执行此前意图并估值。截止恰为末日收盘时，处理先前到期的委托、费用和收盘估值，再保留当天收盘后形成的决策。实验和批次详情的有效区间总含这个字段 |
| `CashInitialState`（`InitialState` 的现金分支） | `kind:"cash", currency:"CNY", amount:CashAmount` | 三项必填。以现金开始独立记账。例如 `{"kind":"cash","currency":"CNY","amount":"5000.00"}` |
| `InitialState` 的快照分支 | `kind:"snapshot", account_ref:Id` | 两项必填。给同一研究者已发布、币种相容的已结算账户。实际 `as_of` 必须等于 B 首个决策日前一交易所交易日收盘。使用 B 的数据快照核实该收盘及持仓计量单位。沿用停牌前的价格或计量单位时，逐一核实期间每个交易所交易日的全天停牌记录。中间若有交易日需要只持有，先从相邻的收盘账户运行一个持续返回 `None` 的直接策略，再用其期末账户接手。B 保留结算现金、持仓和可卖数量，首日按此基准计收益。B 将接手前一收盘的持仓价值作为自己的初始风险成本，接手交易日计持有第 1 天。原有可卖限制按实际资产承接，起算本身没有成交或费用。来源意图、程序记忆与原收益归属于 A |
| `Origin` 的历史来源 | `kind:"experiment", experiment_id:Id, result_ref?:Id` | 前两项必填。从因子报告发起时同时给出所选报告版本，受理前核对该版本属于当前研究者和来源实验 |
| `Origin` 的前瞻来源 | `kind:"forward_result", result_ref:Id` | 两项必填，记录前瞻已经发布的确定版本 |

`RunExperimentInput` 在历史提交时接受 `plan:PlanInput, run:ExecutionRun, request_id:Id`。可选 `expected_compile_hash:Sha256` 锁定预检内容，`derived_from:Origin` 记录来路，`folder_id:Id` 和 `name:Name` 用于整理记录。`hypothesis?:Hypothesis` 为最多 1,024 字的研究备注。省略或传 `null` 均表示无备注。它参与本次请求的内容核对，方案和信号哈希只取研究规则。省略文件夹时使用研究者默认文件夹。要复用信号，在策略的 `score` 或具名输入里给 `signal_ref`。要承接账户，在 `initial_state` 里给 `account_ref`。从因子转入策略时，预填来源的 `run.data_ref`、`run.period.decision_from`、`run.period.decision_to`，三个值都可修改。`signals.subject` 作为可复用的评分定义。来源因子的 `evidence_level`、标签周期和规范化后的 `observe_through` 均留在原实验。新策略默认按自己选定的末日计算截止，也可显式设置其观察尾段。再显式给出策略的初始账户与成交、调仓规则。沿用原打分公式时传来源 `signal_ref`，编辑公式时提交新的信号定义。两端均提交确认后的完整 `run`，`derived_from` 只记录来路。

批次提交共同的 `period, universe_ref`。返回的 `BatchScope.data_ref` 记录受理预检时的版本，各子实验在领取时独立选择当前版本，每个 `BatchItem` 提供 `item_key:Id, plan:PlanInput, evidence_level?:EvidenceLevel, initial_state?:InitialState, derived_from?:Origin, name?:Name, hypothesis?:Hypothesis`。前瞻的 `StartForwardInput` 把下一节 `ForwardContext` 中除 `mode` 外的字段与 `plan:StrategyPlanInput, request_id:Id` 并列提交。跟踪绑定持续发布的来源，每次推进另记实际快照。

<a id="plan-compile"></a>

### 3.6 编译上下文、诊断与受理回执

`ValidatePlanInput` 为 `{plan, context:CompileContext}`。`context.mode` 决定能传什么方案、能得到什么结论。

| 上下文与方案类型 | 完整字段 | 通过后可依赖的结论 |
|---|---|---|
| `DraftContext` ＋ `DraftPlan` | 上下文为 `mode:"draft", catalog_ref?:Id, data_ref?:Id`。草稿为 `language_version?:整数≥1, catalog_ref?:Id, task?:object`。`task` 允许 0–32 个 `ColumnName` 到 `JsonValue` 的部分字段 | 只检查已给出的内容。未知算子、拼错的任务字段或不受支持的语言版本可定位为问题。草稿与上下文同时指定目录时，两者必须一致 |
| `HistoricalContext` ＋ `PlanInput` | `mode:"historical", run:RunSpec` | 已结合确定的快照、任务的时间范围及适用的账户核对方案，可取得完整预检 |
| 历史策略缺账户 | 内联 `plan` 或 `{plan_ref}`，`context.run` 给快照与期间，遗漏 `initial_state` | 两端预检均成功返回业务诊断 `{valid:false,issues:[{code:"INITIAL_STATE_REQUIRED",path:"/context/run/initial_state",message:…}]}`，无哈希、零次实验受理。正式提交须给账户。内联策略缺少必填项为 `INVALID_INPUT`，格式合法的方案引用经 Core 解析后缺账户为 `INVALID_PLAN`。两者均定位 `/run/initial_state`，REST 422、零次受理 |
| `ForwardContext` ＋ `StrategyPlanInput` | `mode:"forward", data_source_ref:Id, initial_state:CashInitialState` | 按数据来源检查登记条件，首个观察日随登记回执给出。登记后每次推进均由用户手动刷新 |

| 成功返回的类型 | 字段 | 含义 |
|---|---|---|
| `PlanValidation` 有问题 | `valid:false, issues:Issue[]` | 1–100 条诊断。例如 `plan_ref="PD"` 解析为策略，历史上下文缺账户时，返回 `INITIAL_STATE_REQUIRED` 并指向 `/context/run/initial_state` |
| `PlanValidation` 草稿通过 | `valid:true, scope:"draft", issues:[]` | 已给的片段通过局部检查，仍须完整提交 |
| `PlanValidation` 完整通过 | `valid:true, scope:"complete", issues:[], compile_hash:Sha256, dependencies:PhaseDependencies[], warmup_sessions:整数≥0, last_label_matures_at:Instant或null, estimate:Estimate` | `warmup_sessions` 是首决策日前所需历史交易日数。有确定区间的因子任务按日历推算所有选定周期中最晚的理论成熟时点。这个日期只用于解释覆盖，行情读取截止仍为末日收盘。没有标签或尚无固定终点时为 `null` |
| `PhaseDependencies` | `stage, fields:Symbol[], rule_refs:Id[]` | `stage` 取 `signal, label, decision, execution, valuation`。只返回本次需要的阶段及已知依赖。每阶段字段最多 256 项，规则最多 64 项，各自去重。引擎按阶段取数，动态读取仍由运行环境核对 |
| `Estimate` | `sessions, max_assets, evidence_rows, evidence_bytes` | 四项均必返，类型为非负整数或 `null`，依次为预计处理交易日数、最大证券数、证据行数与字节数。未知写 `null`，估计为零写 `0`。`max_assets` 是规模上界。实际 `eligible,scored,labeled,paired` 及缺失原因按需从已发布的日表和原因表读取 |
| 显式观察盘中瞬间，所需状态无法核验 | `issues[].code="OPEN_TIME_UNVERIFIABLE"` | 已知固定证券在预检定位 `/context/run/period/observe_through`，返回 `valid=false`。正式提交定位 `/run/period/observe_through`，`INVALID_PLAN`、422、零受理。运行中才确定证券而无法核验时，`state=failed`、`error.code=EXECUTION_FAILED`，内含同一诊断，`result_ref=null` |
| `Issue` 与 `Span` | `code:Symbol, path:string, message:string, span?:Span, item_key?:Id`。`Span={start:整数≥0,end:整数≥0}` | `path` 是从请求根起的 JSON Pointer。公式位置按 Unicode 码点计数，左闭右开。批次可用 `item_key` 定位成员 |
| `ExperimentReceipt` | `request_id:Id, replayed:boolean, experiment_id:Id, state:"queued", plan_ref:Id, signals:Signals, poll_after_ms:正整数, evidence_policy:EvidencePolicy` | 正式受理才返回实验 ID 和冻结引用。需要最新状态时使用 `get_experiment` |
| `Signals` | 0–32 个 `ColumnName` 到信号定义 `Id` 的映射 | 因子为 `{"subject":"S1"}`，单信号选股为 `{"selection":"S1"}`，具名策略按声明的名称返回，直接买入为 `{}` |
| `ResolvedSignal` | `{signal_ref:Id,catalog_ref:Id,definition:SignalSpec}` | `include_plan=true` 时，`resolved_signals` 与 `signals` 的键完全一致，每项均包含冻结引用、原目录及完整可编辑定义。`plan` 保留可复用的引用。直接策略可给 `{}`。普通详情同时省略 `plan`、`resolved_signals`。Core 核对身份、归属和版本 |
| `EvidencePolicy` | `level:EvidenceLevel, tables:[{table:ColumnName, retention_days:正整数或null, renewable:boolean}]` | 受理时只给相对保留规则，无预定期限为 `null`。两档因子报告的 `factor_missing_counts` 均为 `retention_days=null,renewable=false`。选择采集的 `factor_samples` 固定为 `7 / false`。从成功发布时刻起算，绝对期限在结果清单的 `tables[].expires_at`。没有采集的样本为 `not_recorded`。策略回执固定 `level="standard"`，报告、日表和期末持仓随结果保留，执行事件为 `7 / true` |

<a id="plan-governance"></a>

### 3.7 定义、版本与变更

研究者通过 MCP 或 REST 查询目录并提交自己的研究选择。平台通过版本化目录发布字段、算子、指标、市场和费用规则、模块及 SDK 的定义。Core 的 `Plans.compile` 统一解析引用、校验语义并规范化默认值。`Execution.unfilled` 的 Schema `default` 表明约定值，Core 在编译阶段补值。受理时登记原始方案、已绑定的版本与规范化定义，Worker 按该记录执行。[JSON Schema 对默认值的定义](https://json-schema.org/understanding-json-schema/reference/annotations)

| 改动 | 哪个身份受影响 | 可观察的验收结果 |
|---|---|---|
| 把 `pct_change(close,20)` 改成 60 日，或改变股票池、中性化、被绑定的算子语义 | 产生新的 `signal_ref`，引用新信号的完整方案有新的 `plan_ref` | 历史实验仍可追到旧定义，预热与依赖按新规则计算 |
| 保留信号，只把未来 5 日标签改为 10 日，或改变评价指标 | 因子 `plan_ref` 改变，原 `signal_ref` 可继续复用 | 新报告使用新的标签成熟日或指标口径 |
| 保留信号，只改变持仓数、调仓日程、成交时点、费用模型或策略源码 | 策略 `plan_ref` 改变，已有信号引用可继续使用 | 比较两次策略运行可以追溯各自选定的成交时点，两份新策略报告均固定按收盘估值 |
| 保留方案，换数据快照、决策区间、策略观察截止、初始账户或因子样本采集选项 | 沿用 `plan_ref`，使用新的 `request_id` 产生新实验与新的运行预检指纹 | 同方案换本金有独立账户。同信号换数据时按指定快照重新取数 |
| 给已有实验改名、移动文件夹或修改研究备注 | `experiment_id`、`plan_ref` 和已发布的 `result_ref` 均保持原值 | 研究者可在 `PATCH /api/experiments/{id}` 传 `hypothesis` 修改备注，传 `null` 清空。可按新备注搜索，并通过原引用查到报告 |

`language_version` 管方案结构与语法，`catalog_ref` 管已发布的目录语义，`data_ref` 管实际观测数据。改变字段含义、算子、模块签名、参数默认值或 SDK 行为时发布新定义版本。破坏现有方案语法或结构的改动另升 `language_version`。模块发布前按 Draft 2020-12 校验其 `parameters_schema`，所引用的子定义随该版本一起冻结。复用旧 `signal_ref` 时按原目录解释信号，用新方案的目录解析新增规则，Core 核对股票池、时点和单位是否相容。若规定的数据或执行环境已经不可用，明确拒绝重跑，历史结果仍按原 `result_ref` 读取。

完整预检绑定已规范化的方案、用到的定义版本、上下文模式及所选运行条件。Core 在预检、单次和批次受理时执行同一规范化。省略截止与显式给等价收盘取得同一哈希，也可跨端以同键重放。换快照、改日期或显式延长策略观察截止会改变运行指纹。哈希不含预估行数、展示名或请求 ID。`run_experiment` 收到 `expected_compile_hash` 时在受理前复核上述内容，发生 `COMPILE_HASH_MISMATCH` 就不创建实验。每次领取任务会按实际选中的行情重新计算执行指纹。格式合法的引用还要核对实际类型与归属，例如把可见的 `result_ref` 当作 `signal_ref` 会得到 `REF_KIND_MISMATCH`，不存在或不可见的资源按 `NOT_FOUND` 处理。两个适配器使用同一个受理用例。相同键与相同规范化请求重放原收据，同键换内容返回 `IDEMPOTENCY_CONFLICT`。

三条主流程的完整提交与回执都可在 JSON 的 `run_experiment.x-examples` 中找到，另有账户时点超前时的错误响应。因子评估产生 `S1`，直接买入可以使用空信号映射，从因子进入回测则在新策略中显式给 `score={"signal_ref":"S1"}` 与自己的初始账户。[因子评估](research-refactor-design.md#flow-factor) · [直接策略回测](research-refactor-design.md#flow-direct) · [从因子进入回测](research-refactor-design.md#flow-from-factor)

### 从两个入口核对同一组样例

下表列出接口调用方实际应核对的字段。完整输入和响应投影在同一份 JSON 的 `x-acceptance.cases` 内。[传输映射、前置数据与期望金额](research-refactor-design.md#shared-acceptance) · [JSON 样例](research-api.schema.json)

| 场景与 JSON 键 | 请求中改变什么 | 从哪里核对结果 |
|---|---|---|
| 改日期 `change_dates` | `run.period.decision_to`，可选 `observe_through`。批次用 `scope.period` | `get_experiment.run.period`、预检 `compile_hash`、回执 `replayed`、日表末行和净资产 |
| 换快照 `change_snapshot` | `run.data_ref`，保持 `signal_ref` 与 `derived_from` | 新实验的 `run.data_ref` 和 `signals`、清单的 `data_ref`、`terminal_holdings`、`portfolio_daily_account` 及原 `result_ref` |
| 期末待执行 `pending_at_cutoff` | 只改变同一策略的 `observe_through` | 清单 `account_snapshot.as_of/cash`、`last_valued_at`，日表、期末持仓和 `execution_events` 的委托、股数、原因 |
| 账户接手 `account_handover` | `run.initial_state={kind:"snapshot",account_ref:"AH"}`，用 B 的快照和首日 | `return_baseline`、`terminal_holdings.sellable_shares`、首日 `daily_return` 和 `total_return`。早于或晚于规定收盘、缺前一交易日或缺可核验估值时，预检与提交分别定位到 `/context/run/initial_state/account_ref` 和 `/run/initial_state/account_ref`。接手后的区间内缺交易日时定位到 `period`。持有期间的日表归本次持有实验，下一段 B 从其期末净资产起算 |
| 等权换仓 `weights_at_execution` | 同一收盘目标，分别给 `execution.at=next_open / next_close` | A01 一万股隔夜涨价，选 A02 后按两阶段分别买 10,500 / 11,000 股。期末持仓、现金和收盘净资产与交易阶段一致 |
| 指数基点 `benchmark_close_basis` | 相同现金回测，另测缺指数基点和接手账户 | 清单 `benchmark_baseline` 与 `return_baseline`，日表 `benchmark_close,benchmark_return,benchmark_reason`。现金回测的指数首日收益为 0、次日为 1%，接手算例首日指数 10% |
| 指标发现与缺失原因 `metric_and_missing_counts` | 按指标名字搜索、展开详情、加 `horizon_sessions=5` 排名，切到结果表 | `detail.metric_key` 与排序字段一致。打分日 6 只预热不足、4 只缺报价。按周期另读标签未成熟 40 只，无需逐股样本 |
| 缺账户预检及因子预填 `preview_and_derivation` | 内联与引用分别漏给账户。由详细因子实验预填新策略并改末日 | 同一路径、代码、无指纹、零实验。新回测用 S1、自选账户和新截止，原 E1 的 `detailed` 仍属原实验 |
| 查回方案及历次报告 `forward_publications` | 直接登记内联策略，`include_plan=true`。凭项目 ID 以 `view=publications` 翻页，期间手动发布一版 | 冻结信号可读。旧游标返回原下一版，新查询含新版。以各版 `result_ref` 取回对应的现金、持仓和同一个初始指数基点，停止后继续可读。迁移前的报告保留原版指标与账户 |
| 停止与发布 `stop_publication` | 分别在没有刷新、刷新尚在途、发布已提交时停止 | `stop_cutoff` 固定。只有已提交的版本进入列表。停止先受理时在途推进从 `stopping` 到 `cancelled`，报告先发布时保留该次 `succeeded` |
| 旧净值的口径 `archived_valuation_basis` | 按旧、新结果引用查清单和两天日净值 | `post_open` 为 1,000、900 元。`session_close` 为 1,200、1,250 元。收益、最大回撤与各自净值相符 |
| 接手持仓的风险判断 `handover_risk_basis` | 对同一来源资产分别用止损、持有两天规则，完整方案在 `x-acceptance.fixtures.plans` | 以 8 元重置 B 的成本，周五为持有第 1 天。两个策略各在周二卖出一次，清仓收回 720 或 800 元 |
| 显式观察单只证券的盘中状态 `delayed_open_cutoff` | 盘中截止分别为 09:30、10:30，另测只有日线的输入 | 09:30 待执行且无委托或成交，10:30 买入 100 股。缺少时间证据时的诊断与字段路径相同 |
| 计算受阻与恢复 `blocked_refresh_recovery` | 周二计算失败，周三用新请求刷新 | `execution_blocked` 指向周二，`decision_through` 为周一。恢复后只发布一版、买入一手 |
| 指标有效日 `factor_metric_sessions` | 两个算法、一个周期、30 个得分不同的样本，随后收益全为零 | 清单列出两个 `result_table`。Rank IC 有效 0 天，五分位收益有效 1 天，5 组各 6 只、均值均为 0 |
| 预检与实际覆盖 `preflight_coverage_scope` | 对 U40 预检，查同输入已发布结果 | 预检给 `max_assets=40`。日表给 30、12 个实际得分，`factor_missing_counts` 说明具体缺口 |
| 固定证券的批次受理 `fixed_asset_batch_scope` | 单跑与批跑 A01，再提交含池外 A31 的一批 | 合法成员现金、持仓和成交相等。非法项指明 `item_key` 与路径，整批零受理。调度日检查成员，次日执行沿用单跑语义 |
| 删除后重放登记 `deleted_request_replay` | 登记、停止、本人 REST 删除，从另一端重发原登记键 | 原 ID、`replayed=true`、零新增项目。旧引用 404，改本金同键 409，原删除键再次 204 |
| 按来源授权 `result_source_permissions` | 用两类单独的读取授权访问同一研究者的两类结果，并在续页前撤权 | 正确来源能读清单、表和证据。错误来源 403，其他研究者或未知引用 404。复用跟踪账户还需跟踪读取权。B 的回测首日紧接账户的结算交易日，请求可稍后提交 |
| [日频先卖后买](research-refactor-design.md#acceptance-sell-before-buy) `stage_sell_before_buy` | 同一收盘目标分别用次日开盘、收盘，再对照禁止卖出的开盘 | `terminal_holdings` 核对 100 股 A01、200 股 A01、200 股原持仓 A02。`portfolio_daily_account` 的现金依次为 999.10、198.74、0.00 元 |
| [所选指标与排行](research-refactor-design.md#acceptance-selected-factor-metrics) `selected_metrics_and_ranking` | 分别只选五组收益和只选 Rank IC，再不带日期查询四个实验 | 清单列出所选指标、日表区分覆盖列与样本不足、分组表按选择发布。榜单恰有两行，分别为同一因子上半年 0.08 和全年 0.06 |
| [排行默认值](research-refactor-design.md#acceptance-backend-defaults) `default_experiment_ranking` | 只传五日 Rank IC、空请求、显式排序与选列、跨端续页 | 省略排序时分别按成绩或创建时间排序。默认榜单带成绩及区间，显式投影忠实返回 |
| 同阶段多个买单 `equal_weight_buy_priority` | 两个等权目标只够买一手，交换行情行序并改为同分 | 分数不同时买 A02，同分买 A01。在两种成交阶段都保留 A03，净资产 2,000 元 |
| [实验及批次取消](research-refactor-design.md#acceptance-backend-management) `experiment_batch_cancellation` | 列默认文件夹、取消运行中的单实验及含已发布成员的批次 | 默认归属、重试回执、终态计数和原报告均可从公开入口核对 |
| 本人整理 `owner_research_management` | 本人 REST 创建、更名、移入、清备注、删除，使用两个读取入口核对 | 成功写收据、204 空响应、越权 403、状态冲突 409 与删除后的 404 |

## 4. 状态、拒绝与验证边界

| 对象 | 枚举或结构 |
|---|---|
| 历史实验 | `queued / running / cancelling / cancelled / succeeded / failed` |
| 批次 | 同历史实验六种状态，另有 `completed_with_failures` |
| 前瞻检验 | `active / blocked / stopping / stopped`。`AdvanceTarget` 表示一次推进的目标 |
| 进度 | `{stage,completed,total,unit}`，`total` 未知时为 `null`，`unit=session / item / row / file` |
| 指标值 | `{key,value,unit,reason}`。`value=null` 时给出 `reason`，有效数值的 `reason=null`。可观察的零值正常返回 |
| 业务错误 | `{"error":{"code":…,"message":…,"retryable":…}}`。可选 `path,issues[],retry_after_ms,trace_id`。`path` 是 JSON Pointer，`issues` 可含批次 `item_key` 和公式 `span={start,end}`。字符位置从零计，按 Unicode 码点取左闭右开区间 |

| 业务码 | REST 表达 | 调用者可依据的语义 |
|---|---|---|
| `INVALID_INPUT, INVALID_PLAN, REF_KIND_MISMATCH` | 422 | 调整指定字段或引用。`validate_plan` 正常完成的诊断返回 200 与 `valid=false` |
| `FORBIDDEN / NOT_FOUND` | 403 / 404 | 操作未获授权返回 403，资源不存在或对调用者不可见返回 404 |
| `IDEMPOTENCY_CONFLICT, COMPILE_HASH_MISMATCH, STATE_CONFLICT, DATA_REF_UNAVAILABLE, SELECTION_REQUIRED` | 409 | 同键不同意图、预览已变化、状态不允许、指定快照已不可用，或须显式选择推进项目 |
| `CURSOR_EXPIRED` | 410 | 重新执行原查询，取得新游标。不同调用者或查询重用游标返回 `INVALID_INPUT` |
| `ROW_TOO_LARGE / QUOTA_EXCEEDED / TEMPORARILY_UNAVAILABLE` | 413 / 429 / 503 | 缩小投影或按引用读取明细，按配额或重试提示处理 |
| `EXECUTION_FAILED` | 已受理任务的详情为 200 | `state=failed` 和内层 `error` 表达执行失败。跟踪已受理的计算受阻时，此码也可出现在 200 刷新收据的 `reason` 中 |

`INPUT_NOT_READY` 在手动刷新的 `200` 收据或跟踪详情中说明等待原因。其 `missing_input={session:Date,catalog_id:Symbol}` 同时标出缺哪天、缺哪项输入。新行情尚未发布且已处理到最近可用日时，刷新给出 `up_to_date`。

MCP 在工具执行失败时返回 `isError=true` 和同一 `ErrorResponse`。JSON-RPC 信封错误按协议处理。校验器能判断字段、类型、枚举、互斥分支、必填条件与行数上限。Core 还须校验所有者、引用真实类型、交易日与时序、数据可用性、信号及账户匹配、批次成员唯一性、过滤列与单位、游标绑定，以及结果行与清单的一致性。跨端重试、事务和 Worker 发布通过真实后端验收。

