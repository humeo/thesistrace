# 在 Cloudflare 受理研究，在 Contabo 执行计算

研究者通过浏览器或 Agent 提交研究，两种协议的权限、受理和报告读取规则需要一致。目标部署将静态工作区、REST/MCP 适配器和共用研究模块发布在一个 Cloudflare Gateway Worker 项目中。WorkOS AuthKit 与 Connect 承担登录和 OAuth，Pi 在每位研究者的 Durable Object 中管理项目、对话和工具收据。[个人工作区决策](0263-scope-chat-workspace-durable-objects-to-researchers.md)

D1 保存研究记录、任务、摘要及每次执行实际使用的数据引用。Contabo 只保留一份已发布行情，含完整覆盖期的行情、财务、行业和指数。一次更新校验齐全、正在读取旧行情的计算结束后，替换当前发布记录并回收旧版独有的文件。历史实验默认在执行器领取任务时读取当前行情，重试可以使用新输入。Gateway 通过私有只读入口核对覆盖范围，并将版本与本次租约一起登记。执行器按该版本读取本地数据。重新领取同一实验时从头计算，显式指定已被替换的快照时返回 DATA_REF_UNAVAILABLE。账户结算时保存持仓的复权依据，后续可以直接在当前行情上接续。私有 R2 保存研究报告、逐股明细和跟踪检查点，Gateway 在结果发布后可以直接从 R2 提供报告。[D1 容量与执行限制](https://developers.cloudflare.com/d1/platform/limits/) · [R2 接口](https://developers.cloudflare.com/r2/api/s3/api/)

自然语言意图由 Pi 通过工具落实，业务系统以实际受理的实验和批次为准。独立实验进入终态时通知发起对话，批次等所有成员终结后发送一条汇总通知。通知可能重投，原对话按事件身份接纳一次。开发期按此方案一次切换。跨云发布、恢复和权限的验收场景见[个人研究工作区设计](../design/personal-research-workspace.md#开发期切换与部署验收)。
