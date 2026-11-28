# ADR-027 P12 持久监测控制面

2026-11-10。本地单用户原型。P11 本地封存 SHA256 为 `6c936f34cd20eca9551b1f073619ef297f6c70d9cbe60550ea7eb0339afc388b`。审计基线为 `p7-engineering-candidate-v1` 上的 `4bf49ab` 和既有未提交工作。真实供应商及生产 SLA 分开留在原状态。[P11 封存](../../artifacts/p11d-capacity-20261109/LOCAL-CLOSEOUT-SEAL.json)

| 已实现 | 待做或冲突 | 拟改文件与 Gate |
| --- | --- | --- |
| P5B 的 Journal、账本、官方 PG Saver 持久化业务执行 | 监测状态不可冒充业务 Run 或业务完成。P12 回调只提交本库元数据 | 新增 Alembic 0016。原 execution 与 Saver 不变。恢复用例验证无 Agent Run 和外部效果。[P5B 恢复](../recovery.md) |
| P6C 的 API、会话、受信 owner 和 Outbox 管理 Reactive 任务 | Web 角色没有监测元数据权限。首版采用本机可信 CLI，保持 HTTP 产品入口不变 | 新增 monitoring CLI、DTO 边界和说明。CLI 不接受任意事件内容、业务数据引用或模型参数。[P6C API](../api-v1.md) |
| P11 已管理业务排队和 Gateway 预算 | 监测占用需要自身有界。业务调用数在本阶段固定为 0 | 新增库内容量与积压限额，测试满载和收回槽位。业务配额与路由继续归 P11。[P11D 策略](0024-local-service-policy.md) |

## 状态与权威

`MonitorPolicy` 使用稳定标识、递增版本、启停、可选 UTC 固定周期及有限补跑数。版本行追加保存，当前指针和调度游标可更新。一次受审阅的本地 CLI 创建或更新指定版本。禁用或新版本使旧版本待处理及在途任务终态化。无监测业务范围、指标或通知契约进入 P12。

`TriggerEvent` 为手动合成事件或数据库 UTC 时槽。唯一键为 `(policy_id, policy_version, kind, trigger_key)`。触发及其 `MonitorRun` 在同一事务创建，两者共用随机标识。数据库时钟决定调度、过期和租约，客户端时钟只影响何时唤醒。周期使用 UTC 固定间隔。每策略只补最近若干时槽，更旧时槽通过游标一次跳过并计数。积压满时保留仍可补的游标，待槽位释放后由下一次唤醒重试。

监测 Run 从 `queued` 进入 `leased`，只在同一租约内进入 `completed`。过期租约允许重新领取并递增 fencing 世代，同时换发随机令牌。截止或领取次数耗尽进入 `dead_letter`。操作者取消、策略失效或全局停止将活动 Run 置为 `cancelled`。所有终态保留。死信供人工检查，后续可显式创建新合成事件。

## 权限和事务边界

- 现有初始化为 `datapilot_owner` 创建独立 `monitoring` schema。0016 由原 Alembic 所有者建立表和限定 `search_path` 的 SQL 例程。显式运维初始化创建独立的 `datapilot_monitor_operator` 和 `datapilot_monitor_worker`，角色仅获得各自例程的执行权。表和例程对 PUBLIC 关闭。监测角色不接入业务表、P6C、P5B 或 Saver。
- 每个变更例程在当前事务内先锁同一监测控制行，再读取数据库时间。控制行缺失时拒绝变更，只读状态显示停止。创建策略、调度、积压判定、去重及领取由此串行化。例程返回后事务结束，进程执行期间不持有行锁。领取同时验证当前版本、全局开关、等待期限和活跃槽位。
- 完成条件同时检查 Run、当前策略、状态、租约有效期、fencing 世代和随机令牌。全局停止、取消及版本更新与完成使用同一锁。停止同时取消旧活动任务，重新启用从新时槽开始。过期接管仅重做无外部效果的 P12 监测元数据步骤。
- 原型上限为 32 个策略、16 个未终态 Run、2 个有效租约、每 Run 3 次领取、15 秒租约和 15 分钟 Run 截止。每策略补跑上限为 8。CLI 提供单次 tick 和单次 worker 唤醒，PostgreSQL 持久保存全部权威状态。

Gate 使用真实 PostgreSQL 验证重复触发、并发领取、进程退出、过期接管、迟到拒绝、时钟偏差、补跑上限、取消、策略版本、全局停止、容量与数据库权限。验收止于本地监测元数据。
