# P11D 本地服务等级策略

本阶段在已有 FastAPI、PostgreSQL outbox、Durable Runtime 和父子 BudgetLedger 上验证本地服务分级。等级来自可信宿主配置。Basic、Pro、Enterprise 可作为测试配置中的标签。合同型 SLA、计费、生产多租户身份与 RLS、生产灾备、公网安全和跨节点公平治理均未交付。[SLO 与测量口径](slo-sla-policy.md)

## 宿主配置

在受保护的本地 Web host JSON 中设置可选的 `service_policy`。省略时沿用原 Web 行为。配置使用独立策略版本，等级和授权的 profile ID 来自受信任的服务端注册表。

| 字段 | 作用 |
| --- | --- |
| `version`、`default_tier`、`tiers` | 版本化定义和无明确映射时的默认等级。未知字段、类型不符和无效范围在加载时拒绝 |
| `owner_tiers` | 可信本地 owner 到已定义等级的映射。用浏览器切换会话、传入请求头或提交同名字段均不能改变映射 |
| `global_active`、`global_pending` | 本地共享容量域内同时运行和等待的上限，复用原 outbox |
| `max_active`、`max_pending`、`queue_timeout_seconds` | owner 在其等级内的活跃、等待及排队时限。原 Web Worker 和单任务预算限制继续生效 |
| `priority`、`aging_seconds` | 配置基础优先级及老化周期。较早等待的低优先级任务可以获得调度机会 |
| `max_model_calls`、`max_total_tokens` | 可选上限，与原父子账本现有限额取更严者 |
| `max_model_latency_ms`、`max_cost_microusd` | 可选模型派发时限与保守费用准入上限。成本以百万分之一美元为单位，来自已审阅的路由价格元数据。无定价注册表的旧 Live 路径拒绝启用费用上限 |
| `allowed_profiles`、`required_capabilities` | 从原获批 profile 集合取交集，可要求工具调用、JSON 或 usage 能力。原业务用途、地域和实际任务能力约束继续优先 |
| `allow_failover`、`allow_degradation`、`cache_mode` | 收窄原已授权的 P11B 切换与 P11C 降级、缓存范围。缓存模式可为 `off`、`wording_exact`、`structure_exact` |

本地测试可使用不同的宿主 owner 映射等级。owner 来自宿主配置与原会话边界，组织级容量以共享本地容量域模拟。浏览器、Prompt、模型计划、工具和缓存中的等级声明均无授权效力。原 Dataset、Corpus、出站数据和 P3 Evidence 校验继续执行。[策略契约](../src/datapilot/web/service_policy.py) · [P11C 证据和缓存边界](semantic-cache.md)

以下片段用于单 Worker 环回 Mock 演示。两个测试宿主共用同一隔离 PostgreSQL 和同一份 `service_policy`。每个宿主仍配置自己的可信 owner、密钥和私有目录。

```json
{
  "service_observation_context": "local_mock",
  "service_policy": {
    "version": "local-replay-v1",
    "default_tier": "basic",
    "owner_tiers": {"test-pro": "pro"},
    "global_active": 1,
    "global_pending": 2,
    "aging_seconds": 1,
    "tiers": {
      "basic": {"priority": 0, "max_active": 1, "max_pending": 1, "queue_timeout_seconds": 30},
      "pro": {"priority": 2, "max_active": 1, "max_pending": 2, "queue_timeout_seconds": 30}
    }
  }
}
```

先在隔离库显式运行 `datapilot migrate` 应用 0014。配置重载需由可信宿主完成。旧策略 Run 继续受原绑定约束，切换示例等级会影响新任务的准入。

## 路由、恢复和容量边界

等级不能引入新的 profile、放宽成本或时限、开启宿主未授权的降级，或切换到另一种宿主缓存模式。旧路由注册表没有启用安全切换时，等级也无法开启它。已启用健康熔断的宿主可将禁用切换的等级限制到一个获批 profile，以保留健康判断和签名拒绝链。

任务准入和恢复使用受信的版本和策略绑定。已锁定的外部调用继续受原 Journal 身份、确认结果和未知调用守卫约束。变更或降级后的策略与已绑定任务不一致时，恢复按现有规则拒绝。排队时限与调用时限分别处理。等级优先级只用于 Web outbox 的本地容量调度。

等级身份保存在宿主 outbox 绑定中。原 P11A 路由请求的固定 local 标签和已提交调用身份保留，现有路由通过收窄后的 profile 和预算工作。队列老化按等待时间增加分数，排队时限需要覆盖配置的优先级差与老化步长，才能在本地可用容量下观察到低优先级越过后到的高优先级任务。

启用容量域后，准入和派发须使用该域的可信策略。消费方通过 PG 会话租约登记，其他宿主的离线队头退出候选排序。首次纳管遇到在途的无策略 Worker 会拒绝启用。部署时先排除早于该守卫的进程。独立租户单元各自使用同一套容量规则。[容量边界与复验](tenant-isolation.md)

应用内等待排序和容量上限用于受控负载验证。操作系统 QoS、跨节点分布式公平性和公网多租户容量保障标为 `not_implemented`。实际观测、样本量和前置条件见阶段评测。[评测范围](llm-gateway-evaluation.md)
