---
name: labs-fallback
description: 仅在离线 WebData 与实时字段元数据不足时，为 Autoforge 种子设计人工 BRAIN Labs 原始面板诊断。
---

# Labs 回退

先用 `autoforge_dataset_brief` 查看活字段、覆盖率、起始窗口、更新频率和分布标记。上述聚合证据可回答的问题留在线下；需要原始面板来验证字段相关、事件窗口、缺失依赖或时序自相关时才打开 BRAIN Labs。

1. 选明确的地区、universe、delay 和少量 MATRIX 字段。由人在 BRAIN Labs 登录并打开其工作区；出现验证时等待人工解锁。
2. 在平台内分年度及事件窗口统计有效率、极端值比例、分位数及成对相关；按市值桶复查缺失偏差。分开标记非更新日与实际缺失。
3. 只带回汇总数字和可复现筛选条件。将发现写成种子备注，并注明观察区间、样本量、建议回填或排序方式及其失败阈值。Layer 1 不从 Labs 自动拉取原始数据，也不运行 Python Alpha。
