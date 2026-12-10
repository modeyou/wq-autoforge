---
name: seed-discovery
description: 为 Autoforge 寻找 3X 主题种子，验证平台范围、字段覆盖和形态，并把有证据的假设入队。
---

# 主题种子发现

1. 用 `autoforge_list_themes` 确认仍在活动期的主题，记录 ID、地区、延迟、额外要求和推荐数据集。用 `autoforge_dataset_brief` 核对该范围的实时主题字段。
2. 优先采用使用较少但近年覆盖足够的字段。阅读 WebData 形态：稀疏覆盖考虑回填，偏态考虑排序，低频使用合理窗口，晚起始字段谨慎。只在原始面板有新增价值时转 [Labs 回退](../labs-fallback/SKILL.md)。
3. 写清经济直觉、目标范围、1–4 个原型及不成立条件。单数据集覆盖至少一个实时主题字段；变换外层算子、窗口段和结构。VECTOR 使用平台支持的向量聚合；EVENT 避免直接喂给时间序列算子。
4. 查现有种子，避免重复路线。用 `autoforge_add_seed` 保存假设和停止条件，例如 `{"three_x":true,"quick":true,"min_quick_sharpe":1.0}`，并在备注记录资料来源。交由 Worker 执行。
