# P10A 准入设计

本设计已用于 P10A 本地实施，授权范围内的 8 项门槛均通过。采用独立 PostgreSQL 实例的隔离方案，保留原 Web、MCP、Durable 和报告链路。TEN-08 限于合成旧库兼容与拒绝接管。P10B 的生产密钥、备份恢复、灾备和公网部署另行准入。[实施与验收](tenant-isolation.md) · [P11 审阅](p11-delivery-review.md) · [阶段边界](codex-prompts-v2.4.md#p10a--生产多租户身份授权与-rls需要时单独发送)

## 当前缺口

| 边界 | 当前事实 | P10A 需要建立的约束 |
| --- | --- | --- |
| HTTP 与会话 | 单个 HostPolicy.owner 提供宿主身份。会话校验比较配置 owner，前端选择的数据或 Run ID 进入后续授权 | 经验证的用户身份映射组织成员关系，由宿主生成 tenant_id、subject、权限、会话和授予世代。每次读取或操作都校验所选组织及权限 |
| Dataset、Registry 与 SQL MCP | 宿主检查 Dataset/version，MCP 子进程接收固定 scope。上传表逐表授予共享 upload_reader SELECT，固定 SaaS Reader 和 Registry 也使用共享角色 | 以租户绑定的 DB 身份执行 MCP 和摄取。在元数据表限制租户行，在物理上传表验证所属租户和表级权限 |
| RAG | 原链路按 Corpus、来源、索引与 Dataset pin 限制，rag_reader 的表授权覆盖共享 RAG 表 | Corpus、sources、indexes、chunks 及引用关联都带租户边界。先限制租户与授权语料库，再做向量检索 |
| Durable 与 Saver | Backend 按 owner 和 manifest 校验。AsyncPostgresSaver 使用独立连接，以 run_id 作 thread_id，官方 checkpoint 表权限由共享 runtime 角色取得 | 将可信租户和 Run 固定在 manifest、账本、调用和工件中。对独立 Saver 连接建立数据库级硬隔离 |
| Web outbox 与缓存 | 当前 Web outbox 按 owner 过滤，P11D 全局候选跨 owner 查询。缓存包含 owner、宿主策略、授予世代和来源 pin | Outbox 消费、缓存引用和重读证明都须租户绑定。跨租户容量统计仅暴露受信控制面所需的有限元数据 |
| 对象、Trace 与维护 | 上传原件在宿主私有路径，Trace 按 Run 授权，维护角色可在同一 PG 事务清理 execution 与 Saver | 生成租户命名空间及访问权限，跨租户对象引用、观测导出、保全、预览和实际删除均失败关闭 |

[会话与授权](../src/datapilot/web/store.py) · [上传角色与摄取](../src/datapilot/ingestion/service.py) · [MCP 子进程](../src/datapilot/runtime/mcp_client.py) · [数据库角色](../src/datapilot/db/management.py) · [Saver 初始化](../src/datapilot/persistence/management.py) · [Durable](../src/datapilot/persistence/session.py) · [维护事务](../src/datapilot/persistence/retention.py)

## 建议采用的身份与隔离方案

1. **应用身份。** 由服务端认证适配器验证发行方、签名、受众和有效期，再用发行方与稳定 subject 查询当前组织成员关系。允许浏览器选择目标组织，服务端独立核对成员资格并签发绑定会话。以不变的 tenant_id 为数据隔离键，用户 subject 与现有 Run owner 作为独立权限维度。对象 ID 只作定位。第一轮使用隔离的合成签发器，生产身份提供方和组织管理员绑定另行决定。
2. **请求到 Worker。** 创建、审批、取消、恢复均走同一可信权限校验。Run manifest、outbox 和授权记录绑定 tenant_id、subject、资源版本与授权世代。Worker 从持久化绑定和可信角色映射重建身份，并核对当前成员关系与授予。客户端字段、Prompt、工具输出、Cache 和 Checkpoint 中的字段只参与一致性核对。恢复继续服从原 Journal，结果未知保持阻断。发布前及报告读取前均复查授权，撤销时序沿用已验证的短事务守卫。
3. **共享的应用表。** 为身份关联、Web 元数据、Dataset/catalog、P3 Registry/Evidence/Verification、RAG 和 execution 设计 tenant_id 及复合唯一键和外键。运行时的 Web、MCP、Runtime 和维护凭据按租户与用途绑定。RLS 从已认证数据库登录角色的固定映射解析租户，读写分别覆盖 USING 和 WITH CHECK。应用表启用并验证 FORCE ROW LEVEL SECURITY。普通应用角色没有表所有权、超级用户、BYPASSRLS、跨租户角色切换、TRUNCATE 或 DDL 能力。约束冲突与引用错误对外统一脱敏，并测试是否会泄露对象存在性。SET LOCAL 可用于事务观测和一致性复查，租户权威来自数据库角色。共享池按租户和用途分区，归还前清理会话状态，并用复用与异常回滚测试证明隔离。[PostgreSQL 17 行级安全](https://www.postgresql.org/docs/17/ddl-rowsecurity.html) · [PostgreSQL 17 SET](https://www.postgresql.org/docs/17/sql-set.html)
4. **上传、检索和对象。** 上传物理表保留表级隔离，由可信目录绑定 tenant、Dataset/version、表标识及授权用途。摄取只给同租户 reader 开放该表。固定 SaaS 数据另行证明共享样本或租户私有边界。原件、解析产物和观测文件按租户路径或存储 ACL 分区。相同 SHA、表名、缓存键或高相似向量均继续经过所属租户和来源 pin 校验。
5. **Saver 硬隔离。** 首选同一 PG 内每租户独立 checkpoint schema、独立 runtime／maintenance 登录角色和精确 schema/table ACL。由可信配置选择命名空间与连接，官方 Saver 仍以原 API 初始化，锁定依赖 3.2.0。限定连接 search_path 并验证其他租户 schema 连显式限定也无法读写。这样保留 execution 与 Saver 在同一事务内清理的能力。此方案以实际 Saver 查询、连接复用和 ACL 反例通过为前提。现有固定角色名检查及集群角色初始化需改为受信的按租户角色验证与独立配置。如果无法证明共享集群边界，回退设计采用每租户独立数据库，execution 与 Saver 同库迁移，并验证登录角色和 CONNECT 隔离。保留旧 Saver schema 与历史迁移。[依赖锁](../uv.lock) · [现有维护行为](../src/datapilot/persistence/retention.py)
6. **P11D 控制面。** 首轮租户试点采用每租户范围内的原 outbox 消费。生产化的跨租户配额控制单独证明，只允许有权的调度身份读取必要的容量投影、消费方租约和不透明任务标识。租户角色无法跨域扫描 payload。验证离线宿主的队头不会占住空闲槽，以及启停、升级时不会混入绕过全局槽位的旧 Worker。共享容量未经验证时保持租户内策略。[P11 审阅发现](p11-delivery-review.md#合入前审阅发现)

## 实施顺序与回退

1. 冻结身份契约、表级矩阵、最小角色和两租户测试种子。列明哪些共享内容本身公开，私有数据默认需要租户绑定。先建立两个隔离角色与会话可复用的负例。
2. 在新隔离库通过新 Alembic 迁移加入租户字段和权限。先以空库和合成旧库验证 preflight、完整回填和约束。历史迁移、依赖和 P7／P11 封存物保持原样。
3. 接通认证与成员关系，再逐层接通 Dataset/SQL、Registry、RAG、Durable/Saver、发布、缓存、Trace 和维护。每次启用均核对权限快照、正例和同一层的跨租户反例。
4. 旧单用户数据采用独立审批的映射清单。只迁移显式归属且验证完整的对象，缺归属、冲突、未闭合 Run 或未知调用进入隔离清单。按只读盘点、导出、隔离导入、行数与哈希、引用检查、经批准切换的顺序进行。回退切回原专属本地环境或停用新入口，保留新旧证据与迁移后的数据，恢复时按原 Journal 对账。

## 零付费验收门槛

使用隔离真实 PostgreSQL 17／pgvector、真实 MCP、HTTP Mock 和独立合成组织 A、B。A、B 同时具备各自的有效角色和数据。每个反例记录请求身份、执行角色、目标对象、边界拒绝结果、side effects 与前后证据摘要。系统在两租户正常读写和恢复的同时，跨租户读、写、引用、报告、审批、缓存命中和恢复均不得成功。拒绝结果不得泄漏另一个租户对象是否存在。P7 Holdout 保持封存。

| Gate | 必须验证的对照 |
| --- | --- |
| TEN-01 认证和成员关系 | 有效成员与非成员。伪造 tenant、owner、请求头或会话，切换组织，用户兼属两组织，成员撤销后重放旧会话，审批角色越权 |
| TEN-02 PG 权限和池复用 | 真实应用登录角色直连测试 SELECT、INSERT、UPDATE、DELETE 与跨租户 FK。核对 FORCE RLS、所有权、BYPASSRLS、角色成员关系、默认 grants、显式 schema 访问、事务提交／回滚及 A→B 复用 |
| TEN-03 上传、SQL 与 Registry | 两方同名 Dataset、相同内容和有效异租户版本引用。固定 SaaS Reader 与 uploads Reader 的区别。拒绝越权 Schema、Metric、Evidence、Verification 和引用拼接 |
| TEN-04 RAG 与对象 | 同名文档、相同 SHA、相似文本和同名 Corpus。仅本租户授权内容可检索。拒绝伪造 source/index pin、另一方原件路径和跨租户引文 |
| TEN-05 Durable、恢复与维护 | Worker 重启、并发恢复、跨租户 run_id/thread_id、Checkpoint blobs/writes、账本、工件和 Trace。已提交输出仍保持原租户，未知结果保持阻断。维护 dry-run、hold 和实际删除不得接触另一租户，同一租户跨表删除保持事务性 |
| TEN-06 缓存、发布与撤权 | 两租户相同题目、值与来源摘要的冷暖对照。拒绝跨租户缓存引用。成员、Dataset 或回执在 MCP 复核后撤销时，三种模式均阻断报告返回和 outbox 成功确认 |
| TEN-07 调度和容量 | 模拟租户并发、账号刷新、直接 API／Chat／恢复并用。验证容量统计边界、离线队头、容量域配置变更和未纳管派发者。确认状态超时与取消后无多发 |
| TEN-08 历史迁移与回退 | 无归属、歧义、半迁移、已提交、未知、保全记录分别演练。先验读旧环境，再核对新租户数据范围、行数、内容哈希和引用。验证回退后无身份串线或重复外部调用 |

Gate 证据应绑定源码、数据库角色与策略、模型及镜像、两租户来源、预期和原生 JUnit。未覆盖的路径标为待验收。P10A 的实现交付还需要实际隔离文档、迁移与最小权限审计、失败原件及可复现回退记录。完成并复核这批 Gate 后才进入 P10B。
