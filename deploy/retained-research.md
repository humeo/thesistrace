# 切换前迁移历史研究

迁移源为 PostgreSQL 研究契约 0018，目标为最新迁移记录为 `0016_dataset_publication_receipts.sql` 的新 D1 数据库和单独的私有报告 R2 桶。先保持原服务可恢复，验收结束后再将网关绑定到目标库。身份映射是一个 JSON 对象，键为原研究者 UUID，值为已核实的 WorkOS 用户 subject。只将需要保留的研究者写入映射，`{}` 表示本次没有历史研究需要导入。

源库若仍为 PostgreSQL 0011，先取得同一时间点的数据库、对象桶、行情和指数目录备份，在隔离环境恢复。依次对副本执行仓库中 0012 至 0018 的版本迁移，每一步先备份、核对迁移结果和数据，再继续下一步。到达 0018 后，以下步骤中的源是这份已升级的副本。迁移期间保留最初的 0011 备份，以便独立恢复和核对。

在副本上通过 `uv run --project apps/core python -m thesistrace.migrations.<模块>` 执行各版命令。按下表顺序，先运行检查，核对输出后再以 `--apply --database-backup <该步之前的已验证备份文件>` 应用。

| 目标 PostgreSQL 版本 | 模块 | 额外输入 |
|---|---|---|
| 0012 | `published_generations_0012` | 检查和应用均需 `--data-mount <副本行情目录>` |
| 0013 | `factor_metrics_0013` | — |
| 0014 | `experiment_pages_0014` | — |
| 0015 | `research_management_0015` | — |
| 0016 | `forward_registration_0016` | — |
| 0017 | `source_grants_0017` | — |
| 0018 | `research_versions_0018` | 应用时还需 `--object-backup <已验证的对象存储备份文件>` |

1. 在取源备份前暂停源端的写入、计算、行情更新与清理。给迁移命令配置源 Core 的 PostgreSQL、对象桶和两个挂载目录。使用与源服务器同一主版本的 PostgreSQL 客户端。将备份写到两个挂载目录之外的私有目录，记下命令返回的 SHA-256。

   ```sh
   uv run --project apps/core python -m thesistrace.migrations.retained_workspace backup /private/archive/research-0018
   ```

2. 对已删除的提交、策略批次以及无法从冻结方案还原的原始命令，给 `prepare` 传入 `--requests /private/admissions.json`。每项包含 `owner`（源 UUID）、`operation`（如 `submit_research_batch`）和 `arguments`（最初的完整 MCP 参数，含 `request_id`）。命令会比对源凭据，再用仓库内的 Node 网关实现生成目标凭据。缺原件时按请求编号列入 `needs_review`。对 0018 已认证的旧报告，清单的 `retired_admissions` 单列其 `research-runs.admit/v1` 凭据、原编号和指纹。该键继续占用，新命令使用此键会冲突。无投影证明时也可提供该旧操作名及最初命令，准备步骤按原协议核对指纹。迁移在已安装 pnpm 工作区依赖的检出目录执行。

   将 Core 环境改为有相同数据库角色的空克隆库、空对象桶、空行情和指数目录。下面的命令核对备份中每个文件，实际恢复数据库、挂载和对象，再从克隆读取研究记录。输出目录保存 `package.json` 和带校验值的对象。清单列出选中与排除的研究者、原实验与报告引用、批次成员、跟踪发布和删除事实。核对 `needs_review` 与备份摘要。仍在执行的研究或缺少原始证据的记录必须先在源端核实。

   ```sh
   uv run --project apps/core python -m thesistrace.migrations.retained_workspace prepare \
     /private/archive/research-0018 /private/identities.json /private/staging/research \
     --backup-sha256 "$BACKUP_SHA256"
   ```

3. 将 `THESISTRACE_DATA_MOUNT` 指向已确认的 Contabo 本地数据卷。该卷由研究节点和网关的私有数据服务只读挂载。S3 环境指向目标 R2 报告桶。命令把行情、财务、指数及其索引放在选定的数据卷上，并校验 R2 中的报告文件。两侧均通过后才生成 SQL。源库记录的行情发布顺序在目标中按导入时间排序，正式报告保留原发布时间、持仓和估值口径。

   ```sh
   uv run --project apps/core python -m thesistrace.migrations.retained_workspace stage \
     /private/staging/research --sha256 "$PACKAGE_SHA256" --sql /private/staging/publish.sql
   ```

4. 在专用于此次切换的 Wrangler 配置中核对数据库 ID、目标迁移版本和报告桶。读取 `d1_migrations` 的最新记录，确认与本次迁移包的 `workspace-d1-0016` 匹配。先导出空目标，再执行文件，最后读取导入凭据。重复执行同一文件保留已有成果，同一备份和身份映射再次生成的包复用既有导入凭据。备份或身份映射不一致时中止。[D1 文件导入与导出](https://developers.cloudflare.com/d1/best-practices/import-export-data/)

   ```sh
   pnpm --dir apps/web exec wrangler d1 execute DB --remote --config "$CUTOVER_CONFIG" --command "SELECT name FROM d1_migrations ORDER BY id DESC LIMIT 1"
   pnpm --dir apps/web exec wrangler d1 export DB --remote --config "$CUTOVER_CONFIG" --output /private/staging/before.sql
   pnpm --dir apps/web exec wrangler d1 execute DB --remote --config "$CUTOVER_CONFIG" --file /private/staging/publish.sql
   pnpm --dir apps/web exec wrangler d1 execute DB --remote --config "$CUTOVER_CONFIG" --command "SELECT * FROM retained_workspace_import"
   ```

5. 在隔离网关上通过 REST 和 MCP 按原编号核对实验、文件夹、批次成员、已删除记录、报告版本以及跟踪账户的现金、总持仓与可卖持仓。用原到期时间核对逐股明细。将备份摘要、目标资源标识、导入凭据、核对结果和失败原因一起记入本次切换记录。失败时保持路由指向原服务，隔离失败目标并保留诊断。可从已校验备份恢复到新的空克隆，使用同一包重新发布。

恢复克隆会包含源业务库和源对象桶的原始内容。备份、身份映射、包和 SQL 使用同等级的私有存储。正式生产域名只在部署验收工单通过后切换。
