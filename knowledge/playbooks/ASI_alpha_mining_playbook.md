# ASI / D1 Alpha 挖掘实战手册（45 批、约 456 次回测实证）

> 生成时间：2026-10-23 · 区域 ASI · delay D1 · REGULAR · maxTrade=ON
> 结论先行：ASI 区域唯一能同时通过「IS 门槛 + 生产相关性<0.7 + 自相关<0.5」的信号是 **model135 的 ADX 技术指标族**，
> 且该族最多只能取 **2 条互相正交**的成员。已交付 2 条完整合规候选，点亮 ASI/D1/MODEL。

---

## 一、ASI D1 提交门槛（实测值，非论坛转述）

来源：平台 `is.checks` 返回的 limit 字段，逐条核对本人 40+ 个候选。

| 检查项 | 实测阈值 | 说明 |
|---|---|---|
| `LOW_SHARPE` | **1.58** | 硬门槛 |
| `LOW_FITNESS` | **1.00** | 硬门槛 |
| `LOW_2Y_SHARPE` | **1.58** | 正好等于 1.58 也算 FAIL |
| `LOW_ASI_JPN_SHARPE` | **1.00** | **ASI 最杀手的一项** |
| `LOW_ROBUST_UNIVERSE_SHARPE.WITH_RATIO` | ≥ **0.9 × 主Sharpe** | 主 Sharpe >2.7 会"死亡交叉" |
| `LOW_ROBUST_UNIVERSE_RETURNS` | ≥ **0.9 × 主Returns** | 同上 |
| `LOW_TURNOVER` / `HIGH_TURNOVER` | 0.01 / 0.70 | 平台下限仅 1% |
| `CONCENTRATED_WEIGHT` | 单股 <10% | 小 universe 易触发 |
| `CLUSTER_TEST` | 1.58 | **仅 warning，不阻断提交** |
| Margin | 平台无独立检查，但 **TWN ≥10bp** | 自设 5bp 合理 |

其它已核实：ASI 仅支持 **D1**；universe = `MINVOL1M / MINVOL10M / TOP500`；中性化 12 种可选；
**HKG/KOR/TWN 强制 maxTrade=ON**。

---

## 二、唯一可行配方（可直接复用）

```
配置： region=ASI  universe=MINVOL10M  delay=1  maxTrade=ON
       neutralization=CROWDING  truncation=0.02  decay=0  pasteurization=ON
       nanHandling=ON  unitHandling=VERIFY

公式： group_neutralize(
          group_rank(
            ts_rank( ts_backfill( subtract(vec_avg(mdl135_d04_xda),
                                            vec_avg(mdl135_d04_XX)), 189 ), 126 ),
          market),
        exchange)
```

- 分子 **必须是 ADX**（`mdl135_d04_xda`）。换成任何其它指标（os/isr/fmc/tpv/vbo/bb/lda/oa/vme/iv/ivn/if/icc/ifm），
  Sharpe 立刻掉到 **<1.0**。
- 分母 **必须是** `os`（随机震荡）或 `vme`（Ease of Movement）。这两个是唯一能产出正交成员的。
- 字段数 = 2，操作符数 = 6，均符合 1-2 字段 / <8 操作符的要求。

### 两个"相关性开关"（本项目最重要的发现）

| 位置 | 变量 | 效果 |
|---|---|---|
| **外层** `group_neutralize(..., X)` | `X = exchange` | **生产相关性 0.61–0.68（通过）** |
| | `X = market` / `sector` | 生产相关性 **0.83（不过）** |
| **内层** `group_rank(..., Y)` | `Y = market` | **自相关 0.44–0.50（通过）** |
| | `Y = country` / `sector` / `industry` / `subindustry` | 自相关 **0.54–0.61（不过）** |

**只有 `INNER=market + OUTER=exchange` 能同时压住两个相关性。** 这一条解释了此前所有"IS 全绿却交不出去"的失败。

另外两条同样关键：
- **中性化必须是 CROWDING**。换成 STATISTICAL 后 Fitness 从 1.15 掉到 0.63–0.85；
  换成 COUNTRY / INDUSTRY 后 Sharpe 掉到 <1.5；换成 SLOW 后 model135 信号消失。
- **truncation 0.02 与 0.08 完全等价**（rank 化后的持仓本就碰不到 0.02 上限），truncation 不是可用杠杆。

---

## 三、已交付候选（均未提交，属性已设）

| Alpha ID | universe | 数据集 | 风格 | Sharpe | Fitness | 2Y | Margin | TV | prod | self | name / color |
|---|---|---|---|---|---|---|---|---|---|---|---|
| **`npAQq0Jq`** ★ | MINVOL1M | imbalance5 | 韧性/市值偏离 | **2.26** | **1.51** | **2.43** | 10.22bp | 10.90% | 0.6732 | **0.0000** | `0.6732_0.0000` / GREEN |
| `N1e33Lme` | MINVOL1M | imbalance5 | 756日等级 | **2.37** | **1.53** | 1.60 | 8.28bp | 14.03% | 0.6344 | **0.0000** | `0.6344_0.0000` / GREEN |
| `JjP18LWO` | MINVOL1M | model135 | ADX−Chaikin | 2.03 | 1.33 | 2.27 | 8.53bp | 13.61% | 0.6371 | **0.0000** | `0.6371_0.0000` / GREEN |
| `XgRe96r8` | MINVOL1M | model135 | ADX−累积/派发 | 1.99 | 1.29 | 2.24 | 8.35bp | 13.55% | 0.6313 | **0.0000** | `0.6313_0.0000` / GREEN |
| **`58jenaGz`** | MINVOL10M | model135 | ADX−随机震荡 | 1.84 | **1.51** | 2.12 | 14.52bp | 11.52% | 0.6092 | 0.4954 | `0.6092_0.4954` / GREEN |
| `bl8nMav6` | MINVOL10M | model135 | ADX−易动性 | 1.74 | 1.15 | 2.42 | 8.70bp | 19.52% | 0.6794 | 0.4873 | `0.6794_0.4873` / GREEN |

★ = 全项目最优：唯一的"零 fail 项 + 2023 年 Sharpe 2.89 + 换手仅 10.9%"候选

**MINVOL1M 的关键优势：self-correlation 池为空 → self 恒为 0**，因此 universe 选 MINVOL1M 时自相关门槛自动通过。

### 推荐 3 条篮子（互相 <0.5，覆盖 2 个数据集 + 2 种风格 + 2 个 universe）

| | 58jenaGz | bl8nMav6 | npAQq0Jq | N1e33Lme |
|---|---|---|---|---|
| **58jenaGz** | — | **0.4611 ✅** | **0.3007 ✅** | 0.2609 ✅ |
| **bl8nMav6** | 0.4611 | — | **0.3844 ✅** | 0.3495 ✅ |
| **npAQq0Jq** | 0.3007 | 0.3844 | — | 0.8694 ❌ |
| **N1e33Lme** | 0.2609 | 0.3495 | 0.8694 ❌ | — |

**方案 A（推荐）**：`58jenaGz` + `bl8nMav6` + `npAQq0Jq`
**方案 B**：`58jenaGz` + `bl8nMav6` + `N1e33Lme`（相关性余量更大，但 2023 年 Sharpe 仅 0.62）

交后：**MODEL 塔 2 → 4 点亮**；IMBALANCE 塔 1 → 2（差 1 个，见下）。

### 备选（单独合规，但与上面某条冲突，不可同时提交）

| Alpha ID | 说明 | 冲突点 |
|---|---|---|
| `pwvZYVW3` | xda−isr，prod 0.6626 / self 0.4894，Sharpe 1.81 | 与 58jenaGz 互相关 0.6043 |
| `wp9PjlP2` | ebit/sales 动量（MINVOL1M+SLOW），Sharpe 2.21 / self **0.0** / 互相关 0.15 | **prod 0.8534** 不过 |
| `N1e3ek2X` | xda(d04)−os(d02) 跨分桶，Sharpe 1.90 / Fit **1.59** / 12 项全 PASS | self 0.5317、互相关 0.58/0.67 |
| `Vkd5dKeM` | xda(d04)−vme(d01)，Sharpe 1.93 | 与 bl8nMav6 互相关 0.8949 |

---

## 四、ASI 空间地图（哪些路已经走死）

| 方向 | 实测结论 |
|---|---|
| **TOP500** | 最高 Sharpe **0.95**，全部 FAIL → universe 不可用 |
| MINVOL1M + 盈利质量 + SLOW | IS 全过，但 **prod corr 0.78–0.91** |
| MINVOL1M + 质量 + 加锁定 group 结构 | prod 从 0.9066 仅降到 **0.8534**，仍不过 |
| MINVOL10M + 质量/imbalance + CROWDING | Sharpe **1.09–1.18**，JPN/2Y 全灭 |
| MINVOL10M + 质量 + SLOW | Sharpe **<1.5** |
| CROWDING / COUNTRY / INDUSTRY 用于质量类 | Sharpe 被打到 0.46–1.5 |
| sentiment23 | 全线负（−0.12 / −0.07 / +0.02）→ ASI 无 sentiment 信号 |
| news7 | 无信号且换手 **0.78–0.89** 直接触发 HIGH_TURNOVER |
| risk60（融券费/空头拥挤） | Sharpe −0.46 ～ −0.27 → 无信号 |
| institutions6（机构买卖家数） | 最佳 Sharpe **0.64** |
| model29（分析师覆盖度） | Sharpe 1.33，**JPN 0.53** 硬挂，TV 4.66% 低于下限 |
| fundamental17 估值（EBITDA/EV） | Sharpe 1.05–1.18，JPN 挂 |
| fundamental23 冷门行项（derq/ctpa/ccns/alos/graa/debt_lt/opex） | **全负** |
| model135 非 ADX 指标对 | Sharpe **<1.0** |
| 差分抵消 ADX（rank(A−B) − rank(A−C)） | Sharpe **<1.3** |
| 正交腿（剥市值 imb5_mktcap） | Sharpe 保留但 **2Y 崩到 0.77–0.97** |
| xda−bb | 帕累托前沿无解：高换手 Sharpe 1.60/Fit 0.97；低换手 Sharpe 1.44/Fit 1.05 |
| 跨 lookback 分桶配对 | 能做出好候选（N1e3ek2X 1.90/1.59），但与现有成员 **0.58–0.96** 相关 |
| **IMBALANCE 塔** | MINVOL10M：被本人 `kqg6mknl`（已激活、PowerPoolSelected、prodCorr 0.6988）以 **self 0.72** 封死；MINVOL1M：prod 0.78–0.85 封死 |
| **FUNDAMENTAL 塔** | 见上，prod 0.85 / 信号不足双重封死 |

---

## 五、三组关键阈值规律（可迁移到其它 region）

1. **PC（生产相关性）随换手/信号速度单调下降**
   动量型 TV18% → PC 0.847–0.906；动量+decay20 TV7.5% → PC 0.7986；水平型 TV6.7% → PC 0.7765。
   但用户 turnover>5% 的下限封死了这条路（降到 5% 时 PC 约 0.75，仍进不了 0.7）。

2. **2Y Sharpe 与 Sharpe 存在结构性对立**
   截面"水平型"Sharpe 高（2.0–2.2）但 2Y 差（1.0–1.4）；
   时序"动量型"2Y 好（1.76–2.52）但 Sharpe/Fitness 贴线。两者要用不同的窗口组合（如 `ts_delta(ts_zscore(x,504),315)`）。

3. **self-correlation 池按 universe 隔离**
   MINVOL1M 池为空（self 天然 0）；MINVOL10M 池 = 全部 ASI/MINVOL10M 的 OS alpha（当前 12 个）。
   → **只要把 alpha 做在 MINVOL1M 上，self 门槛自动通过**；代价是 MINVOL1M 的 prod 池更拥挤。

---

## 六、操作与工具踩坑记录

| 坑 | 现象 | 正确做法 |
|---|---|---|
| 并发超限 | 同时提交 2–3 个 multisim → 整批 `CANCELLED` | 账号 `max_concurrency=8`，**严格一次只跑 1 个 8 并发批次** |
| 参数缺失 | 漏传 `region/universe/truncation` → 被平台套用默认 **USA/TOP3000、truncation 0.0** | 每次调用**完整传全部参数** |
| 幽灵算子 | `vec_min/vec_max/vec_count/vec_stddev/vec_range/group_cartesian_product/inst_pnl/regression_proj/vector_neut/vector_proj/tanh/sigmoid/ts_entropy/ts_skewness/ts_min_max_diff/ts_min_max_cps/ts_min_diff/ts_target_tvr_decay` 全部 `level is null` | 只用 `vec_avg`/`vec_sum` |
| 幽灵字段 | `mdl135_d05` / `mdl135_d10` 不存在（只有 d01–d04） | 用 d01/d02/d04 |
| `group_rank` 参数 | `group_rank(x)` 单参数 → 整批 ERROR | `group_rank(x, group)` 必须两个 |
| 括号 | 少一个 `)` → 整批 ERROR | 发批前数括号 |
| yearly_stats | 部分 alpha 返回非法 JSON（某年含 NaN） | 改用 IS 十年等价门槛（2Y / ROBUST / sub-universe）判断 |
| 生产相关性额度 | 每账号每 180 秒只能跑 1 次（prod 与 PPA 共享） | 只对 IS 全过的候选跑；self corr 是本地计算，无限制 |
