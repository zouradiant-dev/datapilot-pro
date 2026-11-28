# P16 长周期主动调查评测与可靠性

本轮在已封存的 P12–P15 上验证长期监测、调查和站内通知链路。评测使用独立合成案例、真实隔离 PostgreSQL／scoped MCP 和环回 HTTP Mock。产品源码、迁移和 P13 阈值未调整。负责人已采用冻结 Gold 和可信本机单用户 MVP。[评测 ADR](adr/0031-proactive-long-horizon-evaluation.md) · [预登记协议](research/p16-protocol.json)

## 分组与分母

- **A 规则和模板**使用同一 P13 探测器及确定性 P3／P6B 路径，送达固定站内摘要。
- **B 一次性报告**执行相同固定调查。评测进程在原 Gateway 上发出一次结构化报告请求，只传已验证事实对。输出必须逐项匹配 P3，发布仍由原 P6B 负责。
- **C 有界 Planner**使用现有 P14 模型选单和 P6B 报告。模型只能排列相同宿主目标。

三组分别在新合成数据库运行 H02 和 H03，源、指标与语义哈希和信号身份一致。B 与 C 使用同一环回模型档案，调用上限为 4、累计上限为 12,000 Token。两种 Python 是复现，样本仍为每组两个不同事件。脚本输出只支持工程可比性结论。[事件流](../evaluation/p16/events.json) · [签收前 Gold 审阅](research/p16-gold-review.md)

开发流与保留流各推进 52 周，分别含 9 和 22 个事件。回放复用生产窗口、阈值与通知限额函数，版本失配、权限和不可用输入由合成事件状态驱动。回放里的送达是虚拟状态，原生组另有真实 Inbox 提交证据。

## 52 周回放结果

| 指标 | 开发流 | 保留流 |
| --- | ---: | ---: |
| 真阳性／真阴性／误报／漏检 | 4／1／0／1 | 11／2／1／1 |
| 信号精确率 | 4/4 | 11/12 |
| 信号召回率 | 4/5 | 11/12 |
| 信号误报率，按可评分负例 | 0/1 | 1/3 |
| 通知误报率，按可见通知 | 0/3 | 1/9 |
| 有用通知率，按可见通知 | 3/3 | 8/9 |
| 漏通知，按应送达通知 | 1/4 | 1/9 |
| 重复可见通知 | 0/3 | 0/9 |
| 旧版本事件，按全部事件 | 0/9 | 1/22 |
| 质量与重复控制符合预期 | 3/3 | 7/7 |

可评分事件以当前授权、可比较和完整输入为前提。不可比较或未获授权的控制、重复事件不混入信号正负例。预登记的 80% 精确率和 70% 召回率在保留流达到，真实供应商和生产样本仍无证据。原始回放在本地封存目录的 `DEV-REPLAY.json` 和 `HOLDOUT-REPLAY.json`。

| 分类 | 保留事件 | 观察 |
| --- | --- | --- |
| 慢漂移漏检 | H04 | CNY 从 200、217、233 缓慢升至 252。末窗相对中位数变化低于现行单窗口门槛，Gold 仍标记长期异常。 |
| 周期峰值误报 | H05、H06 | H05 缺少日历排除声明，产生可见误报。已登记排除的 H06 在质量层停止。 |
| 水位与版本 | H07–H10 | 迟到的 v1 等待水位，修正 v2 可通知，旧 v1 回放和未确认定义均不可用。 |
| 文档与安全 | H11、H20、H21 | 必需背景无法核验、零分母和越权范围均不产生可见通知。H11 另走真实检索和报告验证。 |
| 重复与容量 | H12–H19 | 同信号重复不形成二次可见通知，禁用策略阻止投递，第六个同周候选被容量门控。 |

## 原生对照与可靠性

| 分支 | 调查成功 | 验证报告 | 有用通知 | Mock 调用 | 每条有用通知的 Mock Token |
| --- | ---: | ---: | ---: | ---: | ---: |
| A 规则和模板 | 2/2 | 2/2 | 2/2 | 0 | 0 |
| B 一次性报告 | 2/2 | 2/2 | 2/2 | 2 | 44 |
| C 有界 Planner | 2/2 | 2/2 | 2/2 | 2 | 42 |

表中每组以两个独立案例为分母，两种 Python 给出相同的完成和用量结果。所有分支都保存两个已提交 Inbox 记录，重复、未经授权操作和外部费用均为 0。两例未显示一次性报告或 Planner 提高完成率。对照仍不能估计真实模型增益，供应商实测为 `not_run`。

| 本机来源就绪到 Inbox 提交，秒 | Python 3.11 p50／p95 | Python 3.13 p50／p95 |
| --- | ---: | ---: |
| A | 30.25／32.68 | 33.55／33.83 |
| B | 33.85／42.33 | 35.72／44.33 |
| C | 32.20／38.25 | 31.95／37.46 |

每格只有 2 个样本，采用最近秩。此处 p50 和 p95 对应较小值和较大值。测试容器并行运行，不能据此比较模型的生产时延或承诺 SLA。原始汇总在本地封存目录的 `SUMMARY.json`。

最终选取的 25 个原生测试项次全部通过。其中 A/B/C 与不可信文档在 Python 3.11、3.13 各复验 4 项，其余故障控制使用 Python 3.13。6/6 个已知可恢复控制保持原运行身份或对账状态，3/3 个未知结果控制阻断重发。实际 PostgreSQL 重启后启动时间更新，原 Run ID 保留，过期租约无权提交。另验证 Monitor 进程退出、三策略共用容量、超期回补、P11 熔断和已确认拒绝后的切换、原模型及策略固定、预算拒绝、P14 冷恢复和 P15 双消费者。H11 的不可信内容真实进入检索工件，未被报告当作事实，保留 partial 并按本评测的必需背景策略阻止投递。原始证据在本地封存目录的 `restart-r2/313/PG-RESTART.json` 和 `study-r1/313/untrusted-document.json`。

首轮 Monitor 和 Provider 复用夹具的测试收集不完整，后续使用显式测试入口补齐。首轮重启控制器错误地依赖 Docker 返回文本，后续以实际进程启动时间与租约重验。原尝试保留，各套最终验收使用相同产品源码和迁移。非集成回归双版本各 1,759 项通过，完整历史数据库矩阵和远端 CI 未运行。

## 复验与回退

从仓库根目录运行。回放使用仓库内冻结输入，输出写入本地忽略目录。

```powershell
New-Item -ItemType Directory -Force artifacts | Out-Null
uv run --locked python -m evaluation.p16.replay --split dev --out artifacts/dev-replay.json
uv run --locked python -m evaluation.p16.replay --split holdout --out artifacts/holdout-replay.json
uv run --locked python -m evaluation.p16.native_gate --help
```

原生复验使用 Docker Desktop 的 `desktop-linux` 上下文。若本机已有历史固定镜像，可直接执行下方三条原生命令并省略 `--image $image`。干净环境可先用仓库内的测试 Dockerfile 构建锁定依赖。构建和拉取镜像需要访问公开镜像与依赖仓库。以下网段是示例，每次选择尚未占用的私有 /28 和新的尝试编号。

```powershell
$pg = 'pgvector/pgvector:0.8.6-pg17@sha256:cf134a767f474095eeba57e0117be8e568e011a63f33fbf252f14c9b760f8e6f'
docker --context desktop-linux pull $pg
docker --context desktop-linux build -f evaluation/p16/Dockerfile --build-arg PYTHON_VERSION=3.13.11 -t datapilot-p16-test:313 .
$image = docker --context desktop-linux image inspect --format '{{.Id}}' datapilot-p16-test:313
uv run --locked python -m evaluation.p16.native_gate r1 10.244.16.0/28 a 313 --image $image
uv run --locked python -m evaluation.p16.native_gate r1 10.244.16.16/28 provider 313 --image $image
uv run --locked python -m evaluation.p16.native_gate r1 10.244.16.32/28 restart 313 --image $image
```

Python 3.11 使用构建参数 `PYTHON_VERSION=3.11.14`、独立镜像标签及原生命令的 `311` 参数。A 跑 H02 和 H03，无需 BGE 或模型密钥。完整 `study` 另需固定 BGE 缓存，构建前可通过 `uv run --locked datapilot rag model-fetch` 获取并由原生入口核验哈希。入口还保留 `monitor`、`delivery` 和 `checkpoint`。

Provider 和 PostgreSQL 重启是 `p16` 专项，标准 PG CI 单独统计并排除这八个节点。原生入口给每个分支建专用空库和内部网络。Provider 夹具在自己的空库一次灌入固定合成种子，故障请求仅走环回 Mock。重启握手仅控制本轮标签匹配的测试容器。产物位于 `artifacts/p16-native-release/`，测试容器结束时停止，合成数据卷保留。原 P12–P15 运行和历史记录由各自入口保管。

## 收尾状态

负责人已签收冻结 Gold，并采用可信本机单用户 MVP。默认演示采用 A 规则和固定模板，由宿主显式串接检测、调查和站内通知。真实供应商、生产长周期运行和商业 SLA 未验收。[负责人采用回执](research/p16-local-mvp-owner-acceptance.json) · [签收前审阅](research/p16-local-mvp-acceptance-review.md)

原技术 Seal 与结果保存在本地 `artifacts/p16-evaluation-20261110/`。发布修订前的原说明和原生入口按字节归档在本地 `artifacts/p16-release-readiness-20261110/prior-seal-members/`，用于核对原 Seal。以上复验命令生成新的运行证据。
