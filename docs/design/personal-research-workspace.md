# 个人研究工作区设计

研究者通过对话发起研究，也可以从研究记录打开已有成果接着研究。浏览器通过 REST、Pi 和第三方 Agent 通过 MCP 访问同一个研究业务模块。本文称该模块为 Core，它随 Gateway Worker 发布。聊天卡片和研究记录页凭同一个报告引用打开成果。[部署决策](../adr/0264-run-research-apis-on-cloudflare-and-compute-on-contabo.md) · [个人研究工作区](../../CONTEXT.md#个人研究工作区)

## 研究者控制台

开发阶段一次性切换登录后的研究者控制台。普通登录进入空白独立会话，从项目、研究报告或每日追踪的链接登录则回到原位置。公开首页、WorkOS 登录和运营后台分别保留自己的入口。会话、研究记录、每日追踪、数据和个人菜单采用同一份桌面设计。[Figma 研究者控制台](https://www.figma.com/design/itFpv5SfcgQ2hoD34sDQQg/?node-id=2-62)

页面采用 React、TypeScript 和 Vite。shadcn/ui、Tailwind CSS 和 Phosphor 提供控件、样式和图标。React Router 管导航，TanStack Query 管服务器数据和缓存。聊天中的结构化结果使用原生 json-render，历史报告图表使用 Apache ECharts。

用户通过个人菜单提交反馈，服务端投递到 `support@qagentis.com`。每日追踪在创建时确定名称，从回测创建时沿用该回测当时的名称，直接创建时按策略规则命名。

## 项目整体架构

```mermaid
flowchart TB
    Web["浏览器 · AI 工作区"]
    External["第三方 MCP 客户端"]
    Auth["WorkOS · AuthKit / Connect"]
    subgraph Cloud["Cloudflare"]
        Gateway["Gateway Worker + Static Assets<br/>Web、Chat、REST、MCP、共用研究服务"]
        Workspace["每位研究者一个 Durable Object<br/>pi-durable · 项目、对话和工具收据"]
        DB[("D1 · 研究记录、任务、摘要和发布索引")]
        Files[("R2 · 研究报告、限期执行事件和续算检查点")]
    end
    subgraph Contabo["Contabo"]
        Compute["研究执行器"]
        Publish["数据更新与发布"]
        Data[("本地数据版本与索引")]
        Metadata["只读数据入口"]
    end
    Web <-->|页面、Chat、REST| Gateway
    External <-->|MCP| Gateway
    Web -.->|登录| Auth
    External -.->|用户委托授权| Auth
    Gateway -.->|登录回调、验签公钥| Auth
    Gateway <-->|对话、研究工具、完成通知| Workspace
    Workspace <-->|推理| Model["模型供应商"]
    Gateway <-->|受理、读取、发布| DB
    Gateway -->|按权限读报告| Files
    Compute <-->|内部接口领任务和回报| Gateway
    Compute <-->|研究报告和续算检查点| Files
    Compute -->|按固定版本读取| Data
    Publish -->|保存并发布版本| Data
    Metadata -->|读取目录与索引| Data
    Gateway -->|私有连接| Metadata
    Source["行情、财务、行业和指数数据源"] --> Publish
```

团队发布 Cloudflare 工作区应用和 Contabo 研究执行器。Web 的新建研究、研究记录、每日追踪和数据入口共用产品域名，浏览器通过同源 WebSocket 接收 Pi Durable 的会话更新，用 json-render 展示研究回执、结果摘要、比较表和来源。Core 的 35 项 REST 中有 25 项研究操作，另外 10 项处理数据概览、账户初始化、用量和运营数据操作。18 个研究 MCP 工具与 REST 的共同操作复用资源权限、方案校验和受理规则。第三方 Agent 直接使用 MCP。[工作区对象边界](../adr/0263-scope-chat-workspace-durable-objects-to-researchers.md)

WorkOS 管网页登录和 MCP 的标准 OAuth 授权。Gateway 提供 MCP 受保护资源元数据，验证令牌签名、签发方、有效期和接收方。工具按实际授权范围核对操作，按业务记录核对资源归属。权限不足时返回授权错误。本轮在 WorkOS Staging 手动注册公共 PKCE 客户端，用同一研究者分别验收只读和可执行授权。只读客户端能打开本人报告，提交实验会被拒绝；撤权后，已有游标的下一页同样需要重新授权。自动注册客户端的验收延期。[WorkOS MCP 授权](https://workos.com/docs/authkit/mcp) · [客户端可申请的权限](https://workos.com/docs/authkit/connect/token-claims#configure-client-scopes)

D1 保存研究方案、实验和批次、所用数据版本引用、任务、可排序的摘要、报告版本和待投递事件。Contabo 在本地保存行情、财务、行业、指数及其索引。数据节点完成本地发布后，Gateway 核对发布回执并在 D1 登记版本。Gateway 通过私有只读入口读取该版本的字段目录、可用区间和受理所需的索引。研究执行器按冻结版本读取本地数据，通过内部 API 领取任务、回报状态。R2 保存正式报告分片、自回测完成起保留七天的执行事件（查看不续期），以及跟踪继续计算所需的账户和策略状态。每位研究者的 Durable Object 在自己的 SQLite 中保存项目、对话和 Pi 工具收据。[R2 的 S3 接口](https://developers.cloudflare.com/r2/api/s3/api/)

## 一、在项目里找回研究

项目列出其对话中创建的实验，以及用户明确带入对话的实验或报告。Core 受理后即有 `experiment_id`，项目按这个 ID 汇总，同一实验在本项目中只显示一条。引用已发布的具体报告时，消息卡片同时保留 `result_ref`，用于打开当时看到的版本。研究记录原有的文件夹归属由 Core 管理。

**验收示例**

在「动量」的三段对话中分别跑全年和上半年的 20 日动量，又从外部 Agent 创建的第三次实验中带入一份报告。项目里应有三条记录。把第三份报告在本项目再引用两次，仍有三条。在「低波」项目也引用它，两个项目都能打开原报告，Core 中这次实验的 ID 和文件夹保持一致。

## 二、从因子报告发起回测

| 用户点「用这个因子回测」的位置 | 打开的对话 |
|---|---|
| 对话里的一张因子报告卡片 | 沿用这张卡片所在的对话，并带入所点报告对应的因子 |
| 全局「研究记录」里的因子报告 | 新开一段带来源的独立会话。第三方 Agent 创建的实验、曾在多段对话中出现的实验都适用 |

两种入口都从 Core 读取来源实验，以 `signals.subject` 对应的 `signal_ref` 作为策略输入，预填数据快照 `run.data_ref` 和决策起止日 `run.period.decision_from`、`run.period.decision_to`。用户可以修改这些条件。新策略的 `plan` 给出选股、权重、调仓和成交规则，`run.initial_state` 给出初始账户。点击入口只打开带上下文的对话。用户要求运行且条件齐备时，工作区提交新策略实验，用 `derived_from` 记录来源。

准备上下文时保存所选报告的 `result_ref`。新实验的 `derived_from` 同时记录来源实验和这个报告版本。两个入口共用同一个创建请求编号防重机制。从项目会话中的报告卡片发起时，保留该会话的项目归属。

**验收示例**

在原对话 A 的卡片上点「用这个因子回测」，继续在 A 中交互。随后从研究记录打开同一报告并点同一按钮，应进入新对话 B。两处都预填同一信号、快照和日期。仅打开 B 时，实验数量与打开前相同。在 B 中改日期并要求运行后，Core 新增一次策略实验，原因子报告仍可按原引用读取。

### 重新运行一次研究

研究者说“再跑一次这个策略”时，复用原策略、参数及运行区间，以新的请求键创建一次新实验。默认在受理时选用当前已发布、可用于这次研究的数据快照，把实际选用的版本写入新实验。数据更新或历史数值修订后，新指标可以变化，原报告仍关联原来的实验和数据版本。用户明确指定某个快照时按该选择处理。

例如，原策略在数据版本 V1 上跑完，后续 V2 发布。用户重新运行时得到一个使用 V2 的新实验 ID。同一次 V2 提交丢失响应并重发时，返回该次 V2 收据。已经受理的 V1 任务在节点重启后续算，仍按它受理时的 V1 执行。逐股明细到期后再运行，产生的是这次新实验的明细。从因子进入策略回测时，按来源实验预填，用户可在运行描述中修改快照和日期。

## 三、从讨论到提交实验

“20 日动量有哪些测法？”是在讨论，助手解释可选方案。“沿用刚才的股票池和日期，帮我测五日 Rank IC”是执行请求。只要本条指令、已选研究上下文和既定默认值足以确定方案，助手就直接提交。如果尚有会改变结果的条件且没有可用默认值，助手只追问该条件。

卡片先展示 Core 返回的实验 ID 和已受理状态，再按该 ID 读取实际采用的股票池、日期、快照和所选指标。策略卡片同时展示适用的成交时点。发布后，用户可以从原卡片打开报告。

**验收示例**

先发送上面的讨论问题，研究记录数量应与之前相同。再发送条件齐备的执行请求，一次提交即可取得实验 ID。卡片展示的条件应与 Core 实验详情一致。断线重发同一条消息，回到同一实验。用户明确要求另跑一次时，得到新实验。

### 模型需要用户选择时

沿用 Chat 工具 `ask_user`，也就是产品讨论中的 AskUserQuestion。模型通过它提问，Web 在原对话中显示可回答的问题卡。工具支持自由文本、单选和多选，选择一份来源实验时使用单选。这项能力属于 Chat 交互层，Core 的 18 个研究 MCP 工具单独计数。

例如，用户说“用那个 20 日动量做回测”，已有两次可见实验分别覆盖全年和上半年，当前对话中的信息不足以区分。助手调用 `ask_user`，两个选项显示实验名称和实际日期。工作区为这次提问保存候选与真实 `experiment_id` 的对应关系，用户点选后，Chat 校验回答者和所选项，用 Pi 的持久信号唤醒提出问题的那次工具调用，答案作为该调用的结果写入原对话。Durable Object 重启后仍能在另一台已登录的设备回答，同一答案的重试只返回原回执。Pi 按用户选中的来源继续原请求。若用户从某份报告的卡片发起，来源已经明确，可以直接使用该报告。

验收时，在问题出现后重连，应能再次看到同一个待答问题。选“上半年”后，原请求只恢复一次。重复递交同一答案，应读回已回答状态。依赖这项选择的回测须等答案到达后才能提交。Pi 可通过挂起工具并向其任务投递回答信号来实现这个交互。[Pi 等待用户回答的示例](https://developers.cloudflare.com/changelog/post/2026-11-20-pi-harness-pi-1-6/#wait-for-a-persons-answer)

## 四、关闭网页后的工具调用

研究者在对话中说“先测 20 日动量，如果五日 Rank IC 大于零，就按前十等权、次日开盘成交做回测”。这句话属于 Pi 的对话上下文。Pi 先调用 `run_experiment`，持久受理后展示实验收据并结束本轮。完成通知回到发起对话时，Pi 可用 `read_result` 读取指标，再依据这段对话中最新的用户意图决定是否发出新的 `run_experiment`。每次调用核验该工具所需的权限，具有幂等语义的写入调用各用独立的请求键。最新指令指 Pi 在决定时已经收到的对话输入。普通发送在 Pi 忙碌时排入 Follow-up，待本轮结束处理；完成通知前已进入对话的改口会参与后续决策。会话保存工具调用与收据，研究后端保存正式研究状态。Gateway 把经 AuthKit 核验的登录会话 ID 绑定到发起输入；实验完成输入继承这个 ID。Pi 每次读写研究前向 WorkOS 核对该用户的会话状态和到期时间。另一设备登录不延长原指令的权限。Cookie 和令牌只用于身份协议，不写入对话。

| 场景 | 可观察的行为 |
|---|---|
| 关掉网页，指标为正，原对话仍要求后续回测 | 完成通知能唤起 Pi。Pi 读取报告并提交回测时，研究记录出现一次新实验。如果受理响应丢失，重试同一工具请求返回原收据。 |
| 指标为零或负数，或报告缺少该指标 | Pi 可从报告说明实际值或缺失原因。研究记录的变化取决于实际发生的工具调用。 |
| 用户退出登录，或研究授权发生变更 | 登录会话和 OAuth 委托按各自的生命周期处理。每次读报告或提交新实验时核验当时有效的权限。仅验证尚未到期的 JWT 不能证明委托仍有效。已受理实验继续按其正式状态执行。 |
| 用户在会话中说“后面的回测先别做” | Pi 处理对话中的新输入。用户明确要求取消已经受理的实验或批次时，Pi 分别调用 `cancel_experiment` 或 `cancel_research_batch`，以工具回执确认取消结果。 |

自然语言条件和改口由 Pi 处理，研究后端以工具调用为操作边界。关闭浏览器后的验收使用可控模型分别发出读取、继续提交和取消调用，再核对研究记录。退出由身份会话处理，已受理作业的状态随实际执行或有效的控制调用变化。[WorkOS 登录会话与客户端授权的生命周期](https://workos.com/docs/authkit/mcp#token-and-authorization-lifetimes)

## 实验结束时主动通知 Chat Agent

Chat 发起的研究，完成通知回到通过工具提交该操作的那段对话。研究者可以关闭网页，或在同一对话里先问别的问题。另一段对话引用同一报告时仍由发起对话接收通知。第三方 Agent 独立提交的实验或批次由该调用方查询状态和成果。

| Chat 提交了什么 | 什么时候通知 | Pi 怎样读取成果 |
|---|---|---|
| 一次独立实验 `run_experiment` | 该实验成功、失败或取消进入终态时，投递一个 `experiment.finished` | 按 `experiment_id` 查状态，成功时按 `result_ref` 打开正式报告。 |
| 一个批次 `submit_research_batch` | 全部子实验都进入终态、批次汇总已发布时，投递一个 `batch.finished`。执行期间可查询子项进度。子项各自结束只更新批次进度。 | 按 `batch_id` 读取成功、失败和取消的成员，再按需打开成功成员的报告。 |

1. 工具调用前，用户的 Durable Object 保存研究 `request_id` 对应的对话和原消息。Gateway 从经过认证的 Chat 调用来源确定研究者及通知归属。
2. Gateway 在 D1 的同一事务中登记终态和一个带稳定 `event_id` 的待投递事件。事件标明研究者、原 `request_id`、实验或批次 ID 和状态。发布成功的实验同时登记报告引用，批次按其受理操作维度去重。
3. 投递时按研究者定位其对象，再按原请求找到发起对话。以 `event_id` 作为 Pi 输入的 `requestId`，等 Pi 持久受理再确认投递。空闲对话开始新一轮，忙碌对话排为 Follow-up。重复通知和网络重投只产生一次完成输入。
4. 即使完成通知先于提交回执抵达，工作区也能凭原请求认领通知。若排在前面的无关模型轮失败，已受理的完成输入仍应得到处理或留下可恢复的失败状态。正式报告按读取时的权限打开。[Pi 的幂等提交](https://github.com/earendil-works/pi/blob/main/packages/durable/README.md#persist-and-resume) · [前一轮失败时的 Pi 排队行为](https://developers.cloudflare.com/agents/harnesses/pi/#inputs-queued-behind-a-failed-run)

建议在 D1 提交后立即尝试投递。同一 Gateway Worker 的定时入口补送 D1 中到期且尚未确认的通知，覆盖“刚提交终态、还没发给 Pi 就中断”的情形。这个入口只处理已有事件，策略跟踪继续由用户点击刷新触发。[Cloudflare Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)

**验收示例**

对话 A 提交单次实验后关闭网页，另一位研究者及同一用户的对话 B 均不会收到通知。在 A 已持久受理后切断确认响应，重投仍只有一条完成输入。再通过一个 Batch 提交 12 个因子，其中 10 个成功、2 个失败。前 11 项结束时可以查询进度，原对话还没有整批完成输入。最后一项终结后，离线的 A 收到一条汇总通知，可以查到 10 份正式报告和 2 项失败原因。独立实验和批次按各自的提交操作验收。

## 主对话输入和旁聊

工作区先向 Core 提交实验。Core 持久受理并返回 `experiment_id` 后，Chat 保存收据，将实验卡片写入原对话，Pi 随即结束处理这条输入的 `run`。同一个 `Conversation` 保留历史，可以立即接收下一条消息。研究 Worker 继续计算，后续研究由 Pi 在收到完成通知后按对话上下文调用工具。[Pi 对 conversation、run 和 turn 的定义](https://github.com/earendil-works/pi/blob/main/packages/durable/README.md#concepts)

**验收示例**

让已受理的实验停留在 `running`，用户看见收据后，在同一对话发“Rank IC 是什么？”。用户应在实验完成前收到解释，两条消息属于同一个对话，Core 只有一个实验。随后允许实验完成，原对话应收到完成通知，原卡片应能打开该实验发布的报告。

| 交互 | 对用户的含义 | 研究场景 |
|---|---|---|
| Steer，调整本轮 | Pi 在当前工具轮结束后接收补充指令，用它继续手上的工作 | 方案还在编写时说“改成前五只”。若 Core 已受理原实验，改参数重跑会产生一次新实验 |
| Follow-up，排在本轮之后 | 消息留在主对话，等当前 Pi 运行答完后接着处理 | Agent 正在解释一个报告，用户补一句“讲完再解释回撤”。若要求等实验发布后再解读，Pi 收到原实验的完成通知后可读取报告 |
| Side chat，独立旁聊 | 从所选位置带入主对话当时的上下文，在独立对话中立即问答。主任务照常进行，旁聊内容只有用户主动带回时才进入主对话 | Agent 仍在工作，用户想临时问“Rank IC 是什么？”，同时希望原研究按原指令继续 |

主对话空闲时，普通发送直接开启下一轮。对于 Pi 正在处理输入的时段，当前建议是普通发送排为 Follow-up，纠偏和旁聊由用户显式选择。忙碌时的默认发送方式和首版旁聊入口尚待确认。Steer 和 Follow-up 使用 Pi 的输入机制，旁聊若采用，可在同一个用户工作区中通过对话分支承载。[Pi 忙碌对话](https://github.com/earendil-works/pi/blob/main/packages/durable/README.md#busy-conversations) · [Pi 对话分支](https://github.com/earendil-works/pi/blob/main/packages/durable/README.md#more-conversations-and-forks) · [T3 Code 旁聊](https://github.com/pingdotgg/t3code/blob/main/docs/user/thread-sidebar.md#side-chats)

## 开发期切换与部署验收

产品处于开发期，按确认的六组件方案一次切换。以下均为目标系统的验收场景。真实 Contabo 节点的网络条件、云端授权及故障恢复需要在隔离环境验证。

| 场景 | 验收结果 |
|---|---|
| 因子评估 | 20 日动量选择五日 Rank IC。REST 与 MCP 对同一请求返回同一实验收据。预检、受理与执行采用相同的表达式语义、字段目录和可见日期。D1 排名摘要与该版报告一致。 |
| 直接策略回测并翻页 | 从现金账户直接提交策略。发布后让 Contabo 离线，网页和 MCP 仍能按权限、日期、证券及固定版本游标读报告。发布时生成足以定位目标数据的分片索引，Gateway 有界读取 R2。 |
| 从因子进入回测 | 两端均复用选定的信号定义。改日期或快照后，Contabo 按新条件计算分数。原报告和指标保持原值，新实验记录自己的实际输入。 |
| 跟踪途中的节点故障 | 周二成交后丢失本机缓存。重试从 R2 的已发布检查点恢复现金、持仓、可卖数量、待执行目标及策略状态，沿用已受理的周二推进目标。新报告、检查点和推进日期共同生效，成交只体现在正式账户一次。周三的新数据由下一次手动刷新处理。 |
| 租约到期、旧节点迟报、新节点重报 | 每个尝试写独立的不可覆盖对象。Gateway 在文件清单完整、当前执行权有效时才发布。实验终态、报告索引、完成通知均以同一次有效变更为条件。D1 条件更新命中零行时不得插入索引或通知。最终只有有效尝试的一份正式报告和一个完成事件。 |
| 逐股评分文件先于实验完成上传 | 从实验完成起保留七天。截止前能读取，截止后原链接和下一页均返回已过期。Gateway 按实验的截止时间判断，物理回收按同一截止时间安排，清理延迟期间对象保持私有。正式报告和摘要按研究记录保留。 |
| 分别恢复 D1 或用户的 Durable Object | 开放读取或重投前，用已发布的 R2 清单、工具收据和事件编号对账，从本次回滚之外核对后续发生的删除和当前授权。无法确认写入收据时保留待核对状态。先删除报告并撤权、再将 D1 或某用户对象恢复到更早时间，旧链接仍不可读，旧通知重放也不会新建实验。 |
| 多节点同领与跨云访问 | 从实际 Contabo 机房让两个执行器同时领取同一任务，检查只有一份有效执行权。分别记录领任务、发布结果、本地输入首次及重复读取、R2 报告读回的耗时，以及并发回测时网页提交和读报告的 P95。 |

D1 批处理会在 SQL 报错时整体回滚，条件更新命中零行本身是一次成功的 SQL 执行。R2 对已完成写入提供强一致性，Gateway 根据 D1 中已提交的版本引用提供报告。R2 生命周期清理可能晚于截止时间。启用 D1 读副本时，已删除、已到期或已撤权的资源在任何入口均需依据最新有效状态作出访问决定。[D1 事务](https://developers.cloudflare.com/d1/worker-api/d1-database/#batch) · [R2 一致性](https://developers.cloudflare.com/r2/reference/consistency/) · [R2 生命周期](https://developers.cloudflare.com/r2/buckets/object-lifecycles/#behavior) · [D1 读副本](https://developers.cloudflare.com/d1/best-practices/read-replication/) · [D1 恢复](https://developers.cloudflare.com/d1/reference/time-travel/) · [用户对象恢复](https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/#pitr-point-in-time-recovery-api)

## 待工作区交互设计决定

- 从全局入口打开新对话且未选项目时的归属。
- 新对话仅给出简称时，查找候选实验的默认范围。有歧义时通过 `ask_user` 选择。
- 主对话忙碌时普通发送的默认方式，以及首版是否提供独立的 Side chat 入口。

### 历史部署的清单迁移 0006 → 0007

本节及下文 0009 → 0010、0010 → 0011 记录历史 R2 数据源环境的升级过程。当前部署直接从 Contabo 本地行情代发布。

升级前用 Wrangler 导出 D1，保留 R2 原始对象和原行情代的挂载备份。应用 0007 时，数据库从已成功发布的更新回执建立快照与文件清单的对应关系。对于 0006 以前已经登记、尚无清单回执的版本，用下列查询找出原引用和原清单路径。

```sql
SELECT v.data_ref, v.manifest_key FROM data_versions v
LEFT JOIN dataset_inventories i USING (data_ref)
LEFT JOIN dataset_search_bounds b USING (data_ref)
WHERE i.data_ref IS NULL OR b.data_ref IS NULL;
```

在带有原行情代备份的计算节点上执行 `python -m thesistrace.migrations.cloud_dataset_inventory --data-ref <原引用> --manifest-key <原清单路径> --output-sql <登记文件>`。工具读取指定版本，核对旧对象的原始字节，为缺少元数据的同一对象补记校验值，并在空目录从 R2 恢复整个数据代。它保留原文件，为同一数据引用创建当前目录和可用区间清单，核验成功后才生成 SQL。用 Wrangler 对已备份的同一 D1 执行该文件。登记语句核对原引用、目录和清单路径，可重复执行。遇到文件哈希错误或坐标冲突时，修复备份后重试。重新查询确认待登记列表为空，再开放运营更新。

### D1 0008 升级到 0009 的报告保留

在切换窗口停止写入，使用 Wrangler 导出 D1，保留原 R2 文件的备份。新环境直接应用迁移。已有环境按 `SELECT result_ref, owner_kind, owner_id, manifest_key, published_at FROM published_results` 枚举**每一个报告版本**，将每行保存为 JSON。在具有原 R2 桶访问权的计算节点运行以下命令。

```sh
python -m thesistrace.migrations.cloud_report_evidence --record <一行报告记录.json> --completed-at <成功发布的时间> --output-sql <该版本的登记文件.sql>
```

原来收集过逐股评分的版本，需要从成功发布记录核实 `--completed-at`。旧计算节点在上传前写入的时间不能证明实验何时成功。没有逐股评分的版本可省略此参数。工具验证原报告和各表的身份、文件回执及完整性，保留已有行的顺序和文件字节，为大表添加范围索引。登记文件指向新的清单，原清单仍可用于恢复。已有报告保留原发布时间和列表顺序。经核实的完成时间专用于确定评分到期日，切换前取得的列表游标可继续使用。

依次用 Wrangler 在同一份已备份 D1 执行各版本的登记文件，再应用 0009。任一原始清单没有完成登记时，迁移整体回滚。成功后检查 `d1_migrations` 的版本记录，从旧报告链接翻页，并核对 `report_evidence.expires_at` 与原实验成功时间相隔七天。再次应用相同版本不会延长保留期。遇到缺少原始文件或成功时间的记录时先核实该版本，再切换流量。

### 0009 升级到 0010 的账户接手预检

升级前导出完整 D1，保留私有 R2 行情对象。在 0009 暂停数据发布，用 Wrangler 的 `--json` 导出 `SELECT data_ref,manifest_key FROM data_versions ORDER BY data_ref` 到 `versions.json`。这条查询包含已经完成清单认证的历史快照。在能读取私有 R2 的计算节点运行：

```sh
python -m thesistrace.migrations.cloud_settlement_0010 --versions versions.json --output-sql settlement-0009.sql
```

工具从原始行情生成持仓收盘价、复权基准及首笔成交时间的可用性索引，逐个回读 R2 校验摘要，全部成功后输出收据 SQL。将收据 SQL 应用到备份对应的 D1，再通过 Wrangler 执行 0010 迁移。迁移会逐条核对快照和原清单路径，缺少收据则事务回滚。修复缺失的原始对象后可以重复认证及升级。原始行情与已发布报告继续使用原引用。

### 0010 升级到 0011 的批次与成员预检

升级前备份 D1，并导出该备份对应的全部 `data_ref,manifest_key`。在有私有 R2 读写权限的计算节点运行 `python -m thesistrace.migrations.cloud_membership_0011 --versions versions.json --output-sql membership-0010.sql`。该命令从每份原有快照的股票池数据生成按证券分片的入池区间，回读并核实每个对象后输出收据。把收据应用到对应 D1 后运行 Wrangler 的 0011 迁移。Wrangler 在同一事务中核对所有快照、增加批次存储并迁移原有完成事件，保留已确认、待投递及投递中的状态。

通过 Chat 提交的批次在原对话给出一个批次编号。成员实验沿用单实验的计算和发布流程，成员报告一经发布就能读取。全部成员终结时，D1 在最后一次有效状态变更中登记唯一的 `batch.finished`。Pi 从原对话调用 `get_research_batch` 查看各项，批次卡从同一个业务入口读取进度、成员失败原因与各自的报告链接。

### 工作区存储恢复

Gateway 单独绑定私有 R2 桶 `RECOVERY`。为恢复操作员配置有该桶权限的 S3 profile，研究执行器的 R2 凭据只授权报告桶。每次成功删除、Chat 写工具的原意图与回执、已接纳的完成事件在恢复桶留有独立记录。D1 和报告桶依然是日常研究的读写入口。

在目标环境运行 `uv run --project apps/core python -m thesistrace.migrations.workspace_restore begin --profile <维护配置> --bucket <恢复桶>`。记下返回的 ID。后续命令沿用同一模块、profile 和桶。先用 `status` 核对处于 `draining`，确认业务入口返回 503，等待在途 Gateway 请求结束。运行 `capture --id <ID>`，Gateway 定时任务分批保存所有者、请求指纹及原收据、报告清单摘要、证据期限、执行状态和完成事件。只有看到 `paused` 才对选定的 D1、用户 Durable Object 或报告 R2 数据执行原生备份和还原。恢复桶在这次还原范围之外。

在同一 ID 上执行 `verify --id <ID>`。Gateway 核对主库、私有文件、删除事实和工具收据，保存 `cycles/<ID>/verified.json`。`status` 返回受隔离报告数和待核对调用数。缺少文件的报告继续返回 503。研究者可用发送消息时的原键访问 `GET /api/workspace/recovery/inputs/{input_id}`，查看该消息产生的每次工具调用、请求键和核对状态。已知工具请求键时也可访问 `GET /api/workspace/recovery/requests/{request_id}`。恢复任务通过私有维护对象串行执行，每步使用同一份独立控制记录。原对话已有的完成输入只恢复一次，不重复触发已经处理过的模型轮次。无法证实的旧调用保持 `awaiting_reconciliation`。维修人员核对结果后执行 `open --id <ID>`。读取旧链接与续页时仍检查当前登录或委托授权。恢复演练使用隔离环境。
