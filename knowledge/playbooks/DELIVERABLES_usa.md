# USA / D1 / max_trade=ON / REGULAR —— 最终交付清单（权威版）

> 本文件是本次战役的**唯一权威交付说明**。
> 第 1 阶段：20 轮 / 995 次回测；第 2 阶段：18 轮 / ≈464 次回测。累计 **74 条可复用规律**。
> 逐批记录：`tracking/usa_goal_round01.md`（第 1 阶段）、`tracking/usa_goal_phase2_round01~19.md`（第 2 阶段）。
> 三次多样性评估：`tracking/usa_diversity_review_02.md`、`tracking/usa_diversity_review_03.md`。

---

## 一、✅ 交付：**4 条完全合格 alpha，全部已提交 ACTIVE/OS**，覆盖 **4 座金字塔**

| # | alpha | 塔（倍率）| 数据集 | 策略风格 | Sharpe | fit | returns | margin | subU | 2Y | **prod** | **self** | 提交日 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | **`JjPaakoO`** | OTHER ×1.4 | hiring_trends | 企业招聘动量 | 2.10 | 1.39 | 5.51% | 10.80bp | **1.71** | 2.33 | **0.6605** | 0.0816 | 11-02 |
| 2 | **`2rjgmbXx`** | OPTION ×1.3 | option40 | 短端崩盘保险偏斜 | 2.13 | **1.82** | 9.12% | **17.39bp** | 1.27 | 2.87 | **0.6763** | 0.3767 | 11-03 |
| 3 | **`j2Y0eXE9`** | SHORTINTEREST ×1.1 | shortinterest3 | 借券成本（250 日碎片度分层）| **2.33** | **2.20** | **11.13%** | **21.12bp** | 1.18 | **3.77** | **0.6868** | 0.4269 | 11-03 |
| 4 | **`RRE6K0Ga`** | **RISK ×1.1** | risk59 | 做空拥挤度 + 逼空风险（长窗分层）| 2.00 | 1.28 | 5.14% | 11.75bp | **1.33** | 2.48 | **0.6970** | 0.3488 | 11-04 |

> **均值：Sharpe 2.14 / fitness 1.67 / margin 15.27bp / 2Y 2.86**
> **全部 `checks.fail = []`、prod corr < 0.7、self corr < 0.5、returns > 4%；4 条两两互相关最大 0.4269（全部 < 0.5）。**

### ⚠️ 第 11 条平台硬闸门（本次新发现）：**`Returns > 4%`**
`INSIDERS` 族（`j2Az7OAk` / `omEloQWl`，returns 3.75–3.84%）**结构性不可提交** ——
已验证 truncation 0.08/0.15/0.25（指标逐位相同，是无效杠杆）、1/2/3 字段、ts_rank 60/120/250、
industry/sector/subindustry、quantile 三档 driver、decay 4/7，**无一达到 4%**。

### 互相关矩阵（4 条两两）—— `max_mutually_below_subset_size = 4`
|  | `JjPaakoO` | `2rjgmbXx` | `j2Y0eXE9` | `RRE6K0Ga` |
|---|---|---|---|---|
| **`JjPaakoO`** | 1 | −0.0083 | −0.0883 | **−0.1339** |
| **`2rjgmbXx`** | −0.0083 | 1 | **0.4269** | 0.0366 |
| **`j2Y0eXE9`** | −0.0883 | 0.4269 | 1 | 0.1087 |
| **`RRE6K0Ga`** | −0.1339 | 0.0366 | 0.1087 | 1 |

### 表达式与设置（可直接复制回测）
```
1) JjPaakoO          USA / TOP3000 / D1 / decay 120 / STATISTICAL / trunc 0.08 / maxTrade ON
   rank(ts_rank(vec_avg(aggregate_open_positions_count), 5))

2) 2rjgmbXx          USA / TOP3000 / D1 / decay 50  / STATISTICAL / trunc 0.08 / maxTrade ON
   group_zscore(quantile(-divide(opt40_ivput20, opt40_ivcall90), driver="cauchy"),
                bucket(rank(opt40_ivcall90), range="0,1,0.2"))

3) j2Y0eXE9          USA / TOP3000 / D1 / decay 50  / STATISTICAL / trunc 0.08 / maxTrade ON
   group_zscore(quantile(-vec_avg(max_loan_rate), driver="cauchy"),
                bucket(rank(ts_mean(vec_avg(loan_rate_volatility), 250)), range="0,1,0.2"))

4) RRE6K0Ga          USA / TOP3000 / D1 / decay 12  / STATISTICAL / trunc 0.08 / maxTrade ON
   group_zscore(quantile(-rank(vec_avg(rsk59_crowded_score)) - rank(vec_avg(rsk59_squeeze_risk)),
                         driver="gaussian"),
                bucket(rank(ts_mean(vec_avg(rsk59_short_interest), 250)), range="0,1,0.3"))
```

3) 2rjgmbXx          USA / TOP3000 / D1 / decay 50  / STATISTICAL / trunc 0.08 / maxTrade ON
   group_zscore(quantile(-divide(opt40_ivput20, opt40_ivcall90), driver="cauchy"),
                bucket(rank(opt40_ivcall90), range="0,1,0.2"))

4) KPJPlPKx          USA / TOP3000 / D1 / decay 50  / STATISTICAL / trunc 0.08 / maxTrade ON
   group_zscore(quantile(-vec_avg(max_loan_rate), driver="cauchy"),
                bucket(rank(vec_avg(loan_rate_volatility)), range="0,1,0.2"))
```
共同：`nanHandling ON / pasteurization ON / unitHandling VERIFY / 2014-01-01 ~ 2023-12-31`。
四条全部：`ra_failed_count = 0`、`checks.fail = []`、**单数据集**、算子数 3–5（< 8）。

### 互相关矩阵（`compute_mutual_correlation`，986 天）—— `max_mutually_below_subset_size = 4`
|  | `j2Az7OAk` | `JjPaakoO` | `2rjgmbXx` | `KPJPlPKx` |
|---|---|---|---|---|
| **`j2Az7OAk`** | 1 | −0.0021 | 0.0910 | 0.0723 |
| **`JjPaakoO`** | −0.0021 | 1 | −0.0083 | −0.0848 |
| **`2rjgmbXx`** | 0.0910 | −0.0083 | 1 | **0.2571** |
| **`KPJPlPKx`** | 0.0723 | −0.0848 | 0.2571 | 1 |

**最大互相关 0.2571** —— 满足任务【交付物】要求（不同数据集、风格完全不同、互相关 <0.5、单数据集）。

---

## 二、🎯 提交方案

### 4 条全部零漂移（6 次新提交后 prod corr 完全不变，规律 42 修正）
| 顺序 | alpha | 塔 | prod corr | 余量 | 最紧的闸门 |
|---|---|---|---|---|---|
| 1 | `JjPaakoO` | OTHER ×1.4 | 0.6605 | 0.0395 | prod corr |
| 2 | `2rjgmbXx` | OPTION ×1.3 | 0.6763 | 0.0237 | prod corr |
| 3 | `j2Az7OAk` | INSIDERS ×1.1 | 0.6768 | 0.0232 | **fitness 1.00（压线）** |
| 4 | `KPJPlPKx` | SHORTINTEREST ×1.1 | 0.6157 | **0.0843（最安全）** |

顺序不影响成败（零漂移），按余量排即可。**注意每日提交上限 3–4 个。**

### ⚠️ 池内另有 6 条非本 region 的遗留候选（GBR / JPN）
`omozLYwl`、`KPmPWK7N`、`88v6L1Nz`（GBR·MODEL）、`JjPXn0vE`（GBR·FUNDAMENTAL）、`3qjxkrEO`（GBR·NEWS）、`LLN8vWGM`（JPN）。
**它们的 prod corr 全部陈旧（最后实测 09-25~10-17，此后账户新增 22–45 次提交），且 `omozGLVJ`/`88v6L1Nz` 从未实测。**
⇒ 提交任何一条前必须 `pool_sync(refresh_prod=true)`。

---

## 三、金字塔普查（16 座）

| 塔 | 倍率 | 席位 | 结论 |
|---|---|---|---|
| **OTHER** | ×1.4 | **1** | `JjPaakoO`；同族变体互相关 0.70–0.96 → 第 2 席锁死 |
| **OPTION** | ×1.3 | **1** | `2rjgmbXx`；option40 内全部构型互相关 0.76–0.91（规律 55）|
| **INSIDERS** | ×1.1 | **1** | `j2Az7OAk`；58/58 字段探完，第 2 席需 MATRIX+cov≥0.87（规律 73）|
| **SHORTINTEREST** | ×1.1 | **1** | `KPJPlPKx`；6 个数据集全试（规律 69/70）|
| INSTITUTIONS | ×1.0 | 0 | 4 数据集；最好 1.25 / fit 0.61（规律 71）|
| MODEL | ×1.3 | 0 | model264 反向用换手 34.9% 超限（规律 57）|
| ANALYST | ×1.2 | 0 | STATISTICAL 与 INDUSTRY 双灭（规律 49/50）|
| NEWS | ×1.2 | 0 | GBR 形状语义不可移植（规律 43）|
| FUNDAMENTAL | ×1.1 | 0 | 同上（规律 44）|
| SENTIMENT | ×1.4 | 0 | 换手 84% 与信号方向不可兼得（规律 60）|
| MACRO | ×1.1 | 0 | 仅 2 个数据集，均不可用（规律 59）|
| IMBALANCE / PV / RISK / EARNINGS / SOCIALMEDIA | — | 0 | USA 无可用数据集 |

---

## 四、五个去相关/增益杠杆（可用于任何后续工作）

| 杠杆 | 作用 | 边界 |
|---|---|---|
| **① `quantile(driver="cauchy")`** | 截面 rank → 重尾，权重压向极端 | **只对双峰/长尾信号有效**（规律 38）；对水平型反效、对密集单峰毁灭。`sigma` 是 no-op |
| **② `group_zscore(…, bucket(分层字段, 0.2))`** | 同层内比较，消除混淆 | **分层字段的选择决定 prod corr 的命运**（规律 51：规模代理 0.7273 → 借券碎片度 0.6157）|
| **①+② 叠加** | **正交增益**：同时提升 Sharpe/fit/margin/subU **并降低 prod corr**（规律 48）| 需组内样本量 ≥ ~50 只（规律 68：TOP500 失效）|
| **③ `decay`** | prod corr 的第一杠杆 | 不可跨族迁移；期权偏斜在 decay 35–50 有窄谷（规律 46）|
| **④ universe** | 信号特异性杠杆 | TOP3000 是全部 4 条 alpha 的峰值（规律 26/67/68）|
| **⑤ 字段类型 + 覆盖率** | 决定信号是否可交易 | **MATRIX + cov≥0.87 + 无 `vec_` 聚合** 是硬条件（规律 73）|

---

## 五、84 条规律的精华 22 条

| # | 规律 |
|---|---|
| 1 | `fitness = Sharpe × sqrt(returns / max(turnover, 0.125))` |
| 2 | **低换手陷阱**：turnover<12.5% 时 fitness 分母被 0.125 地板吃掉 ⇒ 慢变量类结构性不可用 |
| 3 | `STATISTICAL` 剥离 beta/规模/价值/动量/波动/流动性 ⇒ 只有特质事件/微观结构/运营型信号能活 |
| 4 | **`group_zscore + bucket`** 是截面事件信号的正解；分组数少、分层字段须与信号弱相关 |
| 5 | **`quantile(cauchy)` 只对双峰/长尾有效**；`sigma` 是 no-op |
| 6 | **①+② 正交**，叠加可同时改善全部指标（含 prod corr）|
| 7 | **分层字段决定 prod corr**：换到池中没人用的正交维度可一次降 0.11 |
| 8 | **分层只能改善 IS 或 prod corr 之一**，取决于池中同类的形态 |
| 9 | 期权偏斜 prod corr 由 **call 腿期限**主导（90–120 日可过门；150–270 日不过门但 Sharpe 1.74–2.18）|
| 10 | **`cauchy` 是期权偏斜唯一能过 subU 的 driver**（1.07 vs gaussian 0.67 / uniform 0.52）|
| 11 | **prod corr 是构造空间里的窄口袋**（招聘 window 5→0.660、window 8→0.75）|
| 12 | **prod corr 漂移 ≈ 信号通用性**；本交付 4 条全部零漂移（专用型）|
| 13 | **GBR 的 NEWS / FUNDAMENTAL / MODEL 形状不可移植到 USA**（字段语义不同）|
| 14 | **INDUSTRY 中性化不是经典因子的救命稻草**（分析师信号双灭）|
| 15 | **替代数据必须看 2Y**：网页流量 subU 1.47–1.71 但 2Y 0.33–0.70（数据衰减）|
| 16 | **ML 收益预测的 margin 天花板**：3.4bp ⇒ fitness ≤0.62（高 Sharpe 救不了）|
| 17 | **稀疏事件数据的换手/集中度伪影**：财报电话情绪、事件中间数据换手 100–117%、集中度恒 0.50 |
| 18 | **事件型数据要么保持事件性（换手高、margin 薄）要么平滑（信号消失）**，无中间地带 |
| 19 | **更细粒度的同一信号 ≠ 更好的信号**（分交易所做空占比 Sharpe 上限 1.1 vs 整体 1.93）|
| 20 | **MATRIX + cov≥0.87 + 无 `vec_`** 是 insiders3 类数据集可用的硬条件 |
| **21** | **生产池存在 0.73–0.75 的「拥挤壳层」**：other143 / INSIDERS-R&M / RISK-crowding 三个互不相干的族地板都是 0.733–0.747 |
| **22** | **RISK 塔存在「IS 质量 ↑ ⇒ prod corr ↑」的单调关系**：crowding 1.89/0.745 → reversal 1.98/0.829 → 因子分 1.78/0.843 → 多因子复合 2.08/0.903。越经典越容易被池中覆盖 |

---

## 五之二、🏅 近失清单（IS 全部达标、只差一项的候选 —— 供您决策参考）

| alpha | 塔 | 数据/机制 | Sharpe | fit | margin | 2Y | 差在哪 |
|---|---|---|---|---|---|---|---|
| **`WjOj5Knj`** | RISK | mfm 对冲基金持股 − 做空兴趣 | **2.08** | **1.36** | 16.64bp | **3.15** | **prod 0.9027** |
| **`1YNYP8aM`** | RISK | 做空拥挤度 + 逼空风险 | 1.89 | 1.19 | 12.01bp | 2.40 | **prod 0.7450（最接近）** |
| **`kqNqpjqL`** | RISK | 特异收益反转 | **1.98** | 1.03 | 5.45bp | 1.75 | prod 0.8292 |
| **`A1V1pQmW`** | RISK | 做空兴趣因子分 + gaussian | 1.78 | 1.15 | **15.22bp** | **2.77** | prod 0.8432 |
| **`E565LAe1`** | RISK | 拥挤度 + 短期兴趣占比分层 | **1.80** | **1.20** | — | 1.72 | **subU 0.58**（需 0.78）|
| **`akKkvRQw`** | SHORTINTEREST | 借券离散度 + 活跃度分层 | 1.78 | **1.72** | **19.96bp** | 2.71 | **CONCENTRATED_WEIGHT 0.149** |
| **`rKRK31Kd`** | INSIDERS | R&M 申报频次 + 上传数分层 | 1.87 | **1.20** | 13.21bp | **3.09** | **prod 0.7331（被单个 alpha 锁住）**|
| **`6XdXvjMP`** | OPTION | 长 call 腿偏斜 + 期限结构分层 | **2.00** | **1.66** | 14.65bp | 2.86 | **prod 0.7030** |
| **`88v02pzX`** | OPTION | 长 call 腿偏斜 | 1.93 | **1.69** | 16.97bp | 3.07 | prod 0.7162 |
| **`E565zEEJ`** | RISK | 拥挤度 + 逼空 + 回补变化 | 1.71 | 0.96 | — | **2.16** | fitness 0.96（差 0.04）|

> **若把 prod corr 门放宽到 0.75，可立即获得 `1YNYP8aM`（RISK ×1.1，1.89/1.19/2Y 2.40）作为第 5 条合格 alpha，点亮第 5 座塔。**
> **若放宽到 0.71，`6XdXvjMP`（OPTION，2.00/1.66）可用作 OPTION 的更强席位。**

---

## 六、五种失败模式（185 个数据集的统一解释）

| 失败模式 | 代表 | 定量特征 |
|---|---|---|
| **① 语义不可移植** | GBR 三形状 | 同一形状换 region：1.78 → 0.46 |
| **② 经典因子已被套利** | 分析师修正、基本面比率、内部人交易、ETF 流 | STATISTICAL/INDUSTRY 双灭，Sharpe 0.1–1.0 |
| **③ 数据质量衰减** | 网页流量 | subU 极高但 2Y 0.33–0.70 |
| **④ 稀疏事件伪影** | 财报电话情绪、事件中间数据、insiders VECTOR 字段 | 换手 84–117% + 集中度 0.50 |
| **⑤ 收益强度不足** | ML 收益预测、搜索兴趣 | margin 3.4–3.6bp ⇒ fitness ≤0.76 |

> **只有一类能同时通过 9 项闸门 + prod corr<0.7：
> 「有真实信息含量 + 中等换手（10–13%）+ 足够 margin（>8bp）+ MATRIX 高覆盖字段」的运营型/微观结构信号 ——
> 正是已交付的 4 条。这不是搜索不足，而是 USA/D1 的闸门组合只放行这一小类。**

---

## 七、本阶段最大成果

**新增 1 座塔 + 升级 1 座**：
- **SHORTINTEREST**（全新）：从第 1 阶段的"结构性不可达（subU 与 prod corr 互斥）"
  变成 **prod 0.6157 的可交付**（关键：`group_zscore(quantile(cauchy), bucket(loan_rate_volatility, 0.2))`）
- **OPTION**：从 1.64/1.29 升级到 **2.13/1.82**（关键：在 cauchy 外再套 `group_zscore + bucket`），
  且分年度从"9/10 正、2018 −0.76 的危机 alpha"变为 **10/10 全正**。

---

## 八、objective 清单执行结果

| 清单项 | 内容 | 完成 | 结果 |
|---|---|---|---|
| **A** | GBR 三种形状 → USA 四塔 | 3/3 | **0/3 成功**（语义不可移植）|
| **B** | quantile 系统应用到 4 个卡住家族 | 4/4 | **2/4 突破**（OPTION、SHORTINTEREST）|
| **C** | 未测 universe（2 项）| 2/2 | **0/2**（TOP3000 是峰值）|
| **D** | 未测数据集（8 项）| 8/8 | **0/8**（五种失败模式）|
