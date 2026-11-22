# ThesisTrace 研究系统重构设计

**后端实施基线。** 本版包含 18 个 MCP 工具和 25 项 REST 操作。Core 负责同一操作的业务语义。第 7 节规定验收输入与结果，第 8 节列出交付顺序。

本文定义日频股票研究与模拟交易的产品契约。研究者可以独立评估因子、直接回测策略，也可以在看过因子报告后，把同一个信号带入策略。网页和 Agent 对同一操作使用相同的研究规则、权限和证据。本版的业务口径由本文、接口字段和共用验收样例定义。

[核心抽象](#domain-model) · [可执行方案](#executable-plan) · [业务操作与接口映射](#api-contract) · [三条用户流程](#user-flows) · [状态与存储](#state-and-storage) · [两端共用验收](#shared-acceptance) · [验收与实施](#acceptance) · [对照当前仓库的后端重构](#backend-refactor)

<a id="domain-model"></a>

## 1. 核心抽象与研究任务

| 概念 | 定义 | 研究者可以用它做什么 |
|---|---|---|
| 因子（Factor） | 待研究的特征，如过去 20 个交易日的涨幅 | 提出可检验的假设，指定打分方法、预测周期和评价指标 |
| 信号定义（`SignalSpec`） | 在指定时钟和股票池内，把当时可用的数据转换成逐证券分数的可执行规则 | 在因子评估与组合策略中复用相同的表达式、股票池、时点和缺失值语义 |
| 策略定义（`StrategySpec`） | 根据市场信息、账户状态及零到多个信号，生成目标持仓或交易意图的规则 | 表达按信号选股、按日历买入指定证券等决策，并指定调仓时点与成交规则 |
| 组合（Portfolio） | 模拟账户在某时刻的现金、持仓、可卖数量和未完成订单 | 对照目标和实际成交，解释资金、费用、约束如何改变最终持仓 |
| 方案（`Plan`） | 一项完整的因子评估或策略回测规则 | 冻结、检查、复用研究方法。方案与本次资金、数据版本和运行区间分别描述 |
| 运行条件（`RunSpec`） | 本次历史执行使用的数据快照、决策区间及有效观察截止。因子可选逐股样本，策略须指定初始账户 | 保持方案相同，单独改变区间、快照或本金来验证假设 |
| 历史实验（`Experiment`） | 在确定的数据快照和运行条件下执行一次方案 | 提交、追踪进度、取消、取得已发布结果，或改变一个条件创建新实验 |
| 策略跟踪（`ForwardTest`） | 从加入时给定的现金和空仓开始运行策略。研究者手动刷新时，同一模拟账户从上次完成的交易日继续 | 查看最新的持仓、净值、收益和回撤，以及已经算到哪一天 |
| 结果与证据（Result、Evidence） | 有版本的研究结论以及支持它的样本、决策或交易记录 | 从摘要下钻到某个时期、某只证券或某笔订单，网页和 Agent 可引用同一份事实 |

**因子评估必填信号，策略回测必填策略。** 例如，20 日动量信号给每只股票打分。研究者若想检验随后五个交易日的表现，可以选 `[5]`，把当天的分数与五日收益配对，计算 Rank IC。20 日是打分时回看的历史长度。预测周期由因子评估选择，策略回测只需自己的交易规则。策略可以取分数最高的十只、等权形成目标组合，由模拟器执行并报告净值、收益和回撤。用户提交一次方案，模拟成交属于这次策略运行。 用户做单纯的因子评估时只需提供信号与评分规则。直接策略可以独立运行。一个信号是否被评估过、某次因子实验的 Rank IC 高低，都不影响该策略在历史决策时刻能够读取哪些数据。

以动量为例，“过去涨幅能预测未来收益”是因子假设。`SignalSpec` 规定如何得到每只股票今天的分数。评分器用分数和事后成熟的收益检验假设。策略也可以用这些分数决定买什么，账户经成交和记账才形成实际持仓。这种将预测分数、目标权重与订单分开的做法也见于 Qlib 的组合策略接口。[Qlib 组合策略文档](https://qlib.readthedocs.io/en/latest/component/strategy.html)

### 资源身份和引用

| 身份 | 固定的内容 | 谁产生、谁消费 |
|---|---|---|
| `catalog_ref`、`data_ref`、`data_source_ref` | 分别为字段与算子定义版本、历史数据快照、会继续发布数据的来源 | 目录返回候选引用。历史提交固定 `data_ref`。前瞻登记固定来源，并逐次记录实际使用的快照 |
| `signal_ref` | 可执行打分定义，包括表达式、方向、股票池规则、时钟、中性化、缺失处理以及字段和算子语义版本 | 受理时冻结。回执以命名映射 `signals` 返回。因子评估为 `{"subject":"S1"}`，排序策略可为 `{"selection":"S1"}`，直接策略为 `{}` |
| `plan_ref` | 完整任务规则及已绑定的定义版本 | 历史运行可复用因子方案 P1 或策略方案 P2。策略跟踪可复用 P2。检查实验时可取回展开后的方案 |
| `experiment_id`、`forward_test_id` | 一次历史执行或一项持续观察的身份 | 用于查询生命周期。`derived_from` 可以记录研究来源，执行依赖由方案内的信号、规则等引用确定 |
| `result_ref` | 一份已发布结果的确定版本 | 历史实验成功后返回。前瞻检验每次推进可发布新版本，已有引用仍指向原版本 |
| `evidence_ref` | 某个结果版本下有范围的证据集合或记录 | 从结果清单或结果行取得，读取时校验权限、可用状态和查询条件 |

`signal_ref` 可以跨数据版本复用定义。复用已计算的分数还要求数据、股票池成员、决策时点和计算语义一致。例如更换股票池会改变截面排名。`compile_hash` 用于核对编译预览，提交时可选用它约束本次运行。可执行定义由内联方案或可解析的引用提供。

<a id="executable-plan"></a>

## 2. 可执行方案、数据上下文与计算边界

### 公共输入

每个方案类型的字段、必填条件、默认值和版本变更规则在字段规范中逐项定义。注册策略模块和 Python 运行环境也可从同一个目录按需查询。[可执行方案字段字典](research-api-types.md#plan-types)

| 结构 | 字段与约束 |
|---|---|
| `Plan` | `language_version`、`catalog_ref`、`task`。`task.kind=factor_evaluation` 时提供 `signal`、`label` 和 `metrics`。`task.kind=strategy_backtest` 时提供 `strategy.schedule`、`strategy.policy` 和 `strategy.execution`。需要打分的策略在对应输入中内联定义或提供 `{signal_ref}` |
| `RunSpec` | 共用 `data_ref` 和 `period`。因子可选 `evidence_level`，默认 `standard`，选 `detailed` 采集七天逐股样本。策略须给 `initial_state`，可从现金或已发布账户开始。策略报告和成交证据按固定规则提供 |
| `period` | `decision_from`、`decision_to` 是打分或决策的首末交易日，含两端。两类任务省略 `observe_through` 时，Core 按冻结市场日历取本次末日收盘。因子显式给出的时刻必须与该收盘相同。策略可显式延长至后续成交或估值时刻，含截止时点，尾段只执行此前意图并估值。预热可早于首日 |
| 编译上下文 `context` | 历史场景传 `{mode:"historical", run:RunSpec}`。前瞻场景传 `mode:"forward"`、`data_source_ref` 及新模拟账户的初始现金，只接受策略方案。编辑期可传草稿，缺项按字段返回 |
| `request_id` | 客户端为一次写入意图生成的稳定标识。重试沿用原键。主动发起下一次实验使用新键。协议请求 ID 和业务请求 ID 各自独立 |

接受 `plan` 的入口允许传完整内联定义或单独的 `{"plan_ref":"P1"}`。信号输入同样允许内联定义或单独的 `{"signal_ref":"S1"}`。改变已冻结信号的方向、窗口或时钟时须提交新定义，生成新引用。`derived_from` 只记录研究来源。实验的 `hypothesis` 保存研究者的备注，支持按备注检索，方案和信号身份只取研究规则。因子方案的 `label.holding_sessions` 是一组唯一的正整数。研究者可以只选 `[1]` 或 `[5]`，也可以选 `[1,5,20]`。多个周期共用每天的分数，各自配对收益并报告指标。假设研究者只测到六月底，即使快照已有七月行情，也只用六月最后一个交易日收盘前及当时的报价。六月末的分数照常计算，跨到七月的收益在本次评估中为空。

### 给 Agent、编译器和执行器的数据

1. **编写阶段按需发现。** 初始上下文给出市场、频率、语言版本和目录入口。`lookup_catalog` 按词和种类返回一页候选摘要。按 ID 展开时给出字段含义、类型、单位、复权口径、公开时点和缺失规则。指定 `data_ref` 后，另给所选快照的首末观测、已发布到哪天和已知缺口。预检给出本次依赖、预热和规模估计。例如池内最多 40 只证券，周一有几只算出分数、周二缺几份报价，要在结果发布后按日期查询。字段全集留在服务端目录。
2. **编译阶段推导依赖。** 同一编译器将表达式解析为有类型的计算步骤，绑定字段、算子、股票池、市场及成本规则，计算预热跨度、标签成熟边界、各阶段所需列、规模估计和证据范围。`issues[]` 带错误码、字段路径和可用的源码位置。`compile_hash` 绑定规范化方案、已解析版本和会影响事实的运行条件。
3. **执行阶段按决策时刻供数。** 行情所属时刻、信息公开时刻、研究引擎实际可见时刻分别建模。快照固定一次实验可用的版本，历史读取仍按决策时刻选择当时已知的修订、公司行动和股票池成员。某财报 4 月 28 日才公告，4 月 10 日的信号就不能使用其中的报告期数值。
4. **评分与交易使用各自的数据视图。** 信号读当前及历史可见值。因子评分器只读取截至最后打分日收盘已经发生的入场价和退出价。策略只读当时的信号、市场和账户，撮合器在执行时读取当时的价格和交易限制。未来标签出现在信号或策略表达式中应产生编译诊断。

`SignalSpec.expression` 的输入是按证券和交易时点索引的字段。第一版支持字段名、数值、括号、算术和目录中带类型签名的算子，输出为每只证券一个有限数值或带原因的缺失。编译阶段检查字段可见性、频率、类型和单位。例如两项同币种价格相除得到无量纲比率。分母为零、上市不足 20 日、缺价分别计数。首版沿用 `higher_is_better` 的方向约定。低值代表更强预期时，研究者在表达式中显式反向，评分器和选股器消费同一份分数。

`lag(x, 20)` 在所选市场日历上取该证券往前第 20 个交易日的值。停牌和缺价保留相应日期的位置。`rank(x)` 在决策时刻的有效截面中从低到高排名，将平均秩映射到 0 至 1，单个有效值为 0.5。按日期分块时要带足预热，按证券分片时须合并完整截面后排名。组合按日期分段执行时须承接现金、持仓及未完成订单。缓存按实际依赖和数据版本命中，各实验的账户独立记账。

策略按 `schedule → policy → execution` 执行。调度器产生决策时点，规则读取截至该时点的账户与市场状态，产生买卖意图或目标权重。每种规则在目录中声明参数类型、具名信号输入和输出。本版提供固定金额买入规则 `buy_notional`，用于策略自行定期买入指定证券，`top_k_equal_weight` 接受一个排序信号。规则有多个信号输入时，编译器逐项校验股票池、单位与可见时点，回执按输入名称返回各自的 `signal_ref`。撮合器按成交阶段先卖后买，依据冻结的市场和费用规则算出合法委托股数，将实际成交和费用计入账户。

<a id="strategy-prices"></a>

### 策略何时成交，报告何时估值

**成交时点由策略决定，账户每天固定按收盘估值。** 日频方案在交易日收盘后作出决策，本版支持下一交易日开盘和收盘两个成交时点。直接策略和引用因子信号的策略都通过 `plan.task.strategy.execution.at` 指定。以下假设周二为周一之后的下一个市场交易日。

| 周一收盘后已确定买入目标 | 撮合时使用的参考价 | 周二日终账户 |
|---|---|---|
| `next_open` | 周二开盘价 | 按开盘实际成交更新现金和持仓。持有到收盘的股票按周二收盘价计值 |
| `next_close` | 周二收盘价 | 先执行周一已定的目标并计入费用，再按周二收盘价计算实际持仓市值 |

等权策略在决策收盘冻结入选证券、名次和各自的目标权重。名次按当日信号分数降序，同分按证券 ID 升序。到 `next_open` 或 `next_close`，用本阶段行情对原持仓估值并加上现金，得到全组共用的成交前净资产。每只的目标市值等于该净资产乘以权重。卖单成交后更新现金和持仓，整组仍沿用本阶段开始时算出的目标市值。周二收盘后生成的新决策最早用于下一交易日。

同一成交阶段按以下顺序记账，两个阶段都使用各自的日线价格、交易状态和冻结的滑点、费用规则。相同数据换一种存储行序，应得到相同的持仓。

1. 先处理卖出目标，按可卖数量和市场手数确定合法股数。每笔实际卖出的净额（成交额减卖出费用）计入现金。受限而未卖出的持仓留在账户，可用于买入的卖出款为零。
2. 再处理买入目标。前 K 名等权策略按收盘冻结的名次，依次处理仍需加仓的入选证券。后面的证券使用前一笔扣款后的余额。按目标预算、当时可用现金、实际成交价和应付费用，取买得起的最大整手股数，每成交一笔随即扣款。不足一手时买入零股。算出的合法委托在允许交易时整笔成交，余下目标到本阶段结束即取消。等权策略仍受每只股票原有目标预算约束。
3. 收盘日表用实际剩余现金和持仓收盘市值结算。对一个完整日频阶段执行换仓，只需日线报价及该阶段的交易限制，证券之间的成交顺序由上述先卖后买规则确定。

`observe_through` 描述账户观察截止。只有研究者显式要求核对某个盘中瞬间时，才检查截至该时刻可核验的交易状态和报价。已证实尚未到达成交时点的目标可读为待执行。日线无法确定盘中瞬间状态时，沿用该查询的 `OPEN_TIME_UNVERIFIABLE` 诊断。具体时刻仅用于这项观察。完整交易日的阶段换仓可直接用日线验收。已知全天停牌的持仓可按上一有效收盘价估值，成交受市场限制。报价缺失且状态也无从核验时，返回相应的数据诊断。

例如周一账户只有 2,000 元现金，策略为一只股票设定的买入成交额上限为 1,100 元，费用另付。每手 100 股，周二开盘 10 元、收盘 11 元，两个时点都能买一手。本例两个时点均可交易，费用和滑点均为零，无公司行动。

| 成交时点 | 成交后现金 | 收盘持仓市值 | 周二收盘净资产 | 周二收益 |
|---|---:|---:|---:|---:|
| 周二开盘 | 1,000 元 | 1,100 元 | **2,100 元** | **5%** |
| 周二收盘 | 900 元 | 1,100 元 | **2,000 元** | **0%** |

两行的估值价格都是 11 元。开盘买入的账户持有股票经历了从 10 元到 11 元的上涨。收盘买入的账户当日刚以 11 元建仓。

### 结果的计算口径

- `task.metrics` 决定本次计算及发布的指标。清单和 `factor_summary` 只列所选指标。每日的样本覆盖及缺失计数随报告提供。仅选 Rank IC 时，日表给 `rank_ic` 与原因列。仅选五组收益时，日表提供覆盖列，另附五组收益表。两项都选时同时发布。选了指标但样本不足，保留该指标的空值及原因。
- 因子评估按信号日和证券配对。`mean_daily_rank_ic` 先对每个交易日已配对的分数和远期收益计算 Spearman 秩相关，再对有效日等权平均。报告同时给出池内证券数、有分数的证券数、已有标签的证券数、配对数和有效日期数。并列名次、分位分组算法、最低样本要求随指标版本冻结。入场或退出落在最后打分日之后时，保留当日分数，标记该周期收益 `unmatured`、值为 `null`。该样本不计入该周期的配对数。清单为每个所选指标列出版本、单位、最低样本数、算法和数值所在表。有效日按指标、周期、统计区间计数。若 30 只股票得分不同而随后收益都是零，Rank IC 没有有效日，五组收益却各有一个有效的零观测。分数恒定、样本不足分别给出原因，观测到的零值照常保留。
- 标准及详细因子报告都刊登 `factor_missing_counts`。每个信号日按实际原因统计缺分的证券数，同一只股票只记一个主因。标签缺失按所选周期分别计数。缺分计数跨周期只出现一次。汇总按报告保留，逐股证据仍在发布后七天到期。
- 新策略回测和新登记的策略跟踪都固定以收盘净资产报告绩效。先计入当天已成交的买卖及费用，再将剩余净现金与收盘持仓市值相加。持仓按既有复权单位和对应的收盘估值价格计值。无交易的日子也照常估值。日收益为当日收盘净资产除以上一交易日收盘净资产再减一，首个观测相对本次收益基准。现金账户以起始本金为基准，接手账户用 B 首日前一交易日收盘的资产价值。累计收益沿用同一起始基准，最大回撤从该基准及历次收盘净资产的峰值计算。只纳入截至 `observe_through` 已完成的收盘。策略和运行请求均无估值时点字段。[收盘估值决策](adr/0263-value-strategy-portfolios-at-the-session-close.md)
- 现金起步的回测和新登记的跟踪，以首个已完成的报告日收盘作为沪深 300 指数的基点。有该日点位时，首日指数收益为零。接手账户的回测以本次首日前一交易日收盘作为指数基点，能衡量首日持仓经历的涨跌。报告分别给出账户收益基准 `return_baseline` 和指数基点 `benchmark_baseline`。日表的指数累计收益为当日收盘点位除以固定基点减一。只缺中间某日点位时，该日比较为空，后续有点位的日期仍可相对原基点计算。缺基点时整段比较为空并给出原因，账户绩效照常发布。后续跟踪发布沿用首版的基点。
- 模拟器已有的成交和日级账户是这些结果的依据。已生成而尚未到成交时点的意图记作 `pending_at_cutoff`。到点确实尝试后，执行事件记录实际成交数量，以及规则给出的原因（可空）。报告直接展示这些事实。按日期筛选曲线只改变展示的行。要评估另一个区间，以该区间提交实验。
- 并排比较两个因子时，网页或 Agent 分别读取两份 `factor_summary`，核对快照、股票池、预测周期、统计区间和指标版本，再展示数值与差异，因此这一步无需独立的 `compare_research_runs`。筛选全库前十名属于有全局排序的摘要查询。在共同证券样本上计算两个信号的相关性会产生新的研究事实，需要显式的样本与计算规则。改变交易费用、股票池或成交假设会创建新实验。

<a id="api-contract"></a>

## 3. 业务操作与接口映射

研究者可以直接问“五日 Rank IC 最高的十次因子评估是哪些”。查询从所有匹配的已发布指标中取全期五日 Rank IC 排序。详情和列表投影最多给 64 个指标值，所选排序指标须出现在请求了 `metrics` 的行内。完整指标值可从报告汇总表逐页读取。起止日期可省略。即使两个实验使用同一个信号和方案，全年测一次、上半年测一次就是两个 `experiment_id`，各按自己的成绩占一行。选中一行后，用其报告引用读取逐日表现、缺失原因汇总或有效期内的逐股明细。

只有策略可以持续跟踪，由用户手动刷新推进。每次刷新从上次已完成的交易日往后处理，遇到所需数据尚未齐备的日期时保留进度，下一次刷新从该日期继续。登录、OAuth、运营方数据发布、计费、健康检查和 Agent 聊天由各自模块负责。

下表是本版 18 个 MCP 工具与 25 项 REST 操作的设计映射。其中 19 项 REST 操作对应这 18 个 MCP 工具，另 6 项整理操作仅向研究者本人开放。三条主流程及下列验收场景以相同输入、金额与状态验收。[接口字段与样例](research-api-types.md) · [机器可读的业务数据与验收样例](research-api.schema.json)

| 研究者要做什么 | MCP 工具数 | REST 操作数 |
|---|---:|---:|
| 查数据、字段与编写参考，验证方案 | 2 | 2 |
| 提交、读取、查找与取消历史实验 | 4 | 4 |
| 提交、读取、查找与取消研究批次 | 4 | 4 |
| 读结果清单、结果表及证据 | 2 | 3 |
| 登记、查询、手动刷新与停止策略跟踪 | 5 | 5 |
| 列出文件夹，整理、删除自己的研究记录 | 1 | 7 |
| **合计** | **18** | **25** |

网页和 Agent 分别通过 REST 与 MCP 调用同一组应用用例。两端负责传输、解析身份、映射入参与错误。Core 负责引用解析、资源归属、业务校验、状态转换、计算与发布。传输适配器直接调用相应的用例。长任务取得收据后由 Worker 持续执行。

下表 REST 路径均相对于 `/api`。`GET` 的筛选、选列和游标使用查询参数。`POST`、`PATCH` 的业务参数放在 JSON 请求体，`DELETE` 使用 `Idempotency-Key` 请求头传递 `request_id`。`?` 表示可选。每个共同入口都接收服务端解析的 `actor`。相同操作在两端使用同一组业务字段和原因码，HTTP 状态码只用于 REST。文件夹与历史记录的管理写操作仅向研究者本人的 REST 会话开放。

实验和批次排队后返回 `202`。创建文件夹或登记前瞻检验返回 `201`。取消、刷新和停止返回 `200` 与本次操作的收据。删除成功返回 `204`，响应体为空。

本设计中的 “MCP v2” 指产品的第二版工具契约。客户端与服务端在初始化时协商 MCP 协议版本。工具通过 `tools/list` 声明输入和输出 schema，`tools/call` 调用。成功时从 `structuredContent` 取得业务结果，执行错误用 `isError` 表达。[MCP 工具规范](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) · [MCP 初始化与版本协商](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)

### 发现、编译与历史执行

| MCP 工具与入参 | REST 接口 | 核心返回 | 共同业务入口 |
|---|---|---|---|
| `lookup_catalog(q?, ids?, kinds?, market?, frequency?, catalog_ref?, data_ref?, limit?, cursor?)` | `GET /catalog/entries` | 起始页给语言、市场与可用数据引用。按词搜索给有界摘要，按 ID 展开字段或算子定义、覆盖区间、SDK 符号或编写示例。指标详情给出 `detail.metric_key={id,version}`，可供 `list_experiments` 排名和报告清单核对。返回 `catalog_ref`、适用的 `data_ref` 或 `data_source_ref` 及 `next_cursor`。`q` 与 `ids` 互斥 | `Catalog.lookup` |
| `validate_plan(plan, context)` | `POST /research-plans/validate` | 返回 `valid`、定位到字段和公式位置的 `issues[]`。接受草稿的局部公式诊断。完整方案通过时给 `compile_hash`、阶段依赖、预热与成熟边界、规模和证据估计。历史策略漏填起始账户时，内联与引用均返回 `valid=false`、`INITIAL_STATE_REQUIRED` 和 `/context/run/initial_state`。调用后实验数不增加 | `Plans.compile` |
| `run_experiment(plan, run, request_id, expected_compile_hash?, derived_from?, folder_id?, name?, hypothesis?)` | `POST /experiments` | 受理返回 `202` 与 `experiment_id`、`state`、`plan_ref`、`signals`、`replayed`、轮询提示和生效的证据策略。省略文件夹时归入当前研究者的默认文件夹 | `Experiments.submit`，复用 `Plans.compile` |
| `get_experiment(id, include_plan?)` | `GET /experiments/{id}` | 状态、进度、`run.data_ref`、规范化的 `run.period`、方案和信号引用。`include_plan=true` 同时返回可复用的 `plan` 和按信号名展开的 `resolved_signals`。成功时带最多 64 个指标摘要及 `result_ref` | `Experiments.get` |
| `list_experiments(filters?, metric?, select?, order_by?, limit?, cursor?)` | `GET /experiments` | 有界摘要行和 `next_cursor`。传 `metric` 时，默认按所选指标降序、默认返回本次用于排序的指标值。省略 `metric` 的普通列表默认按创建时间降序。显式 `order_by` 和 `select` 分别覆盖排序和选列，最后按 `experiment_id` 升序解同值，再分页。日期为可选筛选条件。每次实验各占一行，即使复用同一方案、信号或采用不同研究区间。未选择该指标和所选指标无有效数值的实验均不入该榜。有效零值照常排序。每个指标值携带自己的实际统计区间。续页固定该次查询对应的成员和已发布版本 | `Experiments.list` |
| `cancel_experiment(id, request_id)` | `POST /experiments/{id}/cancel` | 取消收据、实验 ID、当前状态及 `replayed` | `Experiments.cancel` |

例如网页将流程 A 的 JSON 提交到 `POST /api/experiments`，Agent 将该 JSON 作为 `run_experiment` 的 `arguments`。两个适配器都调用 `Experiments.submit(actor, input)`。网页收到 HTTP 202，Agent 收到结构化收据，二者可凭同一个 `experiment_id` 查询。Worker 从已受理的实验取工作，关闭网页或断开 MCP 会话不影响执行。

按新数据重跑时，从原实验或前瞻记录取得 `plan_ref`，从目录取得新的 `data_ref`，用新 `request_id` 调用同一个 `run_experiment`。`derived_from` 可指向原实验 ID 或前瞻已发布的结果版本，Core 校验归属并记下来源。从因子进入策略时，新的策略明确接收 `signal_ref`。比较已有结果时，分别读取所选指标及各自的统计区间。

### 批量执行研究

| MCP 工具与入参 | REST 接口 | 核心返回 | 共同业务入口 |
|---|---|---|---|
| `submit_research_batch(batch_kind, scope, items, request_id)` | `POST /research-batches` | `202`、`batch_id`、状态、`item_key → experiment_id`、`replayed`。任一项非法会整批拒绝，问题定位到 `item_key`，创建的子实验数为零 | `Batches.submit` |
| `get_research_batch(id)` | `GET /research-batches/{id}` | 聚合状态、进度、按提交顺序排列的子实验 ID、各项状态、失败原因和已发布的 `result_ref` | `Batches.get` |
| `list_research_batches(filters?, limit?, cursor?)` | `GET /research-batches` | 本研究者的批次摘要、各状态数量及 `next_cursor` | `Batches.list` |
| `cancel_research_batch(id, request_id)` | `POST /research-batches/{id}/cancel` | 整批取消收据、状态和 `replayed`。已完成子实验的结果仍可读取 | `Batches.cancel` |

`batch_kind` 接受 `factor_evaluation`、`strategy_sweep` 和 `independent_strategies`。`scope` 固定共同的 `data_ref`、`period` 和 `universe_ref`。`items` 有 1 至 20 项，每项显式给唯一 `item_key`、`plan`。因子可选 `evidence_level`，策略须给 `initial_state`。每项可有自己的 `derived_from`、`name` 和研究备注 `hypothesis`。共享区间与单次提交采用相同的截止默认值。参数扫描的方案共用信号定义，独立策略各自记账。固定买入规则单跑按 `asset` 选证券。放入批次后，`Batches.submit` 在每个可能发出该买入目标的调度日，用冻结快照核对当日共同池成员。池外或成员不可核验时返回 `INVALID_PLAN`、该项 `item_key` 与字段路径，整批零受理。通过后成交与单跑相同，成交日退出股票池也不会取消此前已定的目标。受理时整批共用一个事务，执行后可以出现部分成功。每个子结果都通过 `read_result` 与 `read_evidence` 读取。

### 结果与证据

| MCP 工具与入参 | REST 接口 | 核心返回 | 共同业务入口 |
|---|---|---|---|
| `read_result(result_ref)` | `GET /results/{ref}` | 结果清单、指标定义、列和单位、区间、覆盖、可读表和证据目录 | `Results.read`，清单查询 |
| `read_result(result_ref, table, select?, where?, limit?, cursor?)` | `GET /results/{ref}/tables/{table}` | 该表的一页完整记录、口径、覆盖、`next_cursor`，支持下钻的行带 `evidence_ref` | `Results.read`，记录查询 |
| `read_evidence(evidence_ref, where?, select?, limit?, cursor?)` | `GET /evidence/{ref}` | 特定版本的逐股样本、决策或交易事件页，以及可用状态 | `Evidence.read` |

`where` 只接受清单中该表声明的类型化字段。REST 将该对象作为一个名为 `where` 的 URL 编码 JSON 查询参数。证据清单区分 `not_recorded`（提交时未采集）、`expired`（曾采集，已过期）、`available`。可用集合中没有匹配记录时返回空行集。结果表按表名读，逐股样本和执行记录按证据引用读，过期后续页同样返回过期状态。

| 结果清单中的表或证据 | 记录粒度及主要列 |
|---|---|
| `factor_summary`、`factor_daily_stats` | 前者按指标、预测周期和统计区间汇总。后者逐信号日提供覆盖计数，选了 Rank IC 才提供 `rank_ic,reason` |
| `factor_missing_counts` | 每个信号日按阶段、周期和实际主因计数。缺分阶段的周期为 `null`，标签阶段指定周期。只刊登正数 |
| `factor_quantile_returns` | 选了 `quintile_returns` 时发布。一行对应一个信号日、预测周期和分组，给出组内有效证券数和收益 |
| `portfolio_summary`、`portfolio_daily_account` | 清单的只读 `valuation_basis` 标记原发布口径。新策略的 `session_close` 以收盘净值计算日收益、累计收益和回撤。旧报告的 `post_open` 读取当时开盘成交后的账户、费用、净值和收益。`last_valued_at` 给出该版本实际最后估值时点。可选读指数收盘点位、相对本次基点的累计收益及缺失原因 |
| `terminal_holdings` | 每只期末实际持有的证券一行，含股数、可卖股数、账户时点及可用的收盘市值。随结果版本保留。空仓可读空页 |
| 逐证券样本与执行证据 | 因子样本以信号日、证券和标签周期关联得分与收益。交易事件以决策 ID、订单 ID 关联目标、成交或拒绝原因 |

### 策略的持续跟踪

| MCP 工具与入参 | REST 接口 | 核心返回 | 共同业务入口 |
|---|---|---|---|
| `start_forward_test(plan, data_source_ref, request_id, initial_state)` | `POST /forward-tests` | `forward_test_id`、`plan_ref`、`signals`、登记时间、首个可观察交易日、状态和 `replayed`。仅接受策略。登记时给出新账户的初始现金，持仓从零开始 | `ForwardTests.start` |
| `list_forward_tests(filters?, select?, limit?, cursor?)` | `GET /forward-tests` | 本人的观察项目、状态、进度、相应 `result_ref` 和 `next_cursor`。可按所选 ID 筛选后读取同口径结果 | `ForwardTests.list` |
| `get_forward_test(id, view?, include_plan?, limit?, cursor?)` | `GET /forward-tests/{id}` | 默认读轻量详情。`include_plan=true` 取得可复用的冻结策略和具名信号定义。`view=publications` 配合分页，返回每个已发布版本的 `result_ref, published_at, decision_through` 及 `next_cursor` | `ForwardTests.get` |
| `refresh_forward_test(id, request_id, selected_ids?)` | `POST /forward-tests/{id}/refresh` | 从上次已完成的下一个交易日续算。返回 `decision_through`。`queued / already_queued` 给出已受理区间，`up_to_date` 表示已追平，`waiting_for_data` 指出缺的日期和输入，`execution_blocked` 给出原目标和计算阻因 | `ForwardTests.refresh` |
| `stop_forward_test(id, request_id)` | `POST /forward-tests/{id}/stop` | 受理停止即固定最后发布版本，返回 `stop_cutoff`、该版本的 `result_ref` 和 `replayed`。在途推进退出后可读其最终状态。尚无发布时引用为空 | `ForwardTests.stop` |

登记保存策略规则、起始本金、跟踪生效交易日和数据来源。Core 解析引用后也校验类型。因子实验可提供信号给策略，只有策略本身登记跟踪。用户点「刷新」或明确委托 Agent 刷新时才受理新工作。新行情发布后只查看详情，仍读到上次已发布的结果。相同 `request_id` 重放原收据。用户主动再点一次使用新键，从上次连续完成的日期继续。配额要求选择项目时，`selected_ids` 传获准选择的项目 ID。

### 文件夹与研究记录管理

| MCP 工具或调用方 | REST 与入参 | 核心返回 | Core 入口 |
|---|---|---|---|
| `list_research_folders(limit?, cursor?)` | `GET /research-folders` | 本人的文件夹 ID、名称、默认或系统标记及 `next_cursor` | `Folders.list` |
| 研究者 REST | `POST /research-folders`，`name, request_id` | `201` 与新建普通文件夹的收据。同一研究者下重名返回冲突 | `Folders.create` |
| 研究者 REST | `PATCH /research-folders/{id}`，`name, request_id` | `200` 与更名收据，文件夹 ID 和类型保持稳定 | `Folders.rename` |
| 研究者 REST | `DELETE /research-folders/{id}`，`request_id` | 空的普通文件夹删除成功返回 `204`。系统文件夹或非空文件夹返回冲突 | `Folders.delete` |
| 研究者 REST | `PATCH /experiments/{id}`，`name?, folder_id?, hypothesis?, request_id` | `200` 与本次整理后的实验 ID、名称、文件夹和研究备注。至少提供一个修改字段，`hypothesis: null` 清空备注 | `Experiments.organize` |
| 研究者 REST | `DELETE /experiments/{id}`，`request_id` | 终态实验删除成功返回 `204`，活动实验返回冲突。派生实验已冻结的定义与来源记录继续可查 | `Experiments.delete` |
| 研究者 REST | `DELETE /forward-tests/{id}`，`request_id` | 已停止项目删除成功返回 `204`，运行中的项目返回冲突 | `ForwardTests.delete` |

接口验收时用研究者本人及有相应授权的 Agent 分别发起请求。对共同开放的操作，两端返回相同的资源身份、版本、业务状态和原因码。对 REST 独有的管理操作，验收所有者权限和删除约束。

<a id="user-flows"></a>

## 4. 三条端到端用户流程

以下为可重复的合成验收算例。`T0` 至 `T26` 代表 27 个顺序交易日。合成日历 `Asia/Shanghai` 中，`T0` 为 2025-08-04，`T20` 为 2025-09-01，`T21` 为 2025-09-02，`T26` 为 2025-09-09。行情到 `T26` 为止。合成日历按周一至周五开市，足以推算之后的交易日。请求使用日历日期和带偏移量的时间戳。`C1`、`D1`、`S1` 等均为示例引用，调用者从相应响应中取得。

### 共同算例

- 目录 `C1` 和快照 `D1` 提供合成测试池 `U30`，包含 30 只全期有效的证券 `A01` 至 `A30`，另有市场规则 `M1` 与成本模型 `K1`。`T20` 是算例日历中某月的首个交易日。
- 设 20 日涨幅为 `m`。`A01` 至 `A12` 的 `m` 依次为 1% 至 12%，`A13` 至 `A30` 的 `m` 依次为 −18% 至 −1%。每只证券的 `T0` 收盘价为 `10 / (1 + m)`，至 `T20` 线性变化到 10 元。无公司行动。`T20` 至 `T26` 分别为 2025 年 9 月 1、2、3、4、5、8、9 日。`T21` 的开盘价和收盘价均为 10 元，至 `T26` 的开盘及收盘价按各证券的五日收益线性变化。
- 从 `T21` 开盘到 `T26` 开盘，`A01` 至 `A12` 的收益依次为 **−5%、−6%、−3%、−4%、−1%、−2%、1%、0%、3%、2%、5%、4%**。`A13` 至 `A30` 的收益依次为 −24% 至 −7%，间隔一个百分点。所有证券都有报价，唯有 `A12` 在 `T21` 禁止买入。
- `M1` 要求每手 100 股。`K1` 的佣金为成交额的万分之三，最低佣金、过户费、印花税和滑点均取零。算例的期末开盘价与收盘价相同，下文同时可核对期末持仓的收盘估值。期末保留实际持仓。排序策略为费用预留现金，向下取整，拒单的份额留作现金。

<a id="flow-factor"></a>

### 流程 A · 只做因子评估

研究者在网页选“评估因子”，或让 Agent 评估 20 日动量对未来 5 个开盘到开盘交易日间隔的预测能力。本例选 `[5]`。研究区间为 9 月 1 日至 9 日，首日前的 20 个交易日只供打分预热。

```json
{
  "request_id": "factor-01",
  "hypothesis": "近期涨幅较高的股票，随后五个交易日的收益也更高。",
  "plan": {
    "language_version": 1,
    "catalog_ref": "C1",
    "task": {
      "kind": "factor_evaluation",
      "signal": {
        "universe_ref": "U30",
        "decision_at": "after_close",
        "direction": "higher_is_better",
        "expression": "rank(pct_change(close, 20))",
        "neutralization": "none",
        "missing": "exclude_and_count"
      },
      "label": {"price": "adjusted_open", "entry_offset_sessions": 1, "holding_sessions": [5]},
      "metrics": ["mean_daily_rank_ic", "quintile_returns"]
    }
  },
  "run": {
    "data_ref": "D1",
    "period": {"decision_from": "2025-09-01", "decision_to": "2025-09-09"},
    "evidence_level": "detailed"
  }
}
```

1. `lookup_catalog` 找到字段、算子、股票池和版本。将上例的 `plan` 和 `context={mode:"historical", run:…}` 传给 `validate_plan`。预检给出 20 个交易日的预热。最后一个打分日 `T26` 的五日收益按日历要到 9 月 17 日开盘才可观察。预检只推算日期，执行只读取到 9 月 9 日收盘。
2. 将示例传给 `run_experiment` 或 `POST /api/experiments`。两端进入 `Experiments.submit`，取得 `experiment_id=E1`、`plan_ref=P1` 和 `signals={subject:S1}`。诊断是可选读操作，正式提交会再次执行校验。
3. `get_experiment(E1)` 成功后返回 `R1`。`read_result(R1)` 给出表清单。每天给 30 只股票打分，共 7 个打分日。`T20` 在 `T21` 开盘入场、`T26` 开盘期满，30 对样本的五日 Rank IC 为 **0.997330**。`T21` 至 `T26` 共有 180 个分数，五日收益均超出研究区间，每天的 `paired=0`、`rank_ic=null`。全期只有一个有效日，五日平均 Rank IC 取该日的值。用同一数据只保留 `A01` 至 `A12` 做反例，按当前指标口径应返回 `rank_ic=null`、原因为 `sample_insufficient`。这 12 对数值的数学秩相关为 0.958042。
4. 从结果行取 `EV1`，按 `asset=A12` 读取逐股证据。共同算例给定 A12 的 20 日涨幅为 12%。这页实际返回 9 月 1 日 A12 的最终分数 `1.0` 和五日收益 `0.04`。9 月 2 日 A12 同样有分数，五日收益为空。若另选 `[1,5]`，9 月 5 日的分数可用于一日指标（9 月 8 日开盘到 9 日开盘），五日收益仍未到期。对同一段选择 `[1,5,20]` 时，三个周期的有效日数依次为 5、1、0。最后一个打分日仍有分数，20 日指标为 `null`。

<a id="flow-direct"></a>

### 流程 B · 直接做策略回测

研究者要测“每月首个交易日定期买入 A01，每次成交额最多 1,000 元，手续费另付”。这是本版不依赖信号的一种直接策略，用来说明第二条流程。网页或 Agent 随完整实验请求提交配置，金额写在 `plan.task.strategy.policy.amount`，初始账户的 5,000 元写在 `run.initial_state.amount`。调仓时由策略自动生成目标。

```json
{
  "request_id": "direct-01",
  "plan": {
    "language_version": 1,
    "catalog_ref": "C1",
    "task": {
      "kind": "strategy_backtest",
      "strategy": {
        "schedule": {"at": "after_close", "rule": "first_session_of_month"},
        "policy": {
          "kind": "buy_notional",
          "asset": "A01",
          "amount": "1000.00",
          "currency": "CNY",
          "fee_budget": "in_addition"
        },
        "execution": {"at": "next_open", "market_rules_ref": "M1", "cost_model_ref": "K1"}
      }
    }
  },
  "run": {
    "data_ref": "D1",
    "period": {"decision_from": "2025-09-01", "decision_to": "2025-09-01", "observe_through": "2025-09-02T15:00:00+08:00"},
    "initial_state": {"kind": "cash", "currency": "CNY", "amount": "5000.00"}
  }
}
```

1. 编译器只需行情、日历、账户、市场和成本规则。`T20` 满足月初规则。网页调用 `POST /api/experiments` 或 Agent 调用 `run_experiment`，经 `Experiments.submit` 得到实验 `ED`、方案 `PD` 和空信号映射 `signals={}`。
2. `T21` 开盘以 10 元成交 100 股，成交额 1,000.00 元，费用 0.30 元。账户剩余现金 **3,999.70 元**，持有 A01 共 100 股。
3. 通过 `get_experiment(ED)` 取得 `RD`，读取 `portfolio_daily_account` 即可看到现金、净值和当日费用。需要解释目标与持仓的差异时可读执行证据。若把同一可交易开盘价改为 10.50 元，每手 100 股，一手成交额 1,050 元超过上限，当次买入 0 股，现金保持 5,000 元。

<a id="flow-from-factor"></a>

### 流程 C · 从因子报告进入策略回测

用户在流程 A 的报告上点“用这个信号做回测”。网页和 Agent 从 `get_experiment(E1)` 取 `signals.subject=S1`，并从 `run` 预填 `data_ref`、`decision_from` 和 `decision_to`。三个值均可改。新回测按自己的末日解析默认观察截止，也可由研究者显式延长。预填信号来自 `signals.subject`。逐股样本等级、标签周期及原 `observe_through` 均属于来源实验。研究者另选持仓数、调仓、成交规则与初始账户。本例沿用 D1 和原日期，每十个交易日调仓。

若要看或编辑公式，两端以 `include_plan=true` 读取 `plan` 和 `resolved_signals.subject={signal_ref,catalog_ref,definition}`。查看后直接复用 S1 时继续提交 `{signal_ref:"S1"}`，信号按原目录 C1 解释。若研究者修改公式，将新定义内联提交，受理后取得新信号身份，E1 仍引用 S1。

```json
{
  "request_id": "portfolio-01",
  "derived_from": {"kind": "experiment", "experiment_id": "E1"},
  "plan": {
    "language_version": 1,
    "catalog_ref": "C1",
    "task": {
      "kind": "strategy_backtest",
      "strategy": {
        "schedule": {"at": "after_close", "every_sessions": 10, "anchor": "first_decision"},
        "policy": {
          "kind": "top_k_equal_weight",
          "score": {"signal_ref": "S1"},
          "k": 10,
          "tie_break": "asset_id",
          "fee_budget": "within_target"
        },
        "execution": {
          "at": "next_open",
          "market_rules_ref": "M1",
          "cost_model_ref": "K1",
          "unfilled": "cancel_remainder"
        }
      }
    }
  },
  "run": {
    "data_ref": "D1",
    "period": {"decision_from": "2025-09-01", "decision_to": "2025-09-09"},
    "initial_state": {"kind": "cash", "currency": "CNY", "amount": "1000000.00"}
  }
}
```

1. 两端将确认后的完整 `run` 交给 `Experiments.submit`。`derived_from` 记录来源 E1。改变预填值只影响新回测。提交后获得实验 `E2`、方案 `P2`、`signals={selection:S1}`。选择 `R1` 作为 `signal_ref` 会得到引用类型错误。策略使用原打分定义，无需读取未来标签或 Rank IC。
2. 七个交易日中只有 `T20` 触发十日调仓。`T20` 收盘后选出 `A03` 至 `A12`，每只目标权重为 10%。本例从现金起步，`T21` 开盘成交前账户仍有 1,000,000 元，每只目标此时折合 100,000 元。开盘价为 10 元，费用计入目标预算，每只可买 `floor(100000 / (10 × 1.0003) / 100) × 100 = 9,900` 股。九只成交，A12 买单被拒，该份额保留为现金。已有持仓隔夜涨价时，同样的收盘权重会换算出不同股数，见验收场景 5。
3. `get_experiment(E2)` 返回 `R2`。读取账户表可核对下列结果。

| `R2` 中的事实 | 独立计算 |
|---|---:|
| 目标证券数 / 实际成交证券数 | 10 / 9 |
| 成交额 | 9 × 9,900 × 10 = 891,000.00 元 |
| 费用 | 891,000 × 0.0003 = 267.30 元 |
| 成交后现金 | 108,732.70 元 |
| `T26` 收盘持仓市值 | 891,990.00 元 |
| `T26` 收盘净资产 | **1,000,722.70 元** |

用户追问“第十只为什么没买到”，可以通过两种传输方式读取同一条事实。

```text
MCP    read_evidence(evidence_ref="EV2", where={asset:"A12", session:"2025-09-02"})
REST   GET /api/evidence/EV2?where=%7B%22asset%22%3A%22A12%22%2C%22session%22%3A%222025-09-02%22%7D
Core   Evidence.read(actor, {evidence_ref:"EV2", where:{asset:"A12", session:"2025-09-02"}})
结果   event_kind=rejected，目标 9,900 股，成交 0 股，执行规则返回 reason=buy_blocked
```

`EV2` 来自 `R2` 的执行证据。报价决定 A12 能否计入标签，买入约束决定它能否实际进入组合。相同证券在两项实验中得到不同的处理，两项结果都可以复核。

<a id="state-and-storage"></a>

## 5. 生命周期、权限与发布

- **幂等受理。** 在同一事务中关联调用者、操作、`request_id`、规范化输入指纹、冻结身份和工作记录。相同意图跨 REST 与 MCP 重试返回原收据。同键不同内容返回 `IDEMPOTENCY_CONFLICT`。主动换数据重跑使用新键，得到新实验。删除已停止的跟踪时，原研究者名下的登记键、规范化参数指纹及原登记收据在该研究者账户存续期间仍可核对。服务端先核对本次调用者的登记权限，再对迟到的同键同参请求重放原收据，显示原 ID 和受理时的 `active`。当前详情为 404。同键改参返回 409。原删除键重试仍为 204。
- **历史状态。** 正常路径为 `queued → running → succeeded`，执行失败为 `failed`。接受取消后经 `cancelling` 到 `cancelled`。内部重试可以有多个尝试，对外共享一个实验 ID。发布和取消都以最新持久状态做条件更新，先提交的状态转换生效。已经受理的取消阻止发布，已经发布的实验返回终态给取消调用者。
- **原子发布。** Worker 先写入并核验不可变分片，再将结果清单引用和成功状态一起提交。崩溃留下的未发布分片可以回收。客户端看到成功状态时，可以读到同版本结果。重试不会再发布第二份终态事实。
- **权限。** Core 分别核对目录、结果读取、研究执行、取消和停止所需的授权。解析 `signal_ref`、`plan_ref`、账户快照、结果和证据时复核研究者归属。`read_result` 和 `read_evidence` 对具备任一种读取授权的委托可见。每次读取时，Core 由已持久化的结果所属资源确定权限。历史实验要求 `research:read`，跟踪各版本要求 `tracking:read`。两者分别覆盖清单、表、证据及续页。复用已发布账户时，同时核对来源读取权和新实验执行权。对自己所属资源缺少相应授权返回 403，对其他研究者的、已删除的或未知的引用返回 404。
- **错误。** 草稿诊断得到 `valid=false` 是一次成功的诊断。正式提交或读取失败时，两端均提供 `code`、`message`、`path?` 与 `retryable`。例如 `INVALID_PLAN` 对应 HTTP 422，`COMPILE_HASH_MISMATCH` 与 `IDEMPOTENCY_CONFLICT` 对应 409，不存在或调用者不可见的引用对应 404，暂时不可用对应 503。MCP 将业务失败作为 `isError=true` 的工具结果交付。协议层格式错误由协议层返回。

### 策略登记与手动续算

`start_forward_test` 用内联策略或已冻结的策略引用、数据来源和明确给出的初始现金登记新跟踪。新账户持仓为空，待执行目标和程序状态从初始值开始。从一份历史回测加入时，只复用策略规则。Core 对直接提交和按引用提交执行相同的任务类型检查。因子方案 P1 不能登记。把它的信号 S1 用在策略 P2 后，可以登记 P2。跟踪名额按策略项目计。

`registered_at` 记录登记成功的时刻。按策略市场的时区和交易日历，`first_session` 取收盘时刻严格晚于 `registered_at` 的第一个交易日。开市日收盘前登记可从当天开始，恰在收盘、收盘后或休市日登记则取下一交易日。首次手动刷新从该日开始。此前的行情可用作 20 日动量的预热，账户交易、策略调仓及绩效统计都从生效日起运行。例如在合成日历的周五 17:00 登记每天收盘后决策、次日开盘成交的策略，周一从空仓和起始现金开始，周一收盘后产生第一个目标，最早周二开盘成交。

例如原回测止于 1 月、11 月 10 日才加入。新跟踪以本次本金起步，1 月至加入前的模拟收益及仓位只属于原回测。首个结果发布后，跟踪累计收益为本次账户净值除以起始本金再减一。尚未发布时进度和结果引用为空。后续手动刷新从 `decision_through` 的下一个交易日继续，沿用该跟踪账户的现金、持仓、可卖数量、待执行目标和程序状态。已完成日的决策和成交只处理一次。[现有策略续算入口](../apps/core/src/thesistrace/daily_track/calculation.py)

例如上次已算到周一，行情已到周三，股票池成分只齐到周二。点「刷新」后报告发布周二结果，`decision_through` 为周二，`data_through` 为周三，`blocked_reason.missing_input` 指出周三缺的股票池。数据补齐后再点一次，从周三继续。相同在途目标复用已受理的工作，每次成功发布有自己的 `result_ref`。只查看报告会读到上次发布的版本。

若周二输入齐全、推进已受理，后来计算因容量不足而未发布，后续手动刷新在仍受阻时返回 200 成功收据。`outcome=execution_blocked`，附真实 `reason`、上次成功的 `decision_through` 和 `target={data_ref,from_session,through_session}`。容量恢复后用新键重试原快照与原区间，从已发布检查点重算。期间即使周三行情已到，也先只发布周二一次。等输入的 `waiting_for_data` 留下具体缺口，尚无已受理目标时 `target=null`。

只记得项目 ID 时，调用 `get_forward_test(id, view="publications")`。项目按真实发布时间从新到旧列出历史版本，包含已停止项目在保留期间的报告。同一时刻发布按 `result_ref` 升序，新发布的报告在新一轮分页中出现。旧报告、账户和已发布指标在项目保留期间可读，各版本执行证据仍按自己的期限管理。每项的 `published_at` 是发布时刻，`decision_through` 是该版算到的交易日。拿该项的 `result_ref` 读清单、账户和期末持仓即可。查询旧版本不会触发刷新，也不要求当天单独生成一份报告。直接用内联策略登记的项目可用 `include_plan=true` 查回冻结规则和原始信号定义。

在历史实验中，策略 B 的回测仍可显式引用策略 A 的期末账户，继承已成交现金、持仓和可卖数量，以 B 首个决策日前一交易日收盘的资产价值为基准重新计收益。B 把那次收盘的持仓市值作为自己的持仓成本，按同一复权单位计算风险。接手首个决策交易日为持有第 1 天。来源策略的成本、高水位、程序状态与未成交目标留在 A。B 的经手资产保留原有的可卖限制，建立成本基准本身不产生交易或费用。对于迁移前已经运行的跟踪，保留其原始账户、收益基准和最后完成的交易日，从已发布的状态继续。切换收盘绩效口径时，迁移须能从可核验的收盘观测建立同口径的基准与序列。旧报告以原 `result_ref` 读回当时的估值口径和数值。继续发布收盘口径的跟踪序列前须验证同口径的历史基准及前缀，无法验证时保留旧报告与检查点并在迁移验证中报告该项目。

停止请求受理时固定 `stop_cutoff` 及最后一个已发布的 `result_ref`。停止操作只结束跟踪。旧报告的账户、待执行目标和估值时点保持原发布值。若刷新正在运行，停止先被受理，则项目进入 `stopping`，此次推进退出后 `last_advance.state=cancelled`、项目 `stopped`。若发布已先提交，则该版仍是有效报告。尚未成功发布过的项目，版本列表为空。

## 6. 存储、批量读取与上下文预算

| 保存对象 | 主要内容 | 保留与用途 |
|---|---|---|
| 实验身份与来源 | 规范化方案、原始表达式、已绑定语义、数据版本、运行条件、请求收据、父实验和生命周期 | 随研究记录保留。共享行情按版本引用。承诺按原条件精确重跑时，还须保有对应快照和可执行版本 |
| 默认成果（`standard`） | 因子的所选指标、日级覆盖及按原因汇总的缺失计数。选了五组收益时另存各组结果。组合的日级净值、现金、成本，以及期末实际持仓和可卖数量。针对已发出的交易意图保留可关联的目标、委托、成交或拒绝原因 | 日级和全期报告随实验保留，执行证据按七天闲置期限保留，只有成功的显式事件读取才续期。受理回执给相对保留期限，发布后清单给实际到期时间 |
| 详细证据（`detailed`） | 选择采集的逐股因子样本含证券、信号日、周期、得分和随后收益 | 从实验成功完成并发布结果时起保留 7×24 小时。阅读不延长。到期后保留清单和 `expired` 状态，需要逐股样本时用新请求重跑。日级与全期报告继续可读 |
| 策略跟踪状态 | 已算到的交易日、采用的数据版本、续算账户、待执行目标、策略内部状态和历次成功发布的结果引用 | 用户手动刷新时，从尚未完成的第一个交易日续算，沿用本项目的收益基准。历史页从已发布记录分页取引用，每版只保留自己的期末账户和继续计算所需状态 |
| 临时数据 | 排序缓冲、可重建的中间矩阵、重复行情副本和调试日志 | 执行完成或运维保留周期结束后回收 |

按 100 个因子、250 个交易日、3,000 只证券和一个预测周期估算，列表约有 100 行指标摘要，按日分析约有 2.5 万行，全部选择详细证据时，七天保留期内的逐股样本最多 **7,500 万行**。这三种问题分别走摘要索引、结果表扫描和按需证据读取。

摘要索引在完整候选集上按指标口径过滤和排序。稳定排序键包含资源 ID。列式结果表按所需列、日期及适用的证券或事件条件读，游标固定查询、排序位置、调用者和快照。分页期间的新结果进入下一次查询，过期游标给出明确的重新查询提示。每页按行数和字节预算返回完整记录，较大的独立载荷通过引用读取。

例如 100 次实验各自测了半年或全年。查询五日平均 Rank IC 前十时，可以省略日期，直接比较各次实验已经发布的指标值。把同一个 20 日动量因子测两次产生两条实验记录，两条都进前十就显示两行。若主动指定 3 月 10–21 日的完整统计区间，只匹配实际测了该段的实验。库里只有全年实验时，这项筛选返回空列表。要得到新的区间指标，就用原方案在该段另跑。查看全年曲线里的三月数据则直接筛选日级结果表。

<a id="acceptance"></a>

## 7. 验收与分阶段切换

验收直接通过 REST 客户端和 MCP 客户端提交三条研究流程，核对两端进入同一业务入口、返回同一类研究记录，并能从已发布的结果继续下一步。MCP 工具列表按授权展示可调用的操作。两端均按第 3 节的传输映射调用 Core，依据已发布结果逐项核对。

<a id="shared-acceptance"></a>

### MCP 与 REST 共用验收标准

同一研究者使用同一市场日历和费用规则。MCP 和 REST 各自在等价的初始数据上跑完整场景。另在同一份数据上交叉提交、读取。相同写入意图只有一个实验，另一端重放时 `replayed=true`。主动改变条件时使用新 `request_id`。下文 E、R、EV 等是测试中从收据、成功详情和结果清单绑定的引用。金额精确到分，收益按未四舍五入的小数核对，容许绝对误差 `1e-12`。[请求与预期业务字段见 JSON 的 x-acceptance](research-api.schema.json)

| 动作 | MCP | REST | 两端共同调用 |
|---|---|---|---|
| 预检完整输入 | `validate_plan(plan, context)` | `POST /api/research-plans/validate` | `Plans.compile` |
| 提交并取得实验 ID | `run_experiment(plan, run, request_id, …)` | `POST /api/experiments`，成功受理 202 | `Experiments.submit` |
| 查到成功状态和结果引用 | `get_experiment(id, include_plan?)` | `GET /api/experiments/{id}` | `Experiments.get` |
| 查期末现金、最后估值及收益基准 | `read_result(result_ref)` | `GET /api/results/{ref}` | `Results.read` |
| 查日级账户、期末持仓、指标 | `read_result(result_ref, table, …)` | `GET /api/results/{ref}/tables/{table}` | `Results.read` |
| 查决策与成交事实 | `read_evidence(evidence_ref, …)` | `GET /api/evidence/{ref}` | `Evidence.read` |
| 在同样区间提交批次 | `submit_research_batch(batch_kind, scope, items, request_id)` | `POST /api/research-batches`，成功受理 202 | `Batches.submit`，子项复用 `Plans.compile` |
| 取消单次实验 | `cancel_experiment` | `POST /api/experiments/{id}/cancel` | `Experiments.cancel` |
| 查批次详情、列表及取消批次 | `get_research_batch`、`list_research_batches`、`cancel_research_batch` | `GET /api/research-batches/{id}`、`GET /api/research-batches`、`POST /api/research-batches/{id}/cancel` | `Batches.get`、`Batches.list`、`Batches.cancel` |
| 列出研究者的文件夹 | `list_research_folders` | `GET /api/research-folders` | `Folders.list` |
| 发现指标版本、排名 | `lookup_catalog`、`list_experiments` | `GET /api/catalog/entries`、`GET /api/experiments` | `Catalog.lookup`、`Experiments.list` |
| 登记、查方案或分页查报告 | `start_forward_test`、`get_forward_test` | `POST /api/forward-tests`（201）、`GET /api/forward-tests/{id}` | `ForwardTests.start`、`ForwardTests.get` |
| 按项目 ID 核对登记是否仍存在 | `list_forward_tests` | `GET /api/forward-tests` | `ForwardTests.list` |
| 手动推进、停止 | `refresh_forward_test`、`stop_forward_test` | `POST /api/forward-tests/{id}/refresh`、`POST /api/forward-tests/{id}/stop` | `ForwardTests.refresh`、`ForwardTests.stop` |

POST、PATCH 先从路径绑定 ID，剩余业务字段放入 JSON 请求体。有对应 MCP 工具时，两端还原相同的业务入参。GET 按路径绑定引用，字段投影、筛选、游标进查询参数。MCP 从 `structuredContent` 取结果。时间使用算例市场时区 `+08:00`。主流程使用 2025 年 9 月的交易日，排行对照另含两个已发布的 2024 年实验。

#### 1. 改日期后，截止跟着本次末日走

从 E1 取出 S1，以 P2 的前十等权策略、D1 和 100 万元本金提交。只把决策末日从 9 日改为 2 日，省略 `observe_through`。预检须与显式填入 2 日 15:00 得到同一 `compile_hash`。从另一端用同一业务键提交等价写法，须返回同一个实验 ID。成功详情的 `run.period.observe_through` 为 2 日 15:00。2 日收盘实有现金 **108,732.70 元**、持仓 **891,000.00 元**、净资产 **999,732.70 元**。查 3 日以后的日表得到空页。

保持决策末日为 2 日，换新键显式观察到 9 日收盘。若复用短区间原键提交这个不同条件，两端均返回 `IDEMPOTENCY_CONFLICT`。2 日后只处理已有意图及估值，9 日持仓市值 **891,990.00 元**，净资产 **1,000,722.70 元**。两次期末相差 **990.00 元**。以同样短区间提交批次，子项须保留 `derived_from=E1`、相同的有效截止与短区间成绩。策略截止早于末日收盘，以及因子显式观察到末日以后，这两种输入均定位到 `period.observe_through`。预检返回 `valid=false`，提交返回 `INVALID_PLAN`。

#### 2. 换快照后，用原信号重算

原实验 E1 的 `S1` 冻结于目录 C1。D2 只交换 A01 与 A03 在 T0 至 T19 的收盘轨迹，T20 起的报价、交易资格和费用与 D1 相同。沿用 S1、P2、本金和日期，唯一改动是 `run.data_ref=D2`。新回执仍为 `signals.selection=S1`、`plan_ref=P2`，新实验保留 `derived_from=E1`。确认后分别从两端读取新结果与 R1。

D1 实有 A03 至 A11。D2 实有 A01、A04 至 A11，每只 **9,900 股**。D2 的 A01 收盘市值为 **94,050.00 元**，按 A03 筛选期末持仓返回空页。9 日 D2 现金 **108,732.70 元**，持仓 **890,010.00 元**，净资产 **998,742.70 元**，比 D1 少 **1,980.00 元**。即使 EV1 的七天样本已过期，这个运行也应成功，R1 仍可读，D1 原有的五日 Rank IC 保持 0.9973303670745273。直接用 P2 提交相同的 D2 运行条件，省略 `derived_from`，所得持仓和净资产应与派生运行一致，两次实验各自有独立记录。若明确指定的快照已不可用，提交返回 `DATA_REF_UNAVAILABLE`。

#### 3. 期末已有买入意图，何时才算成交

直接策略 PD 在 1 日收盘后生成 A01 的千元买入意图，起始现金 5,000 元，成交时点为 `next_open`。本例为核对指定盘中时刻，D1 的附加交易状态记录表明 A01 在 2 日 09:30 已有首笔成交。三个独立实验只改变观察截止，`decision_from=decision_to=9 月 1 日`。按截止时点依次核对清单、日表、期末持仓和执行证据。

| `observe_through` | 已结算账户与期末持仓 | 已发布的收盘净值与执行证据 |
|---|---|---|
| 省略，即 1 日 15:00 | 现金 5,000.00 元，`terminal_holdings` 可读且为空 | 1 日净资产 5,000.00 元，费用 0.00。执行证据保留决策和证券，`event_kind=pending_at_cutoff`，`order_id`、`filled_shares`、`reason` 均为 `null` |
| 2 日 09:30，恰好到成交时点 | 100 股以 10.00 元成交，费用 0.30 元，现金 3,999.70 元。`account_snapshot.as_of` 为 2 日 09:30，持仓当日可卖 0 股，`close_value=null` | 执行事件为 `filled`，有委托 ID 和 100 股成交量。`last_valued_at` 仍为 1 日 15:00，日表只有 1 日 |
| 2 日 15:00 | 现金 3,999.70 元，持仓市值 1,000.00 元 | 2 日净资产 **4,999.70 元**，当天费用 0.30 元。尾段没有新的策略决策 |

用一个每天都调仓的对照策略，仍只允许 1 日产生决策，观察延长到 3 日开盘。按证券筛选实际成交，须只有 2 日买入的 100 股。若尾段错误地在 2 日收盘生成了新意图，就会在 3 日多出一笔成交。

另查 R2 的 A12。它在 2 日开盘已实际尝试买入，规则明确禁止，证据才给 `rejected`、`filled_shares=0`、`reason=buy_blocked`。普通报价缺口走数据诊断，有依据的执行事实才成为成交说明。

#### 4. B 接手 A 的账户，从 B 首日前一收盘重新计收益

用独立快照 DH。来源策略已发布的 AH 在 1 日收盘有现金 0.00 元、A01 共 100 股且全部可卖，当时股价 10 元。A 在收盘后还生成了次日卖出这 100 股的意图。B 的首末日都是周五 5 日，`run.initial_state={"kind":"snapshot","account_ref":"AH"}`，使用 PD，周五没有月初调仓。期间无公司行动，4 日周四收盘价为 11 元，5 日收盘价为 12 元。

Core 检查 AH 归属、币种及实际 `as_of`，要求它不晚于 B 首日前一交易日收盘。用 B 指定的快照与市场规则，被动承接已结算现金、持仓和可卖数量到该收盘，按既有复权单位、公司行动和可卖日历核算。A 的未执行意图、程序状态和历史业绩留在 A。间隔期间没有 B 的策略下单或收益行。

B 的清单须返回 `return_baseline={as_of:9 月 4 日 15:00, net_asset_value:"1100.00"}`。日表只有 5 日一行，现金为零、费用为零、净资产为 **1,200.00 元**。首日收益和全期收益均为 `1200 / 1100 − 1 = 1/11`，约 **9.09%**。期末可读 A01 100 股、可卖 100 股，查询 B 的成交事件返回零条。若 AH 的实际时点已到 5 日 09:30，或 DH 缺可核验的 4 日估值，预检返回 `valid=false` 并指向 `/context/run/initial_state/account_ref`。提交返回 `INVALID_PLAN`、路径 `/run/initial_state/account_ref`，REST 为 422，MCP 为业务错误，两端均创建零个实验。新增策略跟踪仍显式给现金，从生效日空仓起步。

#### 5. 收盘定等权，成交时换算股数

9 月 1 日收盘，账户有 A01 一万股，单价 10 元，现金为零。A01 的 20 日涨幅为 19%，A02 为 20%。策略选出 A02，目标权重 100%。次日即使 A01 的涨幅反超，也执行前一日选定的 A02。次日 A02 开盘和收盘均为 10 元。A01 开盘为 10.50 元、收盘为 11 元。两只均可交易，每手 100 股，费用和滑点为零。唯一改变的参数是 `execution.at`。

| 成交时点 | 下单前可分配净资产 | 期末唯一持仓 | 当日收盘现金、净资产、收益 |
|---|---:|---:|---|
| `next_open` | 105,000 元 | A02 共 10,500 股 | 0 元、105,000 元、5% |
| `next_close` | 110,000 元 | A02 共 11,000 股 | 0 元、110,000 元、10% |

经 `run_experiment → get_experiment → read_result` 核对 `terminal_holdings` 和 `portfolio_daily_account`。如果只买了 10,000 股，说明误用了决策日金额。明确以金额发出的 `buy_notional` 委托继续遵守策略声明的成交额上限。

#### 6. 现金账户的指数从首个报告日收盘起算

流程 B 的本金是 5,000 元。上周五指数收盘 100，本周一为 102，周二为 103.02。清单给 `return_baseline={as_of:null,net_asset_value:"5000.00"}`，指数基点给周一收盘 102。日表两行的 `benchmark_return` 分别为 **0 和 0.01**。若缺周一指数点位，基点日期仍为周一，两行比较都为 `null`，原账户仍能发布。若只缺周二点位，周二比较为空，周三收盘 103.02 点时比较恢复为 1%。场景 4 的 B 接手已有股票，周四指数 110、周五 121，周五指数累计收益为 10%，账户首日收益仍是 1/11。两端核对的是同一次运行中的两套可解释数值。

#### 7. 按发现的指标排名，再看覆盖原因

从指标名 Rank IC 开始，`lookup_catalog` 查到 `detail.metric_key`，将其原样作为排名键的 `id,version` 并加上五日周期。`list_experiments` 返回每次实验自己的记录。点开标准报告 RF40，9 月 1 日有 40 只股票，30 只有分且可配对，五日 Rank IC 为 1。`factor_missing_counts` 在打分阶段只列出预热不足 6 只、缺报价 4 只，两个预测周期共用这两行。9 月 2 日五日标签尚未成熟的 40 只单列。任何一端都能查到这些汇总，标准报告的逐股样本状态为 `not_recorded`。

#### 8. 同一个缺账户问题给同一种预检结果，从因子起草策略只带适用字段

用流程 B 的完整内联策略以及同一策略引用 PD 分别预检，在 `run` 里都遗漏账户。两端均返回 `valid=false` 和同一路径的 `INITIAL_STATE_REQUIRED`，没有编译指纹，实验数增量为零。正式提交须给账户。随后从已采集详细样本、结束于 9 日的 E1 取得 S1、快照和决策日期。新策略把末日改为 2 日，给新本金，省略截止。其成功详情以 2 日收盘为截止，收益来自新账户。原 E1 的末日和采集选项仍可由原引用读到。

#### 9. 从跟踪项目找回冻结规则、旧报告和当时的账户

直接登记含 S1 的内联策略，尚无历史实验或报告时，`get_forward_test(id,include_plan=true)` 已可返回策略的调仓规则及 S1 的原始公式，`view=publications` 为空。用另一跟踪项目验收历史读取。该项目 16、17 日先后发布，清空客户端缓存后只用项目 ID 请求一页一条。第一页返回 17 日版。另一端手动刷新并成功发布 18 日版后，原游标续页应恰好返回 16 日版，新查询依次返回 18、17、16 日版。每项含发布时间和算到的交易日。以 16 日版引用读清单，应见 5,000 元现金、零持仓。17 日版是 3,999.70 元现金、100 股。两个账户的引用各归原版。到 18 日，三个版本的指数基点仍是 16 日收盘 200 点。项目停止后，原列表和原结果继续可读。B 若以 16 日版的账户启动一笔 17 日的月初调仓策略回测，应从 5,000 元空仓接手，17 日无月初调仓。迁移前已发布的版本也按真实发布时间列出，读取原账户和原指标版本。若原版未发布收盘指数比较，`benchmark_baseline=null`。

#### 10. 停止与发布同时发生，以先提交的操作为准

16 日已发布空仓报告，次日有待执行的 1,000 元买入目标。即使 17 日行情已到，只点停止也应保留 16 日版和 5,000 元现金。若已经手动刷新，停止先受理，项目先返回 `stopping`，在途计算退出后返回 `stopped` 且此次推进为 `cancelled`，列表仍只有 16 日版。若 17 日的发布先提交，停止返回 17 日版，账户中有 100 股、3,999.70 元现金，16 日版仍可找回。重复同一停止请求只重放原收据。

#### 11. 找回原先按开盘记账的报告

同一证券持有 100 股、现金为零，基准 1,000 元。两个交易日开盘分别为 10 元、9 元，收盘为 12 元、12.50 元。旧版 `post_open` 应读回日净值 1,000、900 元，累计收益 −10%、最大回撤 10%。同样资产起步的新回测 `session_close` 应得到 1,200、1,250 元，累计收益 25%、最大回撤 0。两端按各自的原引用读清单、日表和汇总。归档账户停在开盘时，期末行的 `close_value` 为空。

#### 12. 接手账户的首次止损和持有天数

A 持有成本 10 元、已可卖的 100 股，B 接手前一收盘为 8 元。以 800 元为起点，在周五仍收 8 元时继续持有。周一收 7.20 元，B 的 10% 止损触发，周二开盘按 7.20 元清仓。零费率下期末现金 720 元。另用价格恒为 8 元、持有满两天才退出的策略验收，周五为第 1 天，周一为第 2 天，只有周二一笔成交。

#### 13. 显式观察盘中时刻的单证券账户

本例单独提供盘中状态证据，仅验收显式要求观察到某个瞬间的账户。周一决定限额买入 1,000 元，账户 5,000 元。周二已证实 10:30 才首笔成交，价格 10 元。观察到 09:30 时，仍有 5,000 元、零持仓，目标待执行，查成交和拒单均为空。观察到 10:30 时，购入 100 股，含 0.30 元费用后剩 3,999.70 元，最后完成的日净值仍属周一。只有日线时，09:30 截止得到明确的时间诊断。观察至收盘则可以使用该日已发生的开盘价。

#### 14. 周二推进受阻，周三再点刷新

先发布周一空仓版，周二买单的输入齐备，计算因容量限制受阻。周三刷新时，两端应读到 `state=blocked`、`outcome=execution_blocked`、周一的 `decision_through` 以及首末日都是周二的原目标和真实阻因。容量恢复后新键只重试周二，在途再点能取回同一目标。发布历史从周一版增加到周一、周二两版，周二只有一笔 100 股成交。下次主动刷新再处理周三。

#### 15. 核对因子指标、预检规模与固定证券批次

| 场景 | MCP 和 REST 可分别核对的结果 |
|---|---|
| 同时评估 Rank IC 和五分位收益 | 清单列全两个算法版本及其结果表。30 个得分不同、实际收益均为零的配对使 Rank IC 为空、有效日数为 0。五组各 6 只、平均收益均为 0、分组指标有效日数为 1 |
| U40 中的实际有效覆盖 | 预检估计最多 40 只、预热 20 日。发布后按日读到周一 30 只、周二 12 只可打分。周二缺报价 28 只。缺失原因可用标准报告读取 |
| `buy_notional` 单跑与批跑 | A01 属于 U30，两个入口的单跑和批跑均买 100 股，现金 3,999.70 元。混入池外 A31 时按成员和字段定位，整批和子实验增量均为零。另验第二天退池，月初已定的目标仍可成交，逐日买入的策略因第二个决策日不合格被整批拒绝 |

#### 16. 删除后跨端重发登记

用键 K 登记，发布过报告后停止，由所有者通过 `DELETE /api/forward-tests/{id}` 和 `Idempotency-Key` 删除。两轮分别从 MCP、REST 首次登记，再从另一端发同一个 K。相同业务内容返回原 ID、`replayed=true` 和原登记收据，项目增量为零。改了本金仍用 K 则返回 `IDEMPOTENCY_CONFLICT`。按原 ID 查列表为空，读详情、翻原列表游标、读旧结果和证据均为 `NOT_FOUND`。所有者重发同一删除键仍得 204。主动用新登记键可得到不同 ID。

#### 17. 相同结果读取入口，逐次核对来源授权

在同一研究者名下准备一份历史策略报告和一份跟踪报告。只授予 `tracking:read` 时，能列跟踪版本并读其清单、表和证据。读取这位研究者的历史报告或证据得到 `FORBIDDEN`（HTTP 403）。只授 `research:read` 时反向验收。换其他研究者的引用得到 `NOT_FOUND`（404）。再在两页读取之间收回跟踪授权，原游标的续页应拒绝。用跟踪账户启动历史实验，只有 `research:execute` 与该来源的读取权同时具备才受理。旧版本和直接传引用走同一规则，拒绝的读取不续证据期限。验收在两个适配器传入等效授权。真实研究者会话另作所有者对照。

<a id="acceptance-sell-before-buy"></a>

#### 18. 同一日频阶段先卖后买，手续费和整手共同限制买入

`stage_sell_before_buy` 设定初始现金为零，已有 A02 共 200 股，全部可卖。周一收盘策略改持 A01，目标权重 100%。每手 100 股，买卖双方各按成交额收 0.03%，无其他费用和滑点。周二 A01 开、收盘均为 10 元，A02 开盘 10 元、收盘 11 元。输入只有日线和阶段交易限制。按证券代码遍历会先遇到 A01。

| 本次成交阶段 | 卖 A02 后到账 | 实际买入 | 周二收盘现金 / 净资产 |
|---|---:|---|---:|
| 次日开盘 | 1,999.40 元 | A01 100 股，含费支出 1,000.30 元 | 999.10 / 1,999.10 元 |
| 次日收盘 | 2,199.34 元 | A01 200 股，含费支出 2,000.60 元 | 198.74 / 2,198.74 元 |
| 次日开盘，A02 禁卖 | 0.00 元 | A01 零股，仍持有 A02 共 200 股 | 0.00 / 2,200.00 元 |

MCP 的 `run_experiment → get_experiment → read_result` 和 REST 的 `POST /api/experiments → GET /api/experiments/{id} → GET /api/results/{ref}/tables/{table}` 共用 `Experiments.submit / Experiments.get / Results.read`。两端的 `terminal_holdings` 和 `portfolio_daily_account` 须逐项一致。三次运行的当日费用分别为 0.90、1.26 和 0.00 元。

<a id="acceptance-selected-factor-metrics"></a>

#### 19. 按选定指标出报告，每次实验各占一行

`selected_metrics_and_ranking` 使用同一个 20 日动量信号和五日收益。先只选五组收益，9 月 1 日有 30 个有效配对。通过 `run_experiment / POST /api/experiments` 提交并查到成功结果，再用 `read_result` 或对应 REST 清单及表接口读取。清单和汇总只列五组收益，日表列出覆盖数，查询 9 月 1 日的五日分组收益应得五行、每组六只。再只选 Rank IC 并把样本缩至 12 只。清单仍列出 Rank IC，9 月 1 日的日表给 `rank_ic=null, reason=sample_insufficient`，全期汇总给零个有效日和 `no_valid_sessions`。

另有两次使用同一信号、同一方案的已发布实验。上半年和全年的五日 Rank IC 分别为 0.08 和 0.06。在仅有这四次实验的研究者账户中，用 `list_experiments` 或 `GET /api/experiments` 直接按五日 Rank IC 降序排列，省略实验 ID 和日期筛选。两端都应只返回上半年和全年这两条独立记录，依次为 0.08、0.06，并附各自统计区间。共同入口分别为 `Experiments.submit`、`Experiments.get`、`Results.read` 和 `Experiments.list`。已选但无有效值的实验仍可打开报告查看原因。

<a id="acceptance-backend-defaults"></a>

#### 20. 只指定指标就能读到成绩和排行

`default_experiment_ranking` 复用同一信号的两个历史实验。全年实验晚于上半年实验创建，五日 Rank IC 分别为 0.06 和 0.08。两端只传五日 Rank IC 的 `metric` 和 `limit=10`，都应先返回上半年 0.08，再返回全年 0.06，每行带该指标实际统计区间。空请求先返回较晚创建的全年实验。显式指定指标升序或创建时间排序时按请求返回。显式只选名称时，行内只含实验 ID、状态和名称。以每页一条取第一页后，另一端显式写出同一生效排序，原游标能读到第二条。

#### 21. 两个等权目标共用只够买一手的现金

`equal_weight_buy_priority` 使用 1,000 元现金和价值 1,000 元、当天禁卖的 A03。收盘选出 A01 和 A02，目标各为 1,000 元。两只股票在次日的开、收盘均为 10 元，每手 100 股，零费用。A02 收盘得分较高时买 A02 一手。两只同分时买证券 ID 较小的 A01 一手。每次都保留 A03 的 100 股，结余现金 0 元、收盘净资产 2,000 元。分别按次开和次收执行，再调换行情行序，按同一优先级得到的持仓应相同。两端读 `terminal_holdings` 与 `portfolio_daily_account` 即可核对。

<a id="acceptance-backend-management"></a>

#### 22. 取消实验与批次后仍能读取已发布的成员报告

`experiment_batch_cancellation` 从默认文件夹提交一个实验，Worker 已开始、尚未发布时取消。两端最终读到 `cancelled` 和空的 `result_ref`。同键重试重放最初的取消收据。另提交两项批次，第一项先发布，第二项仍在运行。这时取消整批，等待第二项结束。详情和列表都应显示批次 `cancelled`，计数为成功 1、取消 1，其他状态为 0。第一项原来的报告仍能读到五日 Rank IC，第二项没有结果引用。

#### 23. 研究者通过 REST 整理记录，通过两个入口读回

`owner_research_management` 依次创建普通文件夹、同键重试、更名、移入已完成实验并修改备注。通过实验详情核对名称和归属，`hypothesis=null` 可清空备注。删除非空文件夹或活动实验返回 409。删除终态实验后原 ID 为 404，删空文件夹后再列目录。成功删除均为 204 空响应。委托身份调用本人专用的管理写操作返回 403。第 16 项另验停止后删除跟踪及同键重试。六项管理操作均直接请求 REST。[本人管理接口字段](research-api-types.md#owner-rest)

### 其他流程验收

| 验收边界 | 可观察的判定 |
|---|---|
| 三条主流程 | 流程 A 独立产出 `R1`，流程 B 在 `signals={}` 时仍能产生决策和成交，流程 C 复用 `S1` 并产生独立的 `E2/P2/R2`。逐项核对文中的数值与拒单证据 |
| 策略成交与收盘估值 | 对两条策略流程分别验证 `next_open` 和 `next_close`。上面的 2,000 元案例应分别得到 2,100 元和 2,000 元收盘净资产。若收盘成交另收 1 元费用，净资产应为 1,999 元。周二收盘后才作出的决策最早在下一交易日执行。若观察截止在周二收盘前，日级表最多列到周一。两个适配器均拒绝估值时点覆盖和任意盘中成交时刻。因子流程沿用方案声明的远期收益标签 |
| 批次与成果 | 非法批次零子实验，合法批次返回稳定成员。整批取消后已发布的子结果仍可读取。按结果引用打开其中一个子实验的报告和明细 |
| 数据时间与计算语义 | 未来标签进入信号时编译失败。后发布的财报对早先决策不可见。打分做到区间末日，提供含下个月报价的快照仍只允许使用区间末日及之前的行情。各周期分别验收有效配对、未成熟数和零有效日返回的空指标。预热不足有原因。在相同输入和语义下，按日期分块与整段计算得到一致的截面结果 |
| 跨端一致性 | 同一写入意图从网页与 Agent 重试只有一个逻辑效果。两端读取同一引用、筛选及版本得到同一业务记录与缺失原因 |
| 故障与竞争 | 发布前崩溃不会暴露部分报告。受理后丢失响应可取回收据。取消与发布竞争只有一个终态。越权引用无法读取或复用 |
| 查询与保留 | 用同一个信号分别跑全年和上半年，准备两个实验 ID。省略起止日期按五日 Rank IC 降序，两次均入选并按数值排列。指定完整统计区间时，只返回实际测了该区间的结果。第七天到期时，逐股样本返回 `expired`，日级和全期指标仍可读。用新请求重跑产生新的样本期限。在足以令第 65 个周期成熟的数据上选择 65 个周期，详情最多给 64 个摘要，完整汇总可翻页取得全部周期，按第 65 个周期排序仍能找到它的值 |
| 策略跟踪 | 登记内联因子、或引用因子方案 P1，均无法创建跟踪。登记含 S1 的策略 P2 时用新本金和空仓开始，快照输入应被拒绝。原回测止于 1 月而 11 月才登记时，第一次刷新从登记的生效日开始，较早行情只用于预热。分别在同一个交易日收盘前、恰好收盘及休市日登记，验收各自的生效日和首笔可成交时点。只查看报告保持原进度。手动刷新到可用日时发布新报告，相同在途目标只产生一次工作。遇到数据缺口指出日期和所需输入 |
| 手动续算 | 上次已算到周一，通过 REST 或 MCP 刷新，新增记录从周二开始。周二承接周一收盘的持仓、现金和待执行目标，各笔调仓只处理一次。从项目可分页找回历次成功发布的引用，停止后可查截止时刻并打开任一保留版本 |

交付以研究流程为单位。先通过 REST 与 MCP 贯通一次因子评估，读出日级报告。再贯通直接策略及信号转回测，提供交易证据，验收批次原子受理与取消。随后扩展全库筛选、稳定分页和按需明细。最后验收前瞻登记、推进、恢复、缺数据后继续与停止。验收客户端直接调用后端。

切换须保全已有研究身份、结果、来源和可用性。涉及数据库变更时使用显式的起止版本、备份、迁移结果记录、失败回滚与重复执行验证。历史中未采集的证据按其原有状态呈现。验收以目标契约和可核对的研究事实为准。

### 历史实现名称对照

本文提出的 `SignalSpec` 对应领域词汇中的可执行 Alpha，`Experiment` 承担一次冻结输入的 ResearchRun 的职责，`ForwardTest` 表达 DailyTrack 的策略跟踪职责。命名和契约生效时应同步领域词汇。两种任务独立执行、MCP 复用 Core 用例、请求使用稳定身份等原则已有对应的决策记录。[领域词汇](../CONTEXT.md) · [研究任务边界](adr/0214-select-factor-evaluation-or-strategy-backtest-within-researchrun.md) · [原生 MCP 适配器](adr/0220-expose-research-agent-access-through-a-native-core-mcp-adapter.md) · [请求与资源身份](adr/0222-keep-research-agent-execution-stateless-and-resource-addressed.md)

新登记的策略跟踪从本次现金与生效日开始。既有 DailyTrack 保留自己的策略来源、原收益基准、已完成的交易日和账户。证据期限与续期方式在受理时告知，历史数据代可用时才能按原条件重跑，因子评估固定使用末日收盘作为行情截止，历史策略按运行条件记录成交与估值截止。实施时记录各项承诺生效的语义版本。[跟踪来源](adr/0103-start-an-explicit-dailytrack-from-a-successful-strategy-backtest.md) · [显式推进](adr/0234-require-explicit-dailytrack-refresh.md) · [结果与明细保留](adr/0099-make-one-immutable-result-bundle-the-research-run-truth.md) · [数据代生命周期](adr/0154-use-a-mounted-current-dataset-head-and-temporary-data-generations.md) · [远期标签截止](adr/0086-classify-forward-label-unavailability-without-filling-it.md)

<a id="backend-refactor"></a>

## 8. 对照当前仓库的后端重构

本节依据本地 `main` 的后端源码（基准提交 `1c1f85726`）讨论业务入口的实施顺序。第 3 节列出本版接口映射。HTTP、MCP、研究 Worker 和持久化可用合成数据独立验收。

### 当前调用链与可以保留的实现

| 后端入口 | 当前调用链 | 对重构的影响 |
|---|---|---|
| `POST /api/research-runs` | `admit_research_run → ResearchRunService.admit → admit_with_outcome` | HTTP 返回 `ResearchRunSummary`，校验拒绝映射为 HTTP 422。底层已有受理回执。[HTTP 路由](../apps/core/src/thesistrace/entrypoints/http.py) · [受理与去重](../apps/core/src/thesistrace/research_run/service.py) |
| MCP `submit_research_run` | `ResearchAgentCapabilityRegistry.submit_research_run → ResearchRunService.admit_with_outcome` | MCP 检查执行权限，复用来源时另查读权限，返回受理或拒绝、是否重放等字段。可直接从这里统一业务回执。[工具注册与调用](../apps/core/src/thesistrace/research_agent/registry.py) |
| 方案预检和执行 | `diagnose_research_spec` 与正式受理共用 `_prepare_research_input`。后者编译公式、检查计算预热与数据覆盖，产生 `ImmutableRunInput` | 对外预检目前只交付 `valid/issues`。提取共享编译模块时要区分可复用的研究规则和一次运行才有的分块执行计划。[冻结输入模型](../apps/core/src/thesistrace/research_run/models.py) · [公式编译器](../apps/core/src/thesistrace/alpha_language/language.py) |
| 结果和证据查询 | HTTP 详情读 `get_detail`，成功后会打开结果包。MCP 轮询读 `get_polling_detail`，取结果再调 `get_result_section`。HTTP 已有部分明细路由也调用后者 | 两端的状态接口都可直接使用轻量轮询。结果继续使用已发布的清单、来源校验和分区读取。[结果读取](../apps/core/src/thesistrace/research_run/result.py) · [因子分区](../apps/core/src/thesistrace/research_run/factor_result.py) |
| 实验列表与排序 | HTTP 调 `list_page`，按页码读取。MCP 调 `list`，用绑定研究者、查询和上一条排序键的游标续读 | 两端共用筛选和排序。新的分页游标还要固定首次查询匹配的实验及其结果版本，确保翻页期间新发布的结果在下一次查询时出现。[列表查询实现](../apps/core/src/thesistrace/research_run/queries.py) |
| 执行恢复和发布 | Worker 按已固定的数据代执行，记录尝试、分块检查点和执行权版本。`_publish_success` 在同一数据库事务中登记已核验的产物、更新终态和结果引用 | 复用现有队列、事务、配额、取消和发布路径。首轮接口重构沿用已有实验 ID 和结果清单哈希。[执行引擎入口](../apps/core/src/thesistrace/research_run/execution.py) · [原子发布](../apps/core/src/thesistrace/research_run/service.py) |

### 共同业务入口放在哪里

建议由现有 `CoreRuntime` 装配下列入口。HTTP 从登录身份、MCP 从委托身份和 scopes 构造 `actor`。Core 按操作检查权限，并校验每个被引用资源的研究者归属。两个适配器各自负责序列化、协议错误和传输预算。模块间用类型化方法直接调用。[运行时装配](../apps/core/src/thesistrace/entrypoints/runtime.py) · [MCP 委托身份](../apps/core/src/thesistrace/research_agent/http_server.py)

| 目标业务入口 | 建议的代码落点 | 需要改动的行为 |
|---|---|---|
| `Catalog.lookup(actor, query)` | 在 `research_authoring` 收口查询，复用 `alpha_language`、现有编写参考及 `data/admission` | 当前 HTTP 返回整份 Alpha 目录，MCP 在注册表内过滤、分页。把搜索、按 ID 展开、字段含义、覆盖区间、数据版本和稳定游标放到共享查询。保留可按主题或符号读取的 Python SDK 编写参考。[HTTP 目录](../apps/core/src/thesistrace/entrypoints/alpha_http.py) · [数据覆盖](../apps/core/src/thesistrace/data/admission.py) |
| `Plans.compile(actor, plan, context)` | 从 `research_run/service.py` 提取 `research_plan` 模块，保留现有 Alpha 编译器和 Python 程序校验 | 输入支持内联或有归属的引用。输出包含规范化规则、字段绑定、语义版本、预热、标签成熟区间、编译指纹和诊断。公式可推导静态依赖，Python 的动态历史读取还须在执行时校验范围。单次受理和批次子任务共享此编译路径。[研究定义](../apps/core/src/thesistrace/research_definition.py) · [批次受理](../apps/core/src/thesistrace/research_batch/service.py) |
| `Experiments.submit/get/list/cancel` | 以 `research_run` 为执行身份和事务的唯一所有者。受理逻辑逐步移入该模块的 `admission.py`，继续使用 `queries.py` | 先核对调用者及当前操作权限，再查幂等回执。命中时即使数据代后来过期也能重放。新意图编译后，在一次事务中复核引用、占用数据代、登记定义与运行、写回执。省略 `folder_id` 时使用当前研究者的默认文件夹，显式传入时校验文件夹归属。列表复用已有 `key_metrics` 摘要与筛选排序查询。[受理命令](../apps/core/src/thesistrace/research_run/models.py) · [查询与游标](../apps/core/src/thesistrace/research_run/queries.py) |
| `Results.read`、`Evidence.read` | 在 `research_run` 提取结果查询，沿用 `publication` 和现有因子、持仓、交易分区读取器 | `result_ref` 经所有者和结果版本解析到清单，`evidence_ref` 再绑定表和范围。因子报告已有日级统计。需要逐股证据时，在执行期间采集得分与标签并按分区保存。[发布读取](../apps/core/src/thesistrace/publication/service.py) · [明细保留](../apps/core/src/thesistrace/publication/payload_retention.py) |

**复用信号是三条流程之间最重要的新能力。** 当前 `ResearchSpec` 已区分因子评估、Framework 策略和 Direct 策略，Direct 可直接提交 Python 程序。现有 `rerun_source` 针对已有策略在当前数据上重跑，不能用来从因子报告提取信号。建议受理时将原始公式、规范化表达式、股票池、中性化、时点和语义版本登记为研究者拥有的不可变定义。`signal_ref` 解析该定义，`plan_ref` 解析完整任务。策略内可引用该信号，也可以不提供任何信号。`derived_from` 单独记录来源，结果清单及其哈希继续标识当次证据。[三种输入分支](../apps/core/src/thesistrace/research_definition.py) · [当前数据重跑](../apps/core/src/thesistrace/research_run/service.py)

### 会改变计算结果的接口决定

1. **数据版本与可复现性。** 当前正式受理取得验证过的 Dataset Head，固定所用数据代直到该次执行结束。目标 `data_ref` 应解析到指定且仍可用的数据代，并在受理事务中保留。预览与提交之间若 Head 移动，应执行原先指定的数据代，或明确返回 `DATA_REF_UNAVAILABLE`。已经发布的报告仍能读取。长期开放历史快照重跑要另定存储承诺。[数据保留与锁定](../apps/core/src/thesistrace/data/lifecycle.py) · [受理时固定数据代](adr/0190-freeze-data-generation-at-researchrun-admission.md)
2. **决策终点与观察终点。** 当前使用一组 `start_date/end_date`。执行器按研究期裁剪标签，常用预测周期为 1、5、20 个交易日。因子评估固定在最后打分日收盘截止。直接策略算例在 `T20` 停止新决策，允许已有意图在 `T21` 成交并在收盘估值。编译器、Worker、检查点与评分器须遵守各任务的时间范围。[标签计算](../apps/core/src/thesistrace/research_kernel/factor.py) · [分块与续算](../apps/core/src/thesistrace/research_kernel/research_chunks.py)
3. **信号、样本与交易口径。** 仓库的 20 日动量写作 `rank(pct_change(close, 20))`。`rank` 的分数范围为 0 至 1，每日至少有 30 个有效配对才报告 Rank IC。`M1/K1` 是本算例明确选择的规则，费用模型需显式指定最低佣金、过户费等设置。目录中的规则只能声明执行器已实现的行为。月初买入模板可编译到已实现的策略决策或新增一个受测的内置规则，现有 Direct Python 及 Framework 的自定义模块继续可表达。[排名算子](../apps/core/src/thesistrace/research_kernel/alpha_builtins.py) · [策略与费用输入](../apps/core/src/thesistrace/research_definition.py)
4. **成交阶段与日终记账。** 当前引擎在下一开盘模拟成交并记录主净值，另有收盘风险估值。重构可复用收盘持仓估值，待当日全部实际成交和费用入账后记录主绩效观测。`next_close` 需要对应的收盘撮合及该阶段的可交易状态。现有沪深 300 基准快照仅有开盘点位，收盘比较需要对应的指数数据和指标版本。[当前执行与估值](../apps/core/src/thesistrace/research_kernel/strategy.py) · [当前基准快照](../apps/core/src/thesistrace/benchmark/snapshot.py)

<a id="backend-delivery"></a>

### 后端实施与验收顺序

第 3 节是本次交付的全部接口。19 项 REST 与 18 个 MCP 工具共用 Core 入口，`read_result` 同时映射清单和表。其余 6 项整理操作由本人 REST 调用。字段与 JSON 样例用于固定输入、默认值及可观察结果。实施时用真实后端验证权限、事务、Worker 发布和持久化结果。首个可运行的研究交付涵盖阶段 1 和 2，以从一端提交 20 日动量、另一端读到同一份五日 Rank IC 报告为验收终点。

| 阶段 | 本轮可以独立交付的行为 | 后端验收 |
|---|---|---|
| 1 · 统一受理和状态查询 | 在已有路由和工具内部共用命令、受理结果、业务错误和轻量状态查询。保留现有权限和数据库受理事务 | 同一研究者先经 REST、再经 MCP 重放同一 `request_id`，仅产生一个运行，受理结果指向同一 ID。改变内容时冲突。读取另一研究者的运行和引用均被拒绝 |
| 2 · 跑通因子评估 | 落地 `Catalog.lookup`、`Plans.compile`、显式数据引用、定义登记与因子研究区间内的评分。产出 `E1/P1/S1/R1` | 用 `U30` 验收 7 个打分日、210 个打分样本、1 个五日收益已成熟的信号日、30 对配对样本和五日 Rank IC 0.997330。12 只子集用于验收样本不足。只请求日级报告时读日级分区 |
| 3 · 打通两条策略路径 | 同一受理入口接受没有信号的 Direct 策略，也接受引用 `S1` 的排序策略。结果接口能追到现金、成交及拒单原因 | 直接策略 `signals={}`。派生策略复用 `S1`，得到新的 `E2/P2/R2`。按次开及次收验证先卖后买、有限现金和冻结名次。在因子案例里 A12 有收益标签，在回测里该股买入被拒。传入结果引用作信号时按字段拒绝 |
| 4 · 榜单、批次与研究记录 | 实现 `Experiments.list` 的默认排行和稳定翻页，贯通批次提交、详情、列表和取消，完成文件夹与实验整理操作 | 只传指标即可读到数值及名次。续页固定首次查询的成员与版本。部分成员已发布时取消批次，原报告仍可读。证据读取区分过期、未采集和零行。本人管理接口核对权限、幂等和删除状态 |
| 5 · 手动跟踪与发布切换 | 实现策略登记、查询、手动刷新、停止及本人删除，完成历史资料迁移 | 同一在途刷新只执行一次，继续上次进度。通过既有结果引用找回原报告及账户。验证停止与发布竞争、原授权、数据迁移回滚和重复执行 |

现有 MCP 注册表声明了 21 个工具。目标工具集见第 3 节，按业务操作和授权逐项切换。编写参考归入目录，单公式诊断归入方案预检，历史及前瞻报告统一按 `result_ref` 读取。批次保留提交、查询和取消，子任务使用同一套编译与受理规则。文件夹由 MCP 列出、由研究者 REST 管理。当前数据重跑通过 `plan_ref` 和新的 `RunSpec` 表达。原跟踪的推进和故障后续算在新契约中统一由手动刷新受理。停止保留独立入口。[当前工具清单](../apps/core/src/thesistrace/research_agent/registry.py) · [批次契约](../apps/core/src/thesistrace/research_batch/models.py)

切换以同一套业务场景验收 REST 和 MCP。先在现有公开契约下完成模块提取，待目标契约覆盖对应能力后切换公开入口和 Agent 后端的工具名、写操作识别及契约测试。历史数据通过带起止版本、备份、回滚和重复执行验证的显式迁移补充定义与引用。既有运行 ID、清单哈希和来源校验保留，历史未采集的逐股样本标记为 `not_recorded`。部署时只提供当期契约。[Agent 工具调用策略](../apps/agent/src/research-code-mode.ts) · [跨进程 MCP 场景](../apps/core/tests/acceptance/test_core_research_agent_mcp_runs.py)
