# ThesisTrace 开发期部署

`https://thesistrace.com` 是网页、Chat、本人 REST 与第三方 MCP 的共同入口。Cloudflare Worker 提供网关和网页，每位研究者的 Durable Object 保存对话。D1 保存业务记录、任务、租约和已发布的数据版本引用。行情、财务、行业、指数和数据索引留在 Contabo。私有 R2 保存研究报告、证据和跟踪检查点。[部署决策](../docs/adr/0264-run-research-apis-on-cloudflare-and-compute-on-contabo.md)

## Cloudflare 和 WorkOS

个人开发在[本机](../README.md#local-development)运行。需要测试真实登录、私有行情读取或云端计算时，把这次改动发布到内测域名，按[日常更新步骤](#更新已有环境)验证受影响的功能。决定对外开放时，再配置正式域名和计算节点，并执行[首次上线验收](#部署验收)。各类改动的测试选择见 [AGENTS.md](../AGENTS.md#testing)。

部署配置为 [apps/web/wrangler.jsonc](../apps/web/wrangler.jsonc)。D1 绑定为 `DB`，研究桶和独立恢复桶分别绑定为 `REPORTS`、`RECOVERY`。生产部署以 `main` 已验收版本为基准，再从 `main` 合并到 `codex/contabo-deployment`，推送该分支并从该提交发布。资格环境使用自己的域名、D1、两个私有桶和 Durable Object 命名空间；记录实际绑定和版本。

| 位置 | 配置 |
|---|---|
| WorkOS Staging AuthKit | 网页回调为 `https://thesistrace.com/auth/callback`，退出返回 `https://thesistrace.com`。资格环境单独登记自己的回调和返回地址。 |
| WorkOS Connect | 手动注册两个公共 PKCE 客户端，分别授予 `research:read` 和 `research:read research:execute`。回调地址按客户端登记。Gateway 使用另一个机密客户端实时内省令牌。 |
| Worker 变量 | 核对 `WORKOS_CLIENT_ID`、`WORKOS_SESSION_ISSUER`、`WORKOS_CONNECT_ISSUER`、`WORKOS_CONNECT_CLIENT_ID`、`THESISTRACE_PUBLIC_ORIGIN` 和 `THESISTRACE_CHAT_MODEL`。在选定的 WorkOS 数据运营组织授予运营人员 `data:manage`。 |
| Worker secrets | 在选定环境写入 `WORKOS_API_KEY`、`WORKOS_CONNECT_CLIENT_SECRET`、`WORKOS_COOKIE_PASSWORD`、`THESISTRACE_AGENT_OPENAI_API_KEY` 、`WORKOS_OPERATOR_ORGANIZATION_ID`、`RESEND_API_KEY` 和已验证的发件地址 `RESEND_FROM_EMAIL`。发布时从当前环境的私有 JSON 文件一并提供这些值，保留组织绑定。其中 cookie 密钥也用于签署列表游标，发布新版本时沿用。 |
| Contabo | 使用仅限研究桶的 R2 Object Read & Write 凭据，R2 endpoint 取自建桶账号。TuShare 密钥只注入数据执行器。[R2 凭据](https://developers.cloudflare.com/r2/api/tokens/) |

资格环境使用 `qualification.thesistrace.com`、名为 `thesistrace-qualification` 的独立 Worker 和 D1，以及私有桶 `thesistrace-qualification-research`、`thesistrace-qualification-recovery`。在 WorkOS 添加该域名的回调和退出地址。从已核对的内测 D1 UUID 生成专用配置。新环境以空工作区启动，账号首次登录时创建。已有的行情卷及其 D1 版本索引可以原地使用。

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

从同一发布提交构建镜像，使用 Git 提交标签或镜像摘要。资格环境的 Compose 项目名为 `thesistrace-qualification-compute`，正式项目为 `thesistrace-compute`，两者各自使用独立的数据卷。每个项目由数据节点读写该卷，两个研究节点及 `dataset-documents` 只读挂载。计算节点使用各自的身份主动连接网关。只有研究节点需要读写报告桶。

`dataset-documents` 仅供 Gateway 的 `DATASETS` 私有网络绑定读取发布清单、目录、准入和覆盖索引。它在 Compose 内部监听，无公开端口映射。配置各环境的已确认私有连接后，再验证绑定身份和目标服务。

```sh
docker build --file apps/core/Dockerfile --tag "thesistrace-compute:$(git rev-parse HEAD)" .
install -d -m 700 /etc/thesistrace
export THESISTRACE_ENV_FILE=/etc/thesistrace/qualification-compute.env
pnpm config:init --qualification
```

由 root 在此文件填写镜像、网关地址、R2 endpoint、桶和凭据以及 TuShare token。验收时填写资格网关、资格桶和该桶的凭据，文件单独保存为 `/etc/thesistrace/qualification-compute.env`。初始化命令生成三个独立节点令牌。文件位于代码目录外，所有者为 root、权限为 0600。确认网关配置和节点指向同一环境后，在 Contabo 生成注册 SQL；该文件只含节点 ID 和 SHA-256 指纹。

```sh
pnpm qualification validate
node tooling/dev/runtime.mjs qualification node-identities > /etc/thesistrace/qualification-identities.sql
```

将指纹文件交给运行 Wrangler 的发布机，再向目标数据库登记。相同指纹可重复登记；同名节点的指纹改变时整条登记失败。旧指纹在分配角色后重新启用。研究节点只领取研究与跟踪任务，数据节点只领取数据更新。随后在 Contabo 启动并检查节点；容器健康状态取决于最近一次获网关确认的领取或续租。

```sh
QA_CONFIG=$(node apps/web/scripts/cloud-release.mjs check qualification) &&
pnpm --dir apps/web exec wrangler d1 execute thesistrace-qualification --env="" --config "$QA_CONFIG" --remote --file /path/to/qualification-identities.sql
```

需要接入保留数据时，先执行[首次接入保留的回测输入](#首次接入保留的回测输入)。资格数据执行器此时应处于停止状态。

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

可用 Contabo 上已冻结的挂载数据生成新环境的首个数据版本。先核对选定数据卷原 Head 的数据代摘要、所绑定的指数快照摘要，以及匹配已发布行业表的原件摘要。启动同一项目的 `dataset-documents` 并确认 Gateway 能通过私有连接调用它。通过数据运营入口提交对应收盘日的数据任务，记下请求键。在启动常驻数据执行器之前，从同一发布镜像运行一次导入。将旧指数快照文件只读挂载到导入容器。

```sh
pnpm qualification run --volume "$RETAINED_BENCHMARK_FILE:/retained-index.json:ro" dataset \
  python -m thesistrace.migrations.retained_dataset \
  --request-key "$DATA_REQUEST_KEY" \
  --generation-sha256 "$RETAINED_GENERATION_SHA256" \
  --industry-source-sha256 "$RETAINED_INDUSTRY_SHA256" \
  --benchmark-sha256 "$RETAINED_BENCHMARK_SHA256" \
  --benchmark-file /retained-index.json
```

导入只领取指定任务，且要求目标尚无数据版本。它复核交易日、现金回测所用数据家族及指数快照来源。数据节点在原地写完版本和索引后提交发布回执，网关从私有服务读取版本元数据、核对租约并原子登记数据版本。旧指数快照中的开盘值按原样保留，缺失的收盘值保持为空。失败时用运营入口检查任务状态并按失败原因修复，再使用新的重试请求键。成功后核对数据版本、截止日和新进程对同一只读数据卷的访问，然后启动常驻数据执行器。正式环境使用对应的生产配置和 `pnpm prod run`。

从 D1 0015 升级到 0016 时，先停止旧数据执行器、备份数据库，再应用迁移。迁移在旧租约仍有效时会失败并回滚。更新网关与执行器到同一发布版本后再恢复数据任务。

从 D1 0016 升级到 0017 时，暂停提交历史研究任务，等候已受理任务结束，再备份数据库。迁移把历史回测执行事件的截止时间校准为发布后 7 天。存在排队、执行或取消中的历史任务时，迁移会失败并回滚。切换同一版本的网关和研究节点后再恢复提交。

### 部署验收

首次对外开放前，在内测域名完成真实授权、双节点争领和接手、跨云耗时、研究发布、通知及恢复验收，记录镜像摘要、Worker 版本和测量样本。核对正式计算节点读取的行情版本、交易截止日和指数快照。研究者从空工作区开始使用。[工作区验收](../docs/design/personal-research-workspace.md#开发期切换与部署验收)

结束验收计算任务后，在 Contabo 用 `pnpm qualification down` 停止资格节点。为正式环境选择 `/etc/thesistrace/compute.env` 并执行 `pnpm config:init --production`，填写正式网关及存储凭据。用 `node tooling/dev/runtime.mjs production node-identities` 生成正式节点指纹。进入切换窗口后从通过验收的部署分支执行下列命令。需要接入保留数据时，先用 `pnpm prod run` 完成[首次接入保留的回测输入](#首次接入保留的回测输入)，再用 `pnpm prod validate` 和 `pnpm prod up` 启动正式计算节点。

进入正式切换前，先在 `apps/web/wrangler.jsonc` 配置并核对正式环境的 `DATASETS` 绑定。配置检查通过后再执行 D1 迁移及节点登记。

```sh
node apps/web/scripts/cloud-release.mjs check product &&
pnpm --dir apps/web exec wrangler d1 migrations apply thesistrace-workspace --env="" --config wrangler.jsonc --remote &&
pnpm --dir apps/web exec wrangler d1 execute thesistrace-workspace --env="" --config wrangler.jsonc --remote --file /path/to/product-identities.sql &&
node apps/web/scripts/cloud-release.mjs deploy product /etc/thesistrace/product-worker.json
```

在 Cloudflare 核对该域名原有重定向及 DNS 记录，在切换窗口解除冲突。浏览器重新登录，检查四个入口，用 Chat 提交并收到原对话通知，再用同一报告引用经 REST 与授权 MCP 读取。记录 Worker 部署版本、计算镜像、行情版本及实际回跳域名。[Worker 自定义域名](https://developers.cloudflare.com/workers/configuration/routing/custom-domains/)
