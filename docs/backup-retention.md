# P10B 备份、恢复与保留手册

按独立 PostgreSQL 租户单元操作。现有保留依赖见 [P6C 数据地图与清理规则](data-retention.md)，新边界见 [ADR-026](adr/0026-data-protection-recovery.md)。

## 逻辑备份与完整恢复

1. 关停该单元的 API、摄取、Worker、定时器和其他写入连接。记录可信隔离手段、最后提交点、已发出的外部请求及未对账条目。备份工具检查数据库连接安静状态，并在 PG 一致性快照前后核对对象字节。跨数据库和文件系统一致性依赖持续的运维停写。
2. 使用 PG 17 客户端和原独立操作身份。通过受控环境提供 `DATAPILOT_P10B_DATABASE_URL` 和 `DATAPILOT_P10B_KEY_FILE`。后者指向隔离的 32 字节原始密钥文件。受信 TLS 远程连接需明确 CA。选用新归档路径和对应 key ID，传入宿主的单元私有数据根。
3. 归档范围为完整 PG 自定义 dump 和单元私有 `objects/`、`sources/`。加密前载荷上限为 128 MiB。包含事务一致的应用数据、Catalog/P3、RAG、Outbox、Saver 父子图、Ledger、Artifact 和 Journal。密钥、主机配置、日志、PG 全局角色密码与 DB 级连接授权不进入归档。对象范围之外的日志与遥测由独立保留方案覆盖。密文提交使用新路径，审阅输出为受限元数据及哈希。
4. 在独立 PG 17 集群预置同名最小权限角色、新密码及空 `template0` 库，撤回 PUBLIC 和应用角色的 CONNECT，防止恢复期间接入。恢复私有目录必须不存在。只接受可信归档来源。审核归档的租户、key ID、摘要、目标库身份及目录，再用精确计划哈希执行。数据库对象通过 `pg_restore --single-transaction` 恢复。PG 与文件是两个提交面，任何未闭合状态保留离线，另选新目标重做。
5. 先验证 RLS、角色、对象校验和、Saver 父子记录、Ledger、Artifact、Journal、P3 与原报告。切换使用可信宿主批准的稳定逻辑服务身份，旧单元持续停写。以独立权威核对切点之后的 Provider/工具副作用、成员和来源撤销、未知请求、保全及缓存证明。恢复的 Journal 只证明切点以前的记录。接入前应由可信运维审阅并使复制来的浏览器会话失效，重新签发凭据，再确认受影响的审批和缓存回执。仅轮换签名密钥无法撤销数据库中已经建立的会话。已提交调用按原 Journal 复用，未知结果保持阻断。
6. 若验证失败，继续隔离新单元。旧单元在未发生分叉写入且经过外部效果核对后可用原路由恢复。若已经出现分叉或未知副作用，暂停接单，由运维核对后确定权威分支。

以下命令在可信操作环境运行。分别使用源和目标专用连接，归档路径与密钥代次保持对应。

```powershell
uv run --locked python -m datapilot.operations.backup create --tenant-id $tenant --key-id $generation --archive $archive --object-root $sourceRoot --writers-stopped
uv run --locked python -m datapilot.operations.backup inspect --tenant-id $tenant --key-id $generation --archive $archive
uv run --locked python -m datapilot.operations.backup plan-restore --tenant-id $tenant --key-id $generation --archive $archive --object-root $targetRoot
uv run --locked python -m datapilot.operations.backup restore --tenant-id $tenant --key-id $generation --archive $archive --object-root $targetRoot --reviewed --confirm-hash $reviewedHash
```

逻辑归档是完整应用恢复介质。恢复仅接受可信 PG 源，源的数据库管理员能够控制归档中执行的 SQL。 [PostgreSQL 17 pg_restore](https://www.postgresql.org/docs/17/app-pgrestore.html)

## 物理 PITR

生产环境使用受支持的全量物理基础备份、连续 WAL 归档、独立加密和保留。记录起止 LSN、时间线、base manifest、WAL 连续性、租户和对象版本映射。对独立副本执行 `pg_verifybackup`，恢复到批准的事务切点，先保持只读或暂停，再通过上节的授权、原件和外部效果核对。WAL 归档缺失或对象版本无法匹配时暂停。异地复制、对象切点和正式 KMS 交付需要生产证据。 [PostgreSQL 17 连续归档与 PITR](https://www.postgresql.org/docs/17/continuous-archiving.html)

独立合成物理演练使用固定 PG 17 镜像和隔离网络，创建基础备份、强制归档 WAL、恢复到命名切点并暂停。该演练验证保留切点前记录、排除切点后的已提交记录。物理演练卷保留在专用合成环境。产品级报告、P3 及模型重放由另一条逻辑恢复演练验证。

## 定时保留

调度器只以 `datapilot_maintenance` 和单元 UUID 定期生成有界预览。DSN 来自受控环境，须提供 `verify-full` 和显式 CA。以私有文件保存输出，不将 Run ID 或计划写入公开日志。每轮默认最多检查 32 项，可按原预览游标继续。单元级定时任务从可信宿主启动，生成预览的权限与批准删除的责任分开。

审核保全、过期、终态、审批、运行租约、unknown 和引用检查后，用精确计划文件与确认哈希应用。原 Retainer 在事务内重查并整 Run 删除 Saver 父子图与 execution 依赖。已确认的原子删除回执支持同计划安全续做。Dataset、业务表、P3 原证据和非到期缓存继续独立保留。计划默认省略缓存，需单独选入。过期访问关闭与物理删除分别审计。备份和 WAL 的过期销毁由独立保留策略处理，法律保全优先。

单元级定时器固定调用 `preview`，限制同时运行实例为 1。每个分页窗口保存上一次已验证的预览作为下一页输入，完成一轮后才从第一页开始。写预览的账号没有备份密钥，审阅产物存入仅该单元维护者可访问的目录。调度、审阅和执行分别记录时间与摘要，应用必须继续使用当前计划哈希。

```powershell
uv run --locked python -m datapilot.operations.lifecycle --tenant-id $tenant preview --limit 32
uv run --locked python -m datapilot.operations.lifecycle --tenant-id $tenant preview --after-plan $privatePreviousPlan
uv run --locked python -m datapilot.operations.lifecycle --tenant-id $tenant apply --plan $privateApprovedPlan --reviewed --confirm-hash $reviewedHash
```

## 演练口径与复现

- 逻辑 RTO 从开始恢复到读取原业务报告并完成证明复核。逻辑 RPO 以归档快照时间和最后可恢复提交点为准。停写的合成窗口只能说明该切点内的数据完整性，生产恢复目标由实际调度间隔、归档落后与对账结果决定。
- PITR 测量从创建离线目标到验证暂停点的时长。切点前后合成提交的时差与恢复缺口单列。实验中的秒级时间只描述本机合成数据，生产 RPO/RTO 需覆盖真实体量、异地下载、凭据、授权和外部效果核对。建议把逻辑恢复 10 分钟、物理恢复 5 分钟作为本地演练目标，生产目标待部署审阅。
- 复现仅使用未用过的批次编号和固定本地镜像。原始记录写入忽略的 `artifacts/`，使用独立合成容器和卷。

```powershell
.venv-313/Scripts/python.exe -B scripts/p10b_rehearsal.py r7
.venv-313/Scripts/python.exe -B scripts/p10b_pitr_drill.py 9
```

## 本地验收结果

2026-11-10 最终候选 `r3` 通过 3 项真实 PostgreSQL 17／MCP 原生用例，失败、错误和跳过均为 0。隔离环境实际协商 TLSv1.3，错误 CA、错误主机名和禁用 TLS 均被拒绝。源码清单 SHA256 为 `ede4e7f0ee3926d1d3b369f564d7db9efb197c225afc1533ec90bbdbcb40e205`，结果 SHA256 为 `af549b708a330e8c66e61082be1eef2079bd496705eb0ea982e4f58159504af6`。

| 验证 | 最终观察 |
| --- | --- |
| 加密逻辑快照与独立恢复 | 19 张被核对的表和 3 个对象文件与停写切点一致。离线恢复 0.220 秒，从审阅后的恢复入口到原 API、P3、RAG 与 Journal 核验 36.096 秒。错误租户、错误密钥、篡改、陈旧计划及非空目标被拒绝 |
| 外部效果与凭据 | 已提交响应复用，unknown 继续阻断。恢复后模型调用为 0。原数据库密码和旧签名令牌的重新登录尝试被拒绝 |
| 保留清理 | 保全、审核、uncertain 与活动租约均受保护。陈旧计划被拒绝，Saver 注入故障时原子回滚，可凭原计划续做。清理 2 个过期 Run thread 和 1 条过期缓存，非过期缓存、业务数据与 P3 保留 |
| 独立物理 PITR `r2` | `pg_verifybackup` 通过，归档 WAL 可恢复到命名切点并暂停。切点前 2 行保留，切点后 1 行排除。基础备份及校验 1.590 秒，恢复启动至验证 2.451 秒 |

Python 3.11／3.13 非集成各 1,743 项通过。正式原生、物理 PITR 和诊断的证据分别保存在 `artifacts/p10b-rehearsal-20261110/` 和 `artifacts/p10b-pitr-20261110/`。原始诊断保留，验收数使用最终批次。外部 Provider 调用和现有数据迁移均为 0。生产 KMS、加密卷、异地 WAL、生产身份和业务切换另需部署证据。
