# P10B 数据保护与部署审计

本阶段沿用 P10A 独立租户 PostgreSQL 单元和原 Web、MCP、Durable、P3 验证。交付范围是仓库内的安全控制、运行手册及隔离合成演练。生产启用需提供独立的身份、网络、存储和密钥审阅记录。[租户隔离](tenant-isolation.md) · [P10B ADR](adr/0026-data-protection-recovery.md)

## 数据地图

| 数据 | 等级与最小化 | 存储、传输与保留 |
| --- | --- | --- |
| 业务表、Dataset/P3 Registry、Evidence/Verification | 受限。应用查询仅走 scoped MCP。浏览器使用经核验的报告投影 | 单元 PG 数据目录、WAL 和恢复副本同级保护。PG 连接支持 `verify-full`；生产卷加密和业务保留由部署审阅 |
| 上传原件、摄取源、RAG 原件/向量/索引 | 受限。原件无公开下载入口，RAG 只使用已授权来源 | `objects/`、`sources/` 位于租户私有目录，RAG 元数据与索引位于 PG。原件仅随同租户加密快照恢复，业务来源按独立保留审批处理 |
| Saver checkpoint/blobs/writes、Artifact、调用 Journal 和账本 | 受限。可能含模型上下文、内部引用和业务材料 | 同库切点备份。归档与副本采用同一密级。确认过期且可安全清理时，维护身份整 Run 删除，保全与 uncertain 优先 |
| 会话、对话、Outbox、精确缓存与结构缓存 | 受限。会话保存摘要，缓存仅保存已审阅证明引用及身份范围 | 缓存、权限世代与任务状态一起恢复。读和发布仍通过原授权与证明守卫；缓存按独立到期清理 |
| Provider 健康、尝试、费用与服务指标 | 内部。保留别名、状态、延迟和用量。供应商密钥、正文与完整请求不得进入日志或指标 | 随 PG 恢复的健康/历史先复核当前策略。磁盘观测另设保留期限，默认关闭远端发送 |
| 本地日志、OTel、浏览器会话 | 内部或受限，按投影内容定级 | 日志只用脱敏字段。远程 Langfuse 未接入；启用远程采集需核对字段、接收目的地、TLS、保留和导出权限 |
| PostgreSQL、Provider、签名与备份密钥 | 密钥级，按服务和用途分离 | 凭据经可信宿主单独注入，放在备份之外。生产部署用独立密钥管理与审计，恢复凭据重新签发 |

数据库 RLS 与文件权限限制主体访问。静态加密还要求 PG 数据目录、WAL 归档、对象存储、日志与副本由单独密钥保护。逻辑备份文件使用 AES-256-GCM，原生 PITR 演练卷仅含合成数据。生产磁盘、WAL、对象存储及遥测的加密证据分别签收。

## 部署审计表

| 检查 | 仓库控制与验证方法 | 生产部署前证据 |
| --- | --- | --- |
| 管理端口与网络 | Compose 规范化清单检查实际发布字段，默认仅回环。可选明确 edge 时，只有该服务允许发布 TCP 443。Host/Origin 守卫先于授权 | 外围防火墙、管理面路径、边缘证书和实际监听拓扑复查 |
| PG 传输 | P10A 单元所有应用 DSN 可统一启用 `verify-full` 和显式 CA。预检核对实际 TLS 版本、证书、只读事务和当前登录角色 | 正式 CA、证书轮换、HBA 规则及所有实际角色的连接证据 |
| 角色 | 应用、Reader、摄取、Registry、Runtime、Saver owner、维护和备份操作身份分离。真实合成库核对 role flags、RLS 和恢复权限 | Owner/管理员从运行与 MCP 隔离，备份需读取完整可信单元。生产部署审阅备份身份权限和登录审计 |
| 请求大小与速率 | 原 ASGI 接收上限处理实际请求体。可选宿主速率按入口、登录与已验证 subject 限制，固定窗口、内存有界。转发 Header 和 Cookie 刷新不改变配额主体 | 按实际节点数设定边缘连接、请求体、认证和总速率上限。本地计数器范围为单 API 进程 |
| 错误与遥测 | 公开错误脱敏，部署预检只输出检查结果。日志及 OTel 使用允许列表，隐私测试核对采集字段 | 经审阅的只写接收身份、脱敏采样、访问日志和独立保留策略 |
| 密钥轮换 | 本地 HTTP Mock 验证旧 Provider Key 返回 401，更新可信配置后新 Key 可用，路由绑定保持同一供应商和模型。归档选择明确的密钥代次 | 托管密钥与供应商撤销由运维审阅，实际调用与吊销回执需独立授权 |
| 备份隔离 | 归档认证绑定租户及密钥代次，恢复必须审批精确目标和哈希。外部效果恢复先隔离并对账 | 异地加密副本、不可变保留、恢复授权分离、密钥访问审计和事故演练 |

TLS 预检对可信 DSN 使用只读连接。公开日志不要保存原始 Compose 展开内容。PG 客户端 `verify-full` 同时校验 CA 与目标身份。 [PostgreSQL 17 libpq TLS](https://www.postgresql.org/docs/17/libpq-ssl.html)

```powershell
docker compose -f compose.yaml -f compose.demo.yaml --profile demo --profile demo-init config --no-env-resolution --format json |
  uv run --locked python -m datapilot.operations.deployment compose
# 宿主通过受控环境注入 DATAPILOT_P10B_AUDIT_DATABASE_URL
uv run --locked python -m datapilot.operations.deployment pg-tls
```

启用限流由可信 HostPolicy 的 `request_rate` 指定 `window_seconds`、`ingress_per_window`、`bootstrap_per_window`、`subject_per_window` 和 `max_subjects`。数值以负载和边缘配置审阅为准。生产部署须有实际 TLS 终止、认证、访问审计和端到端部署验收。

### 通用 Web Agent 的模型外发

通用 Web 任务由宿主按本机模式处理，或由有权审批外发的操作者审阅完整任务和目的模型。批准绑定原问题、固定指标与权限范围、每个 Dataset 版本与内容哈希、检索索引和允许的文档。授权范围变化后重新审阅。批准外发意味着该外部模型可接收获准问题及其工具反馈，含真实客户数据的任务应留在本机，直到取得覆盖这些字段的明确许可。账单问法和 POS Planner 继续使用各自只含允许线索的传输。

从受控宿主审核当前任务与来源后，生成计划条目。使用路由配置时传入获准的 `--profile`。命令输出两个摘要，操作者审阅后可写入私有宿主配置的 `model_egress_reviews`。重新加载宿主配置后使用同一审阅范围创建新任务，以便恢复时继续绑定相同审批。既有带封存准入的批次使用自己的可信审批。

```powershell
uv run --locked datapilot-web model-egress-review-plan $runId
```

2026-11-10 本地审计核对了 4 个 Compose 服务及 3 个回环端口。13 项部署定向测试通过，包含可疑端口配置、受信 URL、HTTP 请求体及速率、Key Mock 轮换。真实 PG 的 TLSv1.3 和三项拒绝对照通过。测试原件和生产待验收范围见[备份与保留手册](backup-retention.md#本地验收结果)。

## 密钥生命周期

1. 备份密钥按租户和代次保管。归档只保存加密内容，受信工具传入对应 key ID 和密钥。生产要求由独立 KMS/HSM 包裹数据密钥，授权恢复人解包，备份身份不能删除保全或变更过往归档。
2. 新代次先覆盖新的备份。抽样恢复后再切换写入代次。旧代次保留至其备份和保全到期，按批准审批记录停用、撤销或销毁。Windows 私密目录依赖部署侧 ACL，Linux 运维工具对密钥文件另有权限检查。
3. 轮换供应商凭据时先封存新模型派发，核对已 issued 和 uncertain 请求。受信配置加载新 Key 并验证同一供应商、模型、endpoint alias 和路由策略后，恢复可安全派发的任务。上游撤销旧 Key 后检查拒绝结果及审计记录。已提交与不确定调用继续按原 Journal 处理。
4. 恢复环境用新签发的运行、维护和管理凭据。外部身份与访问撤销事实以当前权威来源重新核对，旧快照不可重新授权已撤销的成员、来源或凭据。
