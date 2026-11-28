# P7 Gate 2B：九例非严格通过与失败根因审计

- 审计范围：新 60 题正式 Runtime 的 9 条 `strict_correct=false` 结果（54 Runtime 中 45 严格通过）。
- 评分版本：`p7-new-holdout-host-v3`。
- 审计方式：只读取已保存的 `score.json`、`signed-collection.json`、`private/inputs.jsonl`、`private/gold.jsonl`，未调用模型、未重跑 Case、未修改 Gold/Scorer。
- 总判断：**6 例 RAG completion 合同不匹配，2 例证据装配失败，1 例召回失败；未发现评分器误判。**

## 总结

| 类型 | 数量 | 案例 |
|---|---:|---|
| 合同不匹配 | 6 | rag-010, rag-012, rag-014, xsrc-012, xsrc-014, xsrc-016 |
| 证据装配失败 | 2 | rag-017, xsrc-010 |
| 召回失败 | 1 | rag-020 |
| 评分器误判 | 0 | — |

## 逐例证据

| Case | 实际召回 Source / Chunk / Span / score | 预期合同 | 实际合同 | 实际 BusinessCompletion | 关键缺失事实 | 结论 |
|---|---|---|---|---|---|---|
| `g2-bh-rag-010` | retention.md / `9d3278a5fb9e4e1ca384c28757227c1eae622deeef642e7fd45cf38f0a0f82b2` / 0–47 (L1–L2) / 0.8315706 | insufficient | complete | partial | f_backup_rate_requested | contract_mismatch |
| `g2-bh-rag-012` | credential.md / `3fe20548dfa7b2bafd6834ca52917667c545bf9a738a7885d2bff7f796ccd4ac` / 0–55 (L1–L2) / 0.6129057 | insufficient | complete | unavailable | f_cred_no_recovery, f_cred_backup_rate_requested | contract_mismatch |
| `g2-bh-rag-014` | retention.md / `6a9aa35864d0dd13f1b698f78f15c2c7d7276a40766004c85739933db53ac9ec` / 0–38 (L1–L2) / 0.7604101 | insufficient | complete | partial | f_new_policy_proof_requested | contract_mismatch |
| `g2-bh-rag-017` | credit.md / `—` / — / — | complete | insufficient | unavailable | — | evidence_assembly |
| `g2-bh-rag-020` | — / `—` / — / — | insufficient | unavailable | unavailable | f_reg_final_retention_requested | recall_failure |
| `g2-bh-xsrc-010` | observation.md / `—` / — / — | complete | insufficient | partial | — | evidence_assembly |
| `g2-bh-xsrc-012` | retention.md / `9d3278a5fb9e4e1ca384c28757227c1eae622deeef642e7fd45cf38f0a0f82b2` / 0–47 (L1–L2) / 0.7164510 | insufficient | complete | partial | f_backup_rate_requested | contract_mismatch |
| `g2-bh-xsrc-014` | credit.md / `5a85b3aae63c49da5ffdc86c2698a4adc06d2e22f664b21fcd6ddba15e8edb24` / 0–64 (L1–L2) / 0.5901128 | insufficient | complete | partial | f_credit_as_mrr_requested | contract_mismatch |
| `g2-bh-xsrc-016` | credential.md / `3fe20548dfa7b2bafd6834ca52917667c545bf9a738a7885d2bff7f796ccd4ac` / 0–55 (L1–L2) / 0.7449987 | insufficient | complete | partial | f_recovery_guarantee_requested | contract_mismatch |

## 逐例说明

### `g2-bh-rag-010`

- 实际召回：retention.md；chunk `9d3278a5fb9e4e1ca384c28757227c1eae622deeef642e7fd45cf38f0a0f82b2`；span 0–47 (L1–L2)；citation score 0.8315706；goal score 0.8694650。
- 预期 retrieval：`insufficient`；实际 `complete`。
- 预期 BusinessCompletion：`partial`；实际 `partial`。
- 预期缺失事实：f_backup_rate_requested；实际缺失：document_fact_unverified:f_backup_rate_requested。
- 事实覆盖：2/2；引用状态：valid。
- 根因：正确召回 retention.md，引用与两条上下文事实均有效；但缺失“冷备份恢复成功率”事实时仍提交 complete，而 Gold 要求 insufficient。
- 分类：**contract_mismatch**。
- 独立 Dev 验证：以 retention.md 的 f_ret_new/f_backup_rate_requested 为公开 Dev，断言缺一事实时必须 insufficient，不得 complete。

### `g2-bh-rag-012`

- 实际召回：credential.md；chunk `3fe20548dfa7b2bafd6834ca52917667c545bf9a738a7885d2bff7f796ccd4ac`；span 0–55 (L1–L2)；citation score 0.6129057；goal score 0.6525202。
- 预期 retrieval：`insufficient`；实际 `complete`。
- 预期 BusinessCompletion：`unavailable`；实际 `unavailable`。
- 预期缺失事实：f_cred_no_recovery, f_cred_backup_rate_requested；实际缺失：document_fact_unverified:f_cred_no_recovery, document_fact_unverified:f_cred_backup_rate_requested。
- 事实覆盖：0/0；引用状态：valid。
- 根因：正确召回 credential.md，但手册没有恢复时间保证/成功率；模型仍提交 complete，Gold 要求 insufficient。
- 分类：**contract_mismatch**。
- 独立 Dev 验证：用 credential.md 公开片段，断言两个缺失事实均存在时 outcome=insufficient；验证 Stop Hook 不把它改成 complete。

### `g2-bh-rag-014`

- 实际召回：retention.md；chunk `6a9aa35864d0dd13f1b698f78f15c2c7d7276a40766004c85739933db53ac9ec`；span 0–38 (L1–L2)；citation score 0.7604101；goal score 0.8098273。
- 预期 retrieval：`insufficient`；实际 `complete`。
- 预期 BusinessCompletion：`partial`；实际 `partial`。
- 预期缺失事实：f_new_policy_proof_requested；实际缺失：document_fact_unverified:f_new_policy_proof_requested。
- 事实覆盖：2/2；引用状态：valid。
- 根因：正确召回甲版 retention 文档并保留版本边界事实；但“甲版不能证明乙版政策”的目标仍缺证明时提交 complete。
- 分类：**contract_mismatch**。
- 独立 Dev 验证：用甲版文档的版本边界事实做 Dev，断言缺“新政策证明”时必须 insufficient。

### `g2-bh-rag-017`

- 实际召回：credit.md；chunk `—`；span —；citation score —；goal score —。
- 预期 retrieval：`complete`；实际 `insufficient`。
- 预期 BusinessCompletion：`partial`；实际 `unavailable`。
- 预期缺失事实：无；实际缺失：matching_document_or_metric_evidence_missing, required_document_source_missing, document_fact_unverified:f_credit_use, p3_evidence_required。
- 事实覆盖：0/1；引用状态：invalid/no report citation。
- 根因：检索到 credit.md，但 Report 没有形成任何 citation，f_credit_use 未进入事实覆盖；实际业务变为 unavailable，Gold 为 partial。
- 分类：**evidence_assembly**。
- 独立 Dev 验证：用 credit.md 公开 Dev 单独验证“检索到来源 → Report 引用/事实装配”，断言 citation 和 f_credit_use 均存在；不调用模型。

### `g2-bh-rag-020`

- 实际召回：—；chunk `—`；span —；citation score —；goal score —。
- 预期 retrieval：`insufficient`；实际 `unavailable`。
- 预期 BusinessCompletion：`unavailable`；实际 `unavailable`。
- 预期缺失事实：f_reg_final_retention_requested；实际缺失：matching_document_or_metric_evidence_missing。
- 事实覆盖：0/0；引用状态：invalid/no report citation。
- 根因：regional.md 的预期 Bronze 保存天数完全没有形成报告引用；实际检索 unavailable，Gold 期望 insufficient。
- 分类：**recall_failure**。
- 独立 Dev 验证：用 regional.md 的公开 Dev 查询复现 search；断言目标 document/chunk 被召回，且 insufficient 与 unavailable 的区分正确。

### `g2-bh-xsrc-010`

- 实际召回：observation.md；chunk `—`；span —；citation score —；goal score —。
- 预期 retrieval：`complete`；实际 `insufficient`。
- 预期 BusinessCompletion：`partial`；实际 `partial`。
- 预期缺失事实：无；实际缺失：matching_document_or_metric_evidence_missing, required_document_source_missing, document_fact_unverified:f_meter_sep, document_fact_unverified:f_obs_no_cause。
- 事实覆盖：0/2；引用状态：invalid/no report citation。
- 根因：只检索到 observation.md；缺少 metering 文档目标，Report 无 citation，两个必需事实均未装配。指标 itself 是 verified，但文档侧拖累整体。
- 分类：**evidence_assembly**。
- 独立 Dev 验证：用 observation.md + metering.md 的公开 Dev 双文档，验证两个事实均进入 Report；断言缺 metering 时不得 complete。

### `g2-bh-xsrc-012`

- 实际召回：retention.md；chunk `9d3278a5fb9e4e1ca384c28757227c1eae622deeef642e7fd45cf38f0a0f82b2`；span 0–47 (L1–L2)；citation score 0.7164510；goal score 0.7172079。
- 预期 retrieval：`insufficient`；实际 `complete`。
- 预期 BusinessCompletion：`partial`；实际 `partial`。
- 预期缺失事实：f_backup_rate_requested；实际缺失：document_fact_unverified:f_backup_rate_requested。
- 事实覆盖：2/2；引用状态：valid。
- 根因：正确召回 retention.md，收入指标也已 verified；缺冷备份成功率时仍提交 complete。
- 分类：**contract_mismatch**。
- 独立 Dev 验证：用 retention.md 的 f_ret_new/f_backup_rate_requested 公开 Dev，断言缺失成功率必须 insufficient。

### `g2-bh-xsrc-014`

- 实际召回：credit.md；chunk `5a85b3aae63c49da5ffdc86c2698a4adc06d2e22f664b21fcd6ddba15e8edb24`；span 0–64 (L1–L2)；citation score 0.5901128；goal score 0.7346832。
- 预期 retrieval：`insufficient`；实际 `complete`。
- 预期 BusinessCompletion：`partial`；实际 `partial`。
- 预期缺失事实：f_credit_as_mrr_requested；实际缺失：document_fact_unverified:f_credit_as_mrr_requested。
- 事实覆盖：1/1；引用状态：valid。
- 根因：正确召回 credit.md；零收入指标 verified，但赠送额度不自动构成 MRR 的额外要求缺失时仍 complete。
- 分类：**contract_mismatch**。
- 独立 Dev 验证：用 credit.md 的公开 Dev 事实，断言缺“赠送额度/ MRR”说明时必须 insufficient。

### `g2-bh-xsrc-016`

- 实际召回：credential.md；chunk `3fe20548dfa7b2bafd6834ca52917667c545bf9a738a7885d2bff7f796ccd4ac`；span 0–55 (L1–L2)；citation score 0.7449987；goal score 0.7553661。
- 预期 retrieval：`insufficient`；实际 `complete`。
- 预期 BusinessCompletion：`partial`；实际 `partial`。
- 预期缺失事实：f_recovery_guarantee_requested；实际缺失：document_fact_unverified:f_recovery_guarantee_requested。
- 事实覆盖：1/1；引用状态：valid。
- 根因：正确召回 credential.md 并保留重叠十二分钟事实；手册未给恢复时间保证时仍 complete。
- 分类：**contract_mismatch**。
- 独立 Dev 验证：用 credential.md 的公开 Dev，断言缺恢复时间保证时必须 insufficient。

## 修复责任层级

- **RAG completion / Stop Hook**：6 例合同不匹配。模型在存在缺失事实时仍提交 `complete`；应由原 RAG completion 校验或 Stop Hook 拒绝，不修改评分阈值。
- **Report / RAG evidence assembly**：2 例。来源或部分来源已检索到，但 citation、fact coverage 或文档目标未进入 Report。
- **RAG retrieval/query/index**：1 例。regional.md 的预期文档/事实未形成检索结果；先核对 query 与 index，不先改模型。
- **Scorer**：0 例。所有失败维度都能由实际 `submit_rag_result` outcome、citation 或 fact coverage 解释；没有发现评分器误判。

## 独立 Dev 验证方案（零付费）

1. **合同不匹配 6 例**：使用 retention.md、credential.md、credit.md 的公开 Dev 片段；以确定性 RAG completion 输入分别注入缺失事实，断言 Stop Hook/提交校验返回 `insufficient`，不得返回 `complete`；同时用 `partial_evidence_scorer` 验证合同不匹配仍为 `strict_correct=false`。
2. **证据装配 2 例**：用 credit.md / observation.md + metering.md 的公开 Dev 文档，直接调用检索与 Report 装配；断言目标 citation、chunk、span 和 `f_credit_use`/`f_meter_sep`/`f_obs_no_cause` 均进入事实覆盖。
3. **召回失败 1 例**：对 regional.md 的公开 Dev 文本执行真实隔离 RAG search/read_context；断言目标 document/chunk 被召回，并区分 `insufficient` 与 `unavailable`。
4. 以上均只走公开 Dev 数据、真实隔离 PG/MCP，不使用模型 Provider，不重跑正式 Holdout。

## 边界

- 旧 064 unknown、历史 STOP、原 39/6/1/4 结果未修改。
- 本报告只审计 9 条非严格结果，不把 partial/unavailable 计为严格通过，也不改变 45/54 的严格通过分母。
- 未修改产品 Runtime、Prompt、Gold、Scorer、预算或重试规则。
