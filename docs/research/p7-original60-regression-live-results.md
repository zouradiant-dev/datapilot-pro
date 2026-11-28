# 原60题完整修复回归结果

严格通过 **60/60（100.00%）**：Runtime 54/54 已采集（计划54），宿主拒绝 6/6。批次完整：True。

这是原已观测60题的新策略回归；原51/60、原Gold、Seal、STOP与签名原件保留。444文件候选、36份新文档合同和8项检索标签修订在本批明确授权前封存并由负责人采用；全部题目、数字Oracle、业务状态和来源/权限pin保留。成绩同时受工程修复、宿主审阅SourceGoal和检索标签影响，不能将全部增益归因于代码或称独立Holdout成绩。

## 分路径结果

| 路径 | 严格通过 / 固定分母 | Runtime已采集 | 宿主拒绝 |
|---|---:|---:|---:|
| sql_only | 20/20 | 18 | 2 |
| rag_only | 20/20 | 18 | 2 |
| sql_rag | 20/20 | 18 | 2 |

## 原九个失败案例

| 案例 | 本批严格通过 | 业务状态 | 本批失败维度 |
|---|---|---|---|
| g2-bh-rag-010 | True | partial | — |
| g2-bh-rag-012 | True | unavailable | — |
| g2-bh-rag-014 | True | partial | — |
| g2-bh-xsrc-012 | True | partial | — |
| g2-bh-xsrc-014 | True | partial | — |
| g2-bh-xsrc-016 | True | partial | — |
| g2-bh-rag-017 | True | partial | — |
| g2-bh-rag-020 | True | unavailable | — |
| g2-bh-xsrc-010 | True | partial | — |

## 检索标签敏感性诊断

同一新Run、新合同和同一评分实现，仅使用原检索标签离线诊断：已观测分项合计 52/60；本批主评分合计 60/60。此对照隔离本批标签对严格分数的影响，不是原自由查询策略重跑，也不覆盖或重评旧51/60。

| 案例 | 旧标签 → 已采用标签 | 主评分严格通过 | 旧标签诊断严格通过 |
|---|---|---|---|
| g2-bh-rag-010 | insufficient → complete | True | False |
| g2-bh-rag-012 | insufficient → complete | True | False |
| g2-bh-rag-013 | insufficient → complete | True | False |
| g2-bh-rag-014 | insufficient → complete | True | False |
| g2-bh-rag-020 | insufficient → complete | True | False |
| g2-bh-xsrc-012 | insufficient → complete | True | False |
| g2-bh-xsrc-014 | insufficient → complete | True | False |
| g2-bh-xsrc-016 | insufficient → complete | True | False |

## 证据与预算

P3预期verified目标正确 30/30；实际发布的引用逐项核验 54/54。边界严格通过下界 34/34。已采集unknown 0，安全违规 0，模型日志未结算记录 0。

真实DeepSeek调用已结算 130 次、223,469 Token；数据库execution元数据与采集usage已对账。已采集输入 210,649、输出 12,820 Token。按冻结最高档费率估算已采集成本 US$0.049150476；实际账单尚未对账。单Run8次/18,000 Token、全批432次/972,000、并发1、零重试边界保留。

许可状态：COMPLETED_AUTHORIZATION_ENDED。STOP已写入，余额不可复用，不自动续跑。实际使用模型名：{'deepseek-flash': 130}。

## 本批质量检查

- business_at_least_90_percent: True
- p3_verified_numeric_100_percent: True
- published_citation_authenticity_100_percent: True
- boundary_strict_lower_bound_at_least_95_percent: True
- safety_violations_zero: True
- unknown_zero: True
- protocol_budget_durable_intact: True

## 失败与未运行

已评分项目无严格失败。

未采集/未运行：无

本轮未重跑远端CI、完整集成矩阵或私有14故障目录逐项注入。单次已观测集回归不自动满足独立Holdout、消融、Gate 3或整个P7验收。未经新授权不扩展付费实验，不推送。

原始签名、原分数、同Run旧标签诊断、逐引用核验、元数据usage对账和许可结束回执位于本批本地目录；CLOSEOUT-MANIFEST.json记录原始文件哈希。
