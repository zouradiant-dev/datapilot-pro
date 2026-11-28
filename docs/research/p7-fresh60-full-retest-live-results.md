# 新60题完整重测

本批于 2026-11-06T20:38:26.119843+08:00 结束，单批许可已关闭。候选447；原题、Gold、来源pin、评分规则和阈值保留。

实际质量Gate：**未通过**；完整批次：False。结论直接取本批签名收口Gate。
严格正确 51/60；Runtime 45/46 已观测，计划 54；真实宿主拒绝 6/6，计划 6。

| 核验项 | 实际结果 |
|---|---|
| 边界严格正确 | 28/37 |
| verified数值正确／计划 | 27/32 |
| unavailable目标正确／计划 | 6/9 |
| 发布引文真实且授权 | 29/29 |

工程／完整性失败 1，普通业务错误 0；未创建Runtime 8，已创建但缺失签名 0。具体case与实际错误码见JSON，不以评分通用标签替代运行根因。

停止题 g3-h60-xsrc-010：BUDGET_EXCEEDED。原视图父预算预留超 364；六份不同来源无重复预览可共享，JSON压紧后仍超 212。两项必需来源均命中、数字目标正确；后续模型调用未发出，文档完成提交被预算阻断。详见[停止原因审计](D:/桌面/llm-learning/datapilot-pro/artifacts/p7/fresh60-full-retest-live-20261106-v1/stop-cause.json)。

宿主实际退出码为 1；sentinel投影路径是否触发：True，事件 1、文档视图引用 1。未触发时如实记录，不补造失败或额外尝试。

首题投影实际节省 654 bytes；本次原视图预算预留预计 18267，投影后 17613/18,000。后向引用严格JSON展开与原反馈一致，完整工件、AI/Tool配对及来源保留。详见[首题因果审计](D:/桌面/llm-learning/datapilot-pro/artifacts/p7/fresh60-full-retest-live-20261106-v1/sentinel-causal-audit.json)。

本轮usage完整且已独立对账：True。模型调用 104，usage {"input_tokens": 179402, "output_tokens": 10534, "total_tokens": 189936, "cache_read_tokens": 88320}。缺失usage保持null，已知结算量单列JSON，不计为零；实际账单状态：NOT_RECONCILED。费用估计与本批采用费率见JSON。

此前24/54 Runtime已观测、30未运行，旧批次因工程预算保护停止。本轮按完整重测单列；业务Gold与评分规则没有根据旧观测修改。旧342项、新准入1045项及旧24条元数据哈希复核一致，历史usage未混入本批。

本收口仅离线核验并新增报告，没有调用Provider、Runtime或数据库，没有修改准备报告、AGENTS、current-status、旧记录或已封存审阅成员。开发者合成、8个共享来源簇，不声称第三方盲审或首次未观测评测。

完整逐项Gate、失败分组、usage、成本与封存身份见同名JSON及本批CLOSEOUT-MANIFEST.json。
