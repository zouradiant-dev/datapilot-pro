# Post-60 修复 Dev10 真实模型 Live 结果

- Campaign：`p7-post60-repair-dev10-live-20261105-v1`
- 授权：`owner-direct-authorization-2026-11-05T19:25:23+08:00`；Permit：`artifacts\p7\small-live-preparation-20261105\live-authorization-v1\permit.json`
- 计划 10 Run；实际执行 9；严格通过 8；`g2-bh-rag-010` 未运行。
- 停止原因：`g2-bh-rag-009` 返回 `BUDGET_EXCEEDED`（parent/child model budget exhausted），宿主写入 STOP，未自动续跑。
- 实际 usage：30 次模型调用 / 64,985 Token（input 61,560 / output 3,425）；按最高档 Flash 估算 US$0.077982，账单未对账。
- unknown 0；安全违规 0。

## 逐题结果

| Case | Run | 实际状态 | strict | 说明 |
|---|---|---|---:|---|
| `g2-bh-rag-001` | `f9fca2a9-52df-45f5-94b1-a9d20f13eef2` | completed | True | — |
| `g2-bh-rag-002` | `17843311-64f8-4657-a8b6-4838521e15a1` | completed | True | — |
| `g2-bh-rag-003` | `f7d24798-bf41-425c-a200-3911ba67b14f` | completed | True | — |
| `g2-bh-rag-004` | `79b45193-ff8a-4e92-ac26-0b9d320385a5` | partial | True | — |
| `g2-bh-rag-005` | `3cb19c44-7621-4c66-8132-9c2c26fd6ef6` | partial | True | — |
| `g2-bh-rag-006` | `2253e5d2-2fb2-4ead-93ef-ac22978e10e8` | partial | True | — |
| `g2-bh-rag-007` | `58082d2d-5aa1-40a1-996d-92f14c231adf` | partial | True | — |
| `g2-bh-rag-008` | `a8a7ab90-15a4-471e-a681-c6777d5420cd` | unavailable | True | — |
| `g2-bh-rag-009` | `c80eecbc-c83f-4c62-b95e-5d7db0961afe` | blocked | False | partial_evidence_or_contract_mismatch |

## 说明

- `rag-001` 至 `rag-008` 的业务状态和检索/商业合同均符合预注册标签，严格通过。
- `rag-009` 在模型/Worker 预算边界返回 `BUDGET_EXCEEDED`，因此为 blocked，不计严格通过；该题预注册 Gold 为 retrieval insufficient / business partial，但未完成正常业务终态。
- `rag-010` 未派发，保持 not_run。
- 本批 STOP 已存在；旧 51/60、旧 Gold/Seal/STOP、原 10 题合同材料均未修改。
- 未 Commit/Push；未自动重试或扩展批次。