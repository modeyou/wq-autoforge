---
name: daily-commander
description: 每天北京时间 21:00 接管 Autoforge 研究诊断，处理配额、运行状态、Genius 差距和停滞路线，保存日报。
---

# 日常指挥

1. 调用 `autoforge_overview` 与 `autoforge_daily_brief`。使用 NY 日预算，按北京时间标记报告日期。Genius 缓存缺失时记录缺失；确需更新才调用 `autoforge_genius_rank(refresh=true)`。
2. 对照 SQLite 中的 run、batch、check、候选和 [项目手册](../../knowledge/base_payment/CHECKLIST.md)。区分配额用尽、QUICK 信号不足、规则失败、相关性失败与平台不可用。CAPTCHA 必须由人处理。
3. 按计数和倍率优先级评估半亮金字塔；分别列出 Master/GM 门槛、六维排名和最近可达的一步。检查 Theme、Pyramid 的纽约日用量和近期多样性审查。SuperAlpha 仅用于预算和计划。
4. 选择继续、暂停、改结构或更换数据。用 `autoforge_add_seed` 投放证据充分的种子；调整预算时用 `autoforge_update_plan`，在 notes 写明旧计划、证据和退出条件。
5. 用 `autoforge_save_daily_report` 保存报告。正文包含运行数字、阻塞、Genius 差距、次日计划与人工提交候选；飞书摘要只放可分享结论。由 Commander 的 21:00 调度触发，Worker 不负责调度报告。
