# P10A 租户隔离

P10A 使用两个隔离的合成租户验证真实 PostgreSQL、MCP、FastAPI 和原 Durable。容量边界另用隔离的未绑定 PostgreSQL 夹具，复用原 P11D 服务策略和 Outbox。模型端为本地 HTTP Mock。[准入设计](p10a-admission-plan.md) · [ADR-025](adr/0025-tenant-cell-isolation.md)

## 可信宿主配置

- 每个单元拥有唯一 UUID、独立 PG 实例与私有目录。每个宿主配置文件包含独立的租户签名密钥及 Web、Runtime、MCP Reader、Upload Reader、RAG Reader、Ingest、Registry、RAG Ingest、Maintenance 的最小权限连接。连接必须指向同一单元，每个角色使用独立密码。Owner 和管理员凭据只留在显式运维环境。
- 在新空库按原命令完成角色初始化与 Alembic 迁移，使用 `datapilot.db.tenant_cell.bind_cell` 由数据库 Owner 固定 UUID，再运行原 Runtime/Saver 初始化和合成数据种子。每个应用登录可读取自己的租户标记。只有 Owner 可以维护成员，世代变化后的旧会话、Run 和命令授权失效。
- 本地客户端在 `POST /api/v1/session` 提供签名 Bearer，以会话 Cookie 和 CSRF 继续调用。合成签发辅助函数为 `datapilot.web.tenant_access.sign_test_token`，只在可信测试端执行。租户模式使用环回 API，旧 HostKey 登录和 Streamlit 启动入口仅适用于单用户模式。
- 数据库 RLS 覆盖 SaaS、Catalog、P3、RAG、Web 与 execution 的应用表。原上传表由同单元摄取角色拥有，仅按表授权给 Upload Reader。官方 Saver 表独立于 Alembic 管理，数据库隔离及原 Runtime/Maintenance 权限共同约束访问。对象目录、MCP 连接及 Durable 配置使用可信租户身份。

## 验收记录

2026-11-09，隔离 PostgreSQL 17.11／pgvector 0.8.6、官方 Saver 3.2.0、真实 MCP、固定 BGE、环回 HTTP Mock 与合成身份。

| 门槛 | 验证证据 |
| --- | --- |
| TEN-01 认证 | 双组织成员、伪造身份、分析员审批拒绝、撤销后重放。状态和 Trace 在读取期间撤权后拒绝返回 |
| TEN-02 PostgreSQL | 43 张应用表的 FORCE RLS 与最小角色，跨单元凭据和引用拒绝，池复用及回滚，成员撤销与授权事务锁 |
| TEN-03 上传、SQL、P3 | 同内容和同名来源各自核验。固定 SaaS Reader 和 Upload Reader 通过真实 MCP，异租户 Registry 证据及核验记录被拒绝 |
| TEN-04 RAG 与对象 | 同 SHA 文档各自检索并核验原引文，异租户引用、伪造索引 pin 和路径别名被拒绝 |
| TEN-05 Durable | 冷进程复用已提交响应，两个恢复进程仅一个接手，未知结果保持阻断。跨租户维护被拒绝，实际删除与回滚通过 |
| TEN-06 缓存和发布 | 两租户各自冷暖命中。三种模式覆盖成员、Dataset 停用和授予世代变化，结构精确模式另覆盖 v2 回执撤销。报告读取和 Outbox 成功确认均被阻断 |
| TEN-07 容量 | 同名身份、幂等键与配额各自隔离，刷新会话和 Chat 共用配额。取消、队列超时与撤权审批不发模型请求。两项 P11D 边界单列核对 |
| TEN-08 旧库与回退 | 合成旧库原地行数、校验值及 Saver 不变，非空接管和重新绑定被拒绝。缺少、错误或未经宿主授权的 Runtime 绑定均被拒绝。历史数据归属和迁移演练记为 `not_run` |

P11D 的离线队头用例验证在线宿主接手空闲槽，离线宿主恢复消费后可以执行原命令。混合派发用例验证在途的无策略 Worker 阻止初次纳管，纳管成功后无策略准入和派发均被拒绝。两项均使用单独的合成容量夹具。

正式本地复验 `r5` 为 8/8 门槛、11/11 原生用例通过，失败、错误、跳过及未运行的矩阵用例均为 0。两项 P11D 容量边界包含在 11 项内。相同快照的 `r6` 单独复验 TEN-06，1/1 通过。`r7` 扩展 TEN-07 的取消、超时及撤销审批控制，1/1 通过。与 `r5` 比较，`r7` 仅修改 `tests/test_p10a_capacity_postgres.py`，138 个应用和迁移文件逐一一致。Python 3.11 和 3.13 的非集成回归各 1,703 通过、521 项由运行过滤器排除。

本地原件在 `artifacts/p10a-tenant-20261109/`。每次原生执行保存 `SOURCE.json`、`RESULT.json`、JUnit 和清理结果。正式复验 `r5` 的源码清单 SHA256 为 `26e95bb044a9d82782dbe49d9509a120b775122bbb71c0a39029da7e9a00bd26`，结果 SHA256 为 `6bd33a8645c429ae830bd0b7188228bc16bda3225dc05c2e5d597ad78ed57050`。早期 `r3` 和 `r4` 原件保留。诊断失败分别来自测试用 RAG 传输入口冲突和测试会话过期，已用独立 RAG 进程与逐项重签会话复验。外部 Provider 调用为 0。

## 复现

从仓库根目录运行。需有已固定的本地镜像和 BGE 文件。Runner 新建隔离 Docker 内网和专用合成卷，记录源码、测试选择、JUnit 与 Gate 证据。退出时停止自建容器并保留证据卷。编号应使用从未执行过的编号。

```powershell
.venv-313/Scripts/python.exe -B scripts/p10a_tenant_admission.py r9
```

## 范围

本轮历史数据范围限于合成旧库的原地兼容、拒绝接管和回退检查。现有数据库继续用原有配置。P10B 的本地备份、恢复与保留见[运维手册](backup-retention.md)。真实身份提供方、生产密钥、跨节点配额、生产灾备和正式 SLA 需要独立验收。
