# 在 Cloudflare 受理研究，在 Contabo 执行计算

研究者通过浏览器或 Agent 提交研究，两种协议的权限、受理和报告读取规则需要一致。目标部署将静态工作区、REST/MCP 适配器和共用研究模块发布在一个 Cloudflare Gateway Worker 项目中。WorkOS AuthKit 与 Connect 承担登录和 OAuth，Pi 在每位研究者的 Durable Object 中管理项目、对话和工具收据。[个人工作区决策](0263-scope-chat-workspace-durable-objects-to-researchers.md)

D1 保存记录、任务、摘要和已发布版本的索引。R2 保存共享的版本化行情、报告文件和跟踪检查点。Contabo 通过经认证的内部接口领取任务、回报状态，直接从私有 R2 读写文件并用本地 SSD 缓存。选择 D1 使轻量业务查询和工具受理可以随网关交付，代价是需要控制单库容量与串行查询耗时。大规模时序数据和计算留在文件与计算节点，节点可以独立增减。[D1 容量与执行限制](https://developers.cloudflare.com/d1/platform/limits/) · [R2 接口](https://developers.cloudflare.com/r2/api/s3/api/)

自然语言意图由 Pi 通过工具落实，业务系统以实际受理的实验和批次为准。独立实验进入终态时通知发起对话，批次等所有成员终结后发送一条汇总通知。通知可能重投，原对话按事件身份接纳一次。开发期按此方案一次切换。跨云发布、恢复和权限的验收场景见[个人研究工作区设计](../design/personal-research-workspace.md#开发期切换与部署验收)。
