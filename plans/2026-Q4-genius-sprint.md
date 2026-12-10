# 2026-Q4 Genius 冲刺作战计划（2026-12-10 ~ 2026-12-31）

> **文件定位**：本文件为**阶段性战役战略计划**（人类 + Gemini 每日 21:00 复盘对齐用）。  
> 机器执行的热配额参数位于 `config/plan.json`，具体执行弹药位于 SQLite `idea_seeds` 表，每日复盘报告归档于 `reports/YYYY-MM-DD.md`。

---

## 1. 现状快照（2026-12-10 实测，距 Q4 结束剩余 20 个美东交易/日历日）

- **全站基准**：`n_base = 7,407`（2026-Q4，缓存自 `data/genius_cache/genius_board_2026-10-01.json`）
- **账号指标**：
  - `alphaCount = 103`（Q4 实时活跃 OS 统计 `105`，榜单同步略有延迟）
  - `pyramidCount = 27`
  - `combinedSelectedAlphaPerformance = 1.11`（`CAP = 0.61`, `CPPAP = 0.40`, `COP = 0.0`）
  - 六维现状：`maxSimulationStreak = 17` | `operatorCount = 36` | `operatorAvg = 5.74` | `fieldAvg = 2.43` | `communityActivity = 13.3` | `fieldCount = 139`
- **当前位置**：
  - **Expert**（20 / 10 / 0.5）：已达资格，当前 **第 1,456 / 1,685 名**（`rank_sum = 6,992` vs 预估线 `≤ 4,478` / 前 ~675 名）。
  - **Master**（120 / 30 / 1.0）：`combined` 已达标，资格缺口 **17 条 Alpha + 3 个金字塔**；当前池子 `416` 人，预估名额线 `~250` 名（`rank_sum ≤ 1,264`）。
  - *注：以上排名均不含 API 未暴露的 Completed Referrals，且截断线会随月底冲刺上移。*

---

## 2. 目标分级（阶梯式止盈）

| 目标级别 | 核心指标要求 | 预期站位 | 说明 |
| :--- | :--- | :--- | :--- |
| **L1 保底必达（Day 1–5）** | `alphaCount ≥ 120`、`pyramidCount ≥ 30`、`combined ≥ 1.0`、不断签 | 解锁 Master 资格 | 立刻打穿 3 个差 1 条的半亮塔 |
| **L2 核心目标（Day 1–18）** | `alphaCount ≥ 150`、`pyramidCount ≥ 32`、`operatorCount ≥ 80`、`fieldCount ≥ 185`、`operatorAvg ≤ 4.4`、`fieldAvg ≤ 1.98`、`communityActivity ≥ 45` | **稳进 Expert 名额线**（前 ~550/1685），逼近 Master 线 | 性价比最高，且直接奠定 2027-Q1 冲 Master 底盘 |
| **L3 冲刺上限（Day 1–20）** | `alphaCount ≥ 163`、`pyramidCount ≥ 33`、`operatorCount ≥ 90`、`fieldCount ≥ 200`、`operatorAvg ≤ 4.2`、`fieldAvg ≤ 1.90`、`communityActivity ≥ 55` | **冲击 Master 名额线**（预估 ~234/417） | 需每日打满 3 条极简高质量提交 + 社区拉满 |

---

## 3. 四条核心执行战线

### 战线 A：社区活跃度急行军（非回测·最高性价比杠杆）
- **目标**：`communityActivity` 从 `13.3 → 45+`（冲刺 `55`）。
- **收益**：在当前 Master 池里，`13.3 → 45` 单维排名从 **第 343 名跃升至第 30 名**，直接省下 **~313 个排名分**。
- **行动节奏**：
  - 每 2–3 天发 1 篇高质量论坛帖（数据集探索笔记 / 算子组合规律 / 区域特征对比 / 经验复盘）；
  - 每天高质量回复 3–5 条活跃讨论帖并保持有效互动。

### 战线 B：点亮金字塔（3 天内先凑齐 27 → 30 塔）

#### 第一优先级：3 个“差 1 条”半亮塔（直接解锁 30 塔）
| 优先级 | 金字塔键 (`pyramid_key`) | 当前 / 目标 | 倍率 | 策略要求 |
| :---: | :--- | :---: | :---: | :--- |
| P0 | `GBR/D1/pv` | 2 / 3 | `1.4x` | 单数据集、1 字段、2–4 算子、优先嵌入未用算子 |
| P0 | `JPN/D1/risk` | 2 / 3 | `1.3x` | 单数据集、1 字段、2–4 算子、优先嵌入未用算子 |
| P0 | `ASI/D1/imbalance` | 2 / 3 | `1.0x` | 单数据集、1 字段、2–4 算子、优先嵌入未用算子 |

#### 第二优先级：5 个“差 2 条”高倍率半亮塔（冲 31–33 塔）
| 优先级 | 金字塔键 (`pyramid_key`) | 当前 / 目标 | 倍率 |
| :---: | :--- | :---: | :---: |
| P1 | `JPN/D1/sentiment` | 1 / 3 | `1.6x` |
| P1 | `JPN/D1/shortinterest` | 1 / 3 | `1.4x` |
| P1 | `USA/D1/model` | 1 / 3 | `1.3x` |
| P1 | `EUR/D1/fundamental` | 1 / 3 | `1.1x` |
| P1 | `USA/D1/risk` | 1 / 3 | `1.1x` |

### 战线 C：极简 + 覆新因子提交铁律（同时拉 4 个维度）
接下来每一条准备提交的因子（无论 3X Theme 还是金字塔），必须尽量满足：
1. **单字段优先**（`field_count = 1`，绝不超过 2），强行把 `fieldAvg` 从 `2.43` 压向 `< 1.98`，同时挑选本季未提交过的新字段把 `fieldCount` 从 `139` 顶到 `185+`。
2. **极简算子数**（优先 `1–3` 个算子，严控 `≤ 5`），绝不提交 6–8 算子的复杂表达式，把 `operatorAvg` 从 `5.74` 压向 `< 4.4`。
3. **强制覆新算子清单（`target_new_operators`）**：以下为 2026-Q4 实测**尚未在已提交 OS 因子中使用过、且未被禁用的 32 个 REGULAR 算子**（按极简易用度分组，每条新提交顺手消化 1–2 个，可把 `operatorCount` 从 `36` 拉到 `68+`，配合 VECTOR/其他非禁算子冲击 `80+`）：
   - **第一梯队（极易 1–2 算子出活）**：`normalize`, `scale`, `group_mean`, `group_scale`, `group_backfill`, `ts_scale`, `ts_delay`, `ts_arg_max`, `ts_arg_min`, `log`, `abs`, `sqrt`, `sign`, `power`, `inverse`, `min`
   - **第二梯队（时序/统计特色）**：`ts_regression`, `ts_corr`, `ts_product`, `ts_count_nans`, `ts_step`, `days_from_last_change`, `last_diff_value`, `kth_element`
   - **第三梯队（条件/布尔辅助）**：`is_nan`, `equal`, `not_equal`, `greater_equal`, `less_equal`, `and`, `or`, `not`
4. **3X Theme 协同**：当前 `USA/D1 TOP1000 Theme`（`2026-12-07` ~ `2027-01-03`）同步进行，在冲 Genius 的同时保持 `USA/D1` 3X 单数据集主题因子产出，拉升 Base Payment 且兼顾 `fieldCount` / `operatorCount`。

### 战线 D：底线风控（绝不可破）
- **每日不断签**：每天至少完成一次有效回测，`maxSimulationStreak` 稳定滚到 `37`（跨季资产，直接护航 2027-Q1）。
- **守住 `combined ≥ 1.0`**：当前 `1.11` 安全垫仅 `0.11`，严禁为了刷数量提交高相关或低质量因子（坚持 `SelfCorr ≤ 0.50`、`ProdCorr ≤ 0.70`、金字塔篮子 `MutualCorr ≤ 0.40`、近 3 年稳健性通过）。
- **人工最终提交**：系统自动标色与三段描述，绝不自动 `submit_alpha`，每日由人工从 `READY` 候选池中择优挑选“最简 + 带新算子/新字段”的因子提交。

---

## 4. 20 天阶段节奏与 `config/plan.json` 建议配比

- **Phase 1（12/10 ~ 12/13，解锁 30 塔）**：
  - 建议临时将 `config/plan.json` 权重调为 `pyramid: 0.55, theme: 0.45, super_alpha: 0.00`（待 Layer 2 验收后生效）。
  - 集中投放 `GBR/D1/pv`、`JPN/D1/risk`、`ASI/D1/imbalance` 极简覆新种子 + `USA/D1 TOP1000` 3X 种子。
  - 目标：12/13 前达成 `pyramidCount = 30`，`alphaCount ≥ 115`，`communityActivity ≥ 25`。
- **Phase 2（12/14 ~ 12/24，六维狂飙期）**：
  - 保持每日 2.5–3 条极简提交，主刷第一/二梯队未用算子 + 高倍率半亮塔（`JPN/D1/sentiment`、`JPN/D1/shortinterest`、`USA/D1/model`）+ `USA/D1` 3X Theme。
  - 目标：12/24 前达成 `alphaCount ≥ 145`，`operatorCount ≥ 75`，`fieldCount ≥ 175`，`communityActivity ≥ 42`。
- **Phase 3（12/25 ~ 12/31，卡线冲刺/止盈）**：
  - 每天 21:00 通过 `autoforge_genius_rank(refresh=True)` 实时盯紧最新截断线，用 What-If 评估是“稳守 Expert 线 + 攒 Q1 弹药”还是“最后 5 天加码冲 Master 线”。

---

## 5. 每日 21:00 复盘检查清单（Gemini Commander）
1. 核对当日新增提交数、`operatorCount` / `fieldCount` / `operatorAvg` / `fieldAvg` 变化曲线；
2. 核对半亮塔进度与 `combinedSelectedAlphaPerformance` 安全垫（是否跌近 `1.05`）；
3. 检查当日 `READY` 候选池中带新算子的极简因子，输出次日优先提交清单；
4. 补足弹药库（确保 `theme` 与 `pyramid` 待跑种子各 `≥ 3` 条）并推送飞书晚报卡片。
