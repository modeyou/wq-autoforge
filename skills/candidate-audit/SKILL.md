---
name: candidate-audit
description: 审计 Autoforge READY 候选的 RA、主题、最近三年稳健性及相关性；在结构性失败时指导修复并交人决定。
---

# 候选审计

用 `autoforge_list_candidates` 检查证据，按 [稳健性门槛](../../knowledge/base_payment/03_robustness_gate.md) 和平台检查复核。要求 Failed RA 为 0、MATCHES_THEMES 为 PASS、3X 有单数据集证据。确认近三年 CV 小于 0.40、末年衰减不过线、局部收益不集中。SelfCorr < 0.50，ProdCorr ≤ 0.70；星级的 ProdCorr < 0.30。

换手急需优化时先看 [Fit 公式](../../knowledge/base_payment/01_fit_formula.md)，用 12.5%–14% 目标检查确定性 decay 扫描；分离低收益和高换手的失败。结构修复依次考虑外层、标准化、分组、幂次、不对称输入和低拥挤中性化。每次只验证一个可以解释的变化，避免只改数字的近重复试验。

复核通过后把表达式、检查和风险交人决策。人已在 BRAIN 完成提交后才可用 `autoforge_mark_candidate` 记作 SUBMITTED。
