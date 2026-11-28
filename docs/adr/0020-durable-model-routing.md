# ADR-020：P11A 模型路由与持久请求身份

日期 2026-11-08。实现基线为候选分支 `4bf49ab`，其 Python 3.11 和 3.13 CI 通过。P6A 的授权检索与引用、P6B 的 verified Report、P6C 的本地单用户入口和 P7 的单模型成本与业务基线已交付。P7 运行与验收证据继续对应各自的冻结版本。[P7 验收](../research/p7-formal60-48k-acceptance.md) · [基线 CI](https://github.com/zouradiant-dev/datapilot-pro/actions/runs/42361273421)

## 实现前审计

现有 `Settings` 一次选定一个模型和端点。`llm/provider.py` 通过同一个 ChatOpenAI SDK 支持 OpenAI-compatible 和 DeepSeek 非思考 Chat Completions。P7 的真实证据来自封存的 DeepSeek Flash。另一个兼容端点即使接受相同 HTTP 请求，也需要独立验证工具调用、JSON 输出和 usage。当前调用是有界的非流式 `ainvoke`。

`Coordinator`、Worker Loop 与 ContextManager 共用 Gateway。Planner 与 L4 Summarizer 需要相应的 JSON 契约，SQL Worker 还需工具调用及终态 JSON，RAG Worker 使用授权的工具和结构化提交。长上下文请求按实际模型视图核对窗口和输出余量。P6B Report 由宿主确定性生成，文档 RAG 和组合规划是其模型边界。P3 的六层 Verifier、ReportScope、MCP 权限、P6C 公共 DTO 和人工审批保持原边界。

`session.fingerprint` 在 Run 注册时固定宿主、业务身份及模型配置。`Journal.model_identity` 以账户和压缩前消息／工具哈希识别逻辑请求。Gateway 先找已提交响应，再准备可丢弃的压缩视图。现有 Journal 原子写入 issued 和父子预留，响应与用量结算同事务提交。官方 Saver 继续使用锁定的 LangGraph 1.2.16、checkpoint 4.3.0 与 PostgresSaver 3.2.0。

## 决策

1. **可信策略。** 仅由宿主进程显式配置 P11A。一个固定 `local` 服务等级，版本化策略和模型能力清单。服务端数据政策、允许的 profile 和地域用于选择，公开 DTO 无路由输入。按配置的任务、能力、上下文、输出、超时和成本上限过滤，再按静态可用性、估算成本和时延择模。同一策略与请求确定性择模。输出继续经原协议和 Pydantic 解析。
2. **Run 身份。** Run manifest 与 Web 宿主策略哈希绑定脱敏路由配置、策略版本和端点哈希。仅记录非秘密端点别名。密钥、真实端点 URL 和客户端句柄留在宿主。已登记 Run 的路由配置变化返回身份错误。相同端点轮换密钥不改变身份。旧配置的 manifest 字节投影和调用键保持兼容。
3. **逻辑请求、路由和 attempt。** 逻辑请求键仍由账户与压缩前规范消息／工具产生。路由以实际派发视图估算和可信任务类型构造请求，记录策略、能力需求、窗口、预算和选中的 profile。用 Run、逻辑键及路由决定计算 `route_decision_id`，再派生唯一 `attempt_id`。持久记录含 provider、model、endpoint_alias、参数／能力哈希和记录哈希。P11A 对一个逻辑请求只允许一个 attempt。
4. **事务及恢复。** 新 Alembic 0010 仅给 `execution.calls` 增加两个可空路由字段。原 runtime 角色继续使用表级 DML 授权。路由写入和原 issued／ticket 同事务；状态、结算、回放仍由原 Journal 管理。已完成响应按原逻辑键和持久路由核验后复用。未知结果保守结算并阻断新请求。历史行保持 NULL，正常检查或恢复无需补填。官方 Saver schema 与序列化器不变。
5. **预算与审计。** 路由先检查本次估算与选中 profile 的窗口、输出和超时。以最高输入／输出单价覆盖既有整 Run Token 上限来校验配置的费用上限。原 Gateway 父子预留与实际结算仍是唯一账本。费用上限为基于配置单价与 Token 上限的准入估算，供应商超用或费率变化按真实账本和对账处理。Trace 单列选择耗时与拒绝类别。

## 部署、回退与验收

在新隔离库执行正常 Alembic 升级。0010 保留审计历史，回退通过停用路由配置恢复旧入口。旧版本继续处理旧 manifest。已有路由 Run 以同版程序与原策略恢复或只读审计。旧运行不自动转换成路由运行。迁移降级需独立保全决策。

首轮验收使用真实 PostgreSQL／MCP 和两套独立 HTTP Mock 端点，验证模型选择、工具协议、权限与预算拒绝、同键响应复用、新进程恢复、配置变更拒绝和未知结果阻断。原默认单模型行为走原回归。备用模型真实 API 另需明确授权。健康探针与自动切换属于 P11B。
