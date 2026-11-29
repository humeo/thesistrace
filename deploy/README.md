# ThesisTrace 开发期部署

`https://qagentis.com` 是网页、Chat、本人 REST 与第三方 MCP 的共同入口。Cloudflare Worker 提供网关和网页，每位研究者的 Durable Object 保存对话。D1 保存研究记录、任务及其执行使用的数据版本。Contabo 的本地卷保存当前发布的行情、财务、行业、指数及其索引。私有 R2 保存研究报告、证据和跟踪检查点。[部署决策](../docs/adr/0264-run-research-apis-on-cloudflare-and-compute-on-contabo.md)

## Cloudflare 和 WorkOS

个人开发在[本机](../README.md#local-development)运行。自用阶段只运行正式环境，在 `main` 验证并提交后，从部署分支直发 `qagentis.com`。首次部署按[部署验收](#部署验收)接入保留行情、登录并跑通一条回测，后续按[日常更新步骤](#更新已有环境)验证受影响的功能。需要独立云端演练时可使用资格环境。各类改动的测试选择见 [AGENTS.md](../AGENTS.md#testing)。

部署配置为 [apps/web/wrangler.jsonc](../apps/web/wrangler.jsonc)。D1 绑定为 `DB`，研究桶和独立恢复桶分别绑定为 `REPORTS`、`RECOVERY`。生产部署以 `main` 已验收版本为基准，再从 `main` 合并到 `codex/contabo-deployment`，推送该分支并从该提交发布。资格环境使用自己的域名、D1、两个私有桶和 Durable Object 命名空间；记录实际绑定和版本。

| 位置 | 配置 |
|---|---|
| WorkOS Staging AuthKit | 自用阶段沿用 Staging 账号。网页回调为 `https://qagentis.com/auth/callback`，退出返回 `https://qagentis.com`。启用资格环境时单独登记其回调和返回地址。 |
| WorkOS Connect | 手动注册两个公共 PKCE 客户端，分别授予 `research:read` 和 `research:read research:execute`。回调地址按客户端登记。Gateway 使用另一个机密客户端实时内省令牌。 |
| Worker 变量 | 核对 `WORKOS_CLIENT_ID`、`WORKOS_SESSION_ISSUER`、`WORKOS_CONNECT_ISSUER`、`WORKOS_CONNECT_CLIENT_ID`、`THESISTRACE_PUBLIC_ORIGIN` 和 `THESISTRACE_CHAT_MODEL`。 |
| Worker secrets | 在选定环境写入 `WORKOS_API_KEY`、`WORKOS_CONNECT_CLIENT_SECRET`、`WORKOS_COOKIE_PASSWORD`、`THESISTRACE_AGENT_OPENAI_API_KEY`、`RESEND_API_KEY` 和已验证的发件地址 `RESEND_FROM_EMAIL`。发布时从当前环境的私有 JSON 文件一并提供这些值。其中 cookie 密钥也用于签署列表游标，发布新版本时沿用。 |
| Contabo | 研究节点使用仅限研究桶的 R2 Object Read & Write 凭据，R2 endpoint 取自建桶账号。TuShare 密钥只注入一次性行情更新命令。[R2 凭据](https://developers.cloudflare.com/r2/api/tokens/) |

资格环境使用 `qualification.thesistrace.com`、名为 `thesistrace-qualification` 的独立 Worker 和 D1，以及私有桶 `thesistrace-qualification-research`、`thesistrace-qualification-recovery`。在 WorkOS 添加该域名的回调和退出地址。从已核对的内测 D1 UUID 生成专用配置。新环境以空工作区启动，账号首次登录时创建。已有的行情卷按下文接入。

```sh
pnpm --dir apps/web build
node apps/web/scripts/cloud-release.mjs qualification-config "$QUALIFICATION_D1_UUID"
```

将资格环境已确认的数据读取服务以 `DATASETS` 绑定添加到生成的资格配置，然后运行预演和部署。发布命令要求每个环境恰好配置一个支持 HTTP `fetch` 的 `DATASETS` 服务，资格配置不得复用正式环境的数据服务。网关通过该绑定读取 Contabo 的数据目录和索引。[Cloudflare 服务绑定](https://developers.cloudflare.com/workers/runtime-apis/bindings/service-bindings/http/) · [Cloudflare VPC Service](https://developers.cloudflare.com/workers-vpc/configuration/vpc-services/)

```sh
QA_CONFIG=$(node apps/web/scripts/cloud-release.mjs check qualification) &&
pnpm --dir apps/web exec wrangler deploy --dry-run --env="" --config "$QA_CONFIG" &&
pnpm --dir apps/web exec wrangler d1 migrations apply thesistrace-qualification --remote --env="" --config "$QA_CONFIG" &&
node apps/web/scripts/cloud-release.mjs deploy qualification /etc/thesistrace/qualification-worker.json
```

## Contabo 计算节点

从同一发布提交构建镜像，使用 Git 提交标签或镜像摘要。资格环境的 Compose 项目名为 `thesistrace-qualification-compute`，正式项目为 `thesistrace-compute`，两者各自使用独立的数据卷。两套环境分别将 `THESISTRACE_DATA_VOLUME` 指定为各自已有的 Docker 卷名。两个研究节点和 `dataset-documents` 只读挂载该卷。研究节点使用各自的身份主动连接网关和研究桶。一次性行情命令独占卷的写入权。

`dataset-documents` 仅供 Gateway 的 `DATASETS` 私有网络绑定读取发布清单、目录、准入和覆盖索引。它在 Compose 内部监听，无公开端口映射。配置各环境的已确认私有连接后，再验证绑定身份和目标服务。

```sh
docker build --file apps/core/Dockerfile --tag "thesistrace-compute:$(git rev-parse HEAD)" .
install -d -m 700 /etc/thesistrace
export THESISTRACE_ENV_FILE=/etc/thesistrace/qualification-compute.env
pnpm config:init --qualification
```

由 root 在此文件填写镜像及实际数据卷名。在服务器上使用 `docker volume ls` 和 `docker volume inspect <卷名>` 核对保留卷。发行配置使用外部卷，找不到所选卷时命令会失败。启动研究节点还需填写网关地址、R2 endpoint、桶和凭据。采集行情需填写 TuShare token。验收时填写资格网关、资格桶和该桶的凭据，文件单独保存为 `/etc/thesistrace/qualification-compute.env`。初始化命令生成两个研究节点令牌。文件位于代码目录外，所有者为 root、权限为 0600。确认网关配置和节点指向同一环境后，在 Contabo 生成注册 SQL；该文件只含节点 ID 和 SHA-256 指纹。

```sh
pnpm qualification validate
node tooling/dev/runtime.mjs qualification node-identities > /etc/thesistrace/qualification-identities.sql
```

将指纹文件交给运行 Wrangler 的发布机，再向目标数据库登记。相同指纹可重复登记；同名节点的指纹改变时整条登记失败。研究节点领取研究与跟踪任务。随后在 Contabo 启动并检查节点；容器健康状态取决于最近一次获网关确认的领取或续租。

```sh
QA_CONFIG=$(node apps/web/scripts/cloud-release.mjs check qualification) &&
pnpm --dir apps/web exec wrangler d1 execute thesistrace-qualification --env="" --config "$QA_CONFIG" --remote --file /path/to/qualification-identities.sql
```

需要接入保留数据时，先执行[首次接入保留的回测输入](#首次接入保留的回测输入)。

```sh
pnpm qualification up
pnpm qualification status
```

## 发布与切换

### 更新已有环境

1. 在 `main` 验证这次改动并提交。正式发布时从 `main` 合并到 `codex/contabo-deployment`，推送部署分支，在发布机检出该提交。
2. 更新网页或 Gateway 时，先运行 `pnpm --dir apps/web build`。按[资格环境命令](#cloudflare-和-workos)或[正式环境命令](#部署验收)选择目标，通过 `cloud-release.mjs check` 核对绑定，用 `cloud-release.mjs deploy` 发布。已有域名、节点身份和存储桶都可复用。
3. 有新的 D1 迁移时，先备份并验证回滚，再按该迁移要求的顺序升级。计算代码或镜像依赖有变化时，从同一提交构建镜像，在 Contabo 更新对应环境的 `THESISTRACE_COMPUTE_IMAGE`，执行 `pnpm qualification up` 或 `pnpm prod up`。
4. 用该域名的账号打开本次改动的功能。如果改到了研究链路，提交一项小实验，等它完成，再从工作区读回该实验的报告。记录 Git 提交、实际部署的 Worker 版本和计算镜像，方便定位问题和回退。

### 首次接入保留的回测输入

本次切换使用按当前仓库初始化的空 D1。若目标 D1 曾经应用旧行情表结构，即使表内记录已经清空，也要为新 Gateway 绑定按当前结构初始化的数据库。原结构中的外键会拒绝只发布在 Contabo 的新版本引用。当前行情及其所需原件保存在原有 Docker 卷上。

切换前停止上一版本的常驻数据节点。记录持有研究历史的环境原先已发布的快照引用。在对应环境的私有配置文件设置 `THESISTRACE_DATA_VOLUME`，核对挂载卷上该版本的清单和基准文件。旧配置移除 `THESISTRACE_DATA_NODE_TOKEN`，Worker 的 secrets 文件移除仅供旧数据管理入口使用的组织凭据。研究节点和网关继续使用原有身份。

在 Contabo 选择正式环境文件，将已有发布版本接入本地目录。资格环境使用自己的配置文件，并把环境参数换成 `qualification`。

```sh
export THESISTRACE_ENV_FILE=/etc/thesistrace/compute.env
node tooling/dev/runtime.mjs production adopt-data "$PUBLISHED_DATA_REF"
```

本次已核对的资格卷为 `thesistrace-qualification-compute_dataset-cache`，保留版本为 `data_8cd3cfa13a8a122b0a3dd4c706f473b7dd0e171d52d04bb11d599d3206ad60b5`，覆盖到 2026-11-05。该卷的接入命令如下。

```sh
export THESISTRACE_ENV_FILE=/etc/thesistrace/qualification-compute.env
node tooling/dev/runtime.mjs qualification adopt-data data_8cd3cfa13a8a122b0a3dd4c706f473b7dd0e171d52d04bb11d599d3206ad60b5
```

接入成功后，用同一提交的镜像启动私有行情读取服务及研究节点，再发布使用该服务的 Gateway。登录后访问 `/api/data`，确认返回的 `data_ref` 与接入命令的输出一致。

该命令运行镜像内的 `thesistrace-market adopt --data-ref REF`，从原卷校验并登记已发布版本。失败时核对卷名、版本引用和原始文件后重试。明确要从零采集时，显式创建独立的空卷并将其名称写入当前环境的配置文件。

切换到支持并行读取新旧行情的代码时，先让旧研究节点已领取的任务结束，或停止旧节点、让租约到期后由新节点接手。私有行情读取服务、研究节点和 Gateway 使用同一提交后，即可在有回测运行时更新行情。

### 在 Contabo 更新行情

正式环境默认读取 `/etc/thesistrace/compute.env`，资格环境默认读取 `/etc/thesistrace/qualification-compute.env`。`THESISTRACE_ENV_FILE` 可指定其他私有配置。在服务器仓库目录执行一次，日期按上海市场日历计算。

```sh
node tooling/dev/runtime.mjs production update-data 2026-11-20
```

资格环境把配置文件换成 `/etc/thesistrace/qualification-compute.env`，执行 `node tooling/dev/runtime.mjs qualification update-data 2026-11-20`。命令直接运行指定镜像内的 `thesistrace-market update --through YYYY-MM-DD`，通过 TuShare 采集和校验，按卷串行写入。服务器使用 Node 和 Docker Compose 执行此命令，读取指定镜像、已有卷及 TuShare token。研究节点和网关停止时也可以运行，干净检出无需安装前端依赖。

行情、财务、行业和指数全部通过校验后，命令原子替换卷上的 `market-catalog.json`，并立即在标准错误输出 `event=published`。页面此时即可读到新版本及其覆盖范围。新领取的回测和策略跟踪使用新版，已经开跑的任务继续读取原版 Parquet，按各自领取的版本提交报告。

若仍有进程使用旧版，命令输出 `event=waiting_for_readers`。最后一个旧版读者退出后，命令删除旧清单及新版用不到的文件。两版共用的分区继续保留，已发布的报告可按原编号读取。清理期间，新任务可以执行，同时发起的下一条更新命令会等候。

成功退出时，标准输出给出 `outcome`、`data_ref` 和 `published_through`。内容有变化返回 `published`，相同则返回 `no_change`。采集或校验失败返回退出码 2，原发布继续可用。切换已经可见但持久化确认或后续清理出错时返回退出码 3，并输出该版本和 `cleanup=pending`。重新执行同一命令会核对当前版本并完成清理。

从 D1 0016 升级到 0017 时，暂停提交历史研究任务，等候已受理任务结束，再备份数据库。迁移把历史回测执行事件的截止时间校准为发布后 7 天。存在排队、执行或取消中的历史任务时，迁移会失败并回滚。切换同一版本的网关和研究节点后再恢复提交。

### 部署验收

自用首次发布后，在 `qagentis.com` 登录，核对行情版本和交易截止日，提交一条小回测并从工作区读回报告。记录实际的 Git 提交、Worker 版本和计算镜像。对外开放前补验真实授权、双节点争领和接手、跨云耗时、通知及恢复。[工作区验收](../docs/design/personal-research-workspace.md#开发期切换与部署验收)

在 Contabo 为正式环境选择 `/etc/thesistrace/compute.env` 并执行 `pnpm config:init --production`，填写正式网关及存储凭据。用 `node tooling/dev/runtime.mjs production node-identities` 生成正式节点指纹。进入切换窗口后从通过验收的部署分支执行下列命令。需要接入保留数据时，先用 `node tooling/dev/runtime.mjs production adopt-data` 完成[首次接入保留的回测输入](#首次接入保留的回测输入)，再用 `pnpm prod validate` 和 `pnpm prod up` 启动正式计算节点。

正式 Worker 的 `DATASETS` 绑定指向私有服务 `qagentis-production-datasets`。发布前核对该隧道已连接正式计算网络中的 `dataset-documents:8080`。配置检查通过后执行 D1 初始化或本次升级所需的迁移，以及节点登记。

```sh
node apps/web/scripts/cloud-release.mjs check product &&
pnpm --dir apps/web exec wrangler d1 migrations apply thesistrace-workspace --env="" --config wrangler.jsonc --remote &&
pnpm --dir apps/web exec wrangler d1 execute thesistrace-workspace --env="" --config wrangler.jsonc --remote --file /path/to/product-identities.sql &&
node apps/web/scripts/cloud-release.mjs deploy product /etc/thesistrace/product-worker.json
```

在 Cloudflare 核对该域名原有重定向及 DNS 记录，在切换窗口解除冲突。浏览器重新登录，检查四个入口，用 Chat 提交并收到原对话通知，再用同一报告引用经 REST 与授权 MCP 读取。记录 Worker 部署版本、计算镜像、行情版本及实际回跳域名。[Worker 自定义域名](https://developers.cloudflare.com/workers/configuration/routing/custom-domains/)
