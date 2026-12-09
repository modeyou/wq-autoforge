# 06 · 平台的五条硬规则（血泪教训）

> 这些是**平台的机械门禁**，不是策略偏好。不满足就无法提交，调参也无法绕过。
> 全部为本会话实测确认。

---

## 规则 1 · margin 有 **8bp 硬地板**

提交被拒时的原文：
> `Margin 0.0743% <= 8bp (hard floor, required > 15bp)`

| 门槛 | 值 | 后果 |
|---|---|---|
| **硬地板** | **8bp** | 低于此 **`blocked: true`，完全无法提交** |
| 推荐值 | 15bp | 低于此只给 warning，仍可提交 |

每次提交的 pre-check 里那条 warning 全文是：
`Margin X% <= 15bp (recommended > 15bp, current above 8bp hard floor)`
—— 括号里这句就是在告诉你「是否还在硬地板之上」。**别把它当成纯建议。**

### 实操含义
- 做任何 alpha 优化前，**先确认 margin > 8bp**，否则后面所有工作都是白做
- 目标定 **>10bp** 才有安全余量（用户口径也正好是 10bp）
- 本会话有 6 条「已验证 prod/self」的 alpha 因 margin 5–7bp 而**根本交不进去**

---

## 规则 2 · 日提交上限 = **4 条**

超出后平台拒绝提交，返回 **`403 Submit forbidden`**（`attempts: 1`，瞬间失败）。
这与「重复提交」的 403 表现相同，**区分方法**：看 `attempts` 和 `elapsed_seconds`——
重复提交通常发生在已有一次成功之后；配额用满则是当天第 5 次尝试。

⇒ **一天最多交 4 条，必须提前规划交哪 4 条**，不要边做边交。

---

## 规则 3 · `trade_when` 的触发条件会决定主题资格

同批、同 hump、同模型，只换触发条件：

| 触发条件 | MATCHES_THEMES |
|---|---|
| `close > open` / `close > vwap` / `high > close` | **pass + warning** ⚠️ |
| `volume > ts_mean(volume, N)` | **只在 pass** ✅ |
| `ts_delta(volume, 5) > 0` | 只在 pass ✅ |
| `ts_rank(returns, 63) > 0.5` | 只在 pass ✅ |
| `ts_rank(volume, 252) > 0.6` | 只在 pass ✅ |

**机理**：用**当日价格方向**做触发 = 「用当天收盘才确定的信息决定今天是否交易」，
在 delay-1 下平台会把该 alpha 移出主题资格。

**铁律**：
> ✅ 安全触发：只能用**历史可得**的量价统计（volume 的相对水平、returns 的历史分位）
> ❌ 危险触发：任何含当日 open/close/vwap/high 比较的表达式

⚠️ `hump` 也会让 `MATCHES_THEMES` 出现 warning（本会话实测两组对照均如此）。
⇒ **想稳拿主题倍率，就用「无 hump + 历史型触发」。**

---

## 规则 4 · 一个信号家族约能贡献 **3–4 条**独立 alpha

提交后 OS 池变大，所有同族候选的 self corr 都会上升。

实测（OS 池 17 → 22 条过程中）：

| alpha | 提交前 self | 池子涨后 self |
|---|---|---|
| `6XMnnd2Y` | 0.1411 | **0.5026** ❌ |
| `VkNvaebA` | 0.1572 | **0.5763** ❌ |
| `j2YqYOQ9` | 0.2088 | **0.5176** ❌ |
| `1YNrRj8X` | 0.1575 | **0.5665** ❌ |

**⇒ 提交即消耗家族额度。**
EUR 的「DL 模型 × 量能」家族在交了 3–4 条后彻底饱和，
任何新变体（换模型、换触发、换分组）self 都 ≥0.59。

### 推论
- **一次性规划好要交的整批**，而不是边做边交
- 家族第一只应选**最特异**的形态，给同族变体留路（论坛 42 票帖原话）
- 要更多 alpha 只能开**新腿族**（新数据集），成本高一个数量级

---

## 规则 5 · `ts_mean(volume, 22)` 比 63 更好用

同样是把 margin 抬过地板，触发窗口越短，换手越接近 fit 甜点区：

| 触发窗口 | 换手 | margin | fit |
|---|---|---|---|
| `ts_mean(volume, 63)` | 11.99% | 10.04bp | 1.58 |
| **`ts_mean(volume, 22)`** | **12.52%** | **10.24bp** | **1.70** |

⇒ **低 margin 家族（5–7bp）加 `trade_when(volume > ts_mean(volume, 22), ...)`
可以把 margin 抬 2–3bp，过 8bp 地板甚至 10bp，并且主题干净。**

---

## 附：本会话验证通过的完整提交前检查清单

```
① ra.failed_ra_count == 0
② checks.fail == []
③ MATCHES_THEMES 出现在 pass 里（且 warning 里没有它）   ← 规则 3
④ margin > 8bp（目标 >10bp）                              ← 规则 1
⑤ 算子数 < 8（hump 命名参数写法：hump(x, hump = 0.001)）
⑥ 字段数 1–2
⑦ 无 add / multiply
⑧ 区域 EUR / TOP2500 / delay 1 / REGULAR / maxTrade ON
⑨ CROWDING 或 SLOW_AND_FAST
⑩ self corr < 0.5（免费本地查）
⑪ prod corr < 0.7（平台，180 秒 1 次，用 Start-Sleep 等边界）
⑫ 两两互相关 < 0.5（免费本地查）
⑬ 近 3 年 CV < 0.40（0.40–0.60 为 CONDITIONAL）
⑭ 衰减比 ≥ 0.50、flat 年 = 0、max/min ≤ 3、subU ≥ 1.0
⑮ 当日已提交 < 4 条                                       ← 规则 2
```

---

## 规则 3 补·**确定结论**：`hump` 会丢掉 2X 主题倍率

Round 16 从 OS 池里已提交 alpha 的 `pending` 字段拿到确定性证据
（`pending` 为空 = 全部检查已结算）：

| alpha | 构造 | `warning` 内容 | `pending` | 主题 |
|---|---|---|---|---|
| `mLaP6r52` | 无 hump | 仅 MATCHES_COMPETITION | 有 2 项 | ✅ **2X** |
| `O0W1GkLb` | 无 hump | 仅 MATCHES_COMPETITION | 有 2 项 | ✅ **2X** |
| `78Y8eOvZ` | trade_when（volume）| 仅 MATCHES_COMPETITION | 有 2 项 | ✅ **2X** |
| `3q0QlxJe` | **hump（单腿）** | **含 MATCHES_THEMES** | **空** | ❌ **无 2X** |
| `Wjl1EojG` | **hump + close>open** | **含 MATCHES_THEMES** | **空** | ❌ **无 2X** |

**判定方法**：提交后看 `get_alpha_details` 的 `checks`——
若 `MATCHES_THEMES` 出现在 **warning** 里且 **pending 为空**，就是确认拿不到倍率。

**⇒ 铁律：不要做 hump 版本。** 它能把 margin 从 9bp 抬到 15–18bp、让 fit 好看，
但代价是**丢掉 2X 倍率** —— 按 base payment 权重体系，这是净亏。

**安全的等价替代**：用 `trade_when(volume > ts_mean(volume, N), ...)` 抬 margin，
它不触发 warning，且能把 margin 从 5–7bp 抬到 10bp+（见规则 5）。
