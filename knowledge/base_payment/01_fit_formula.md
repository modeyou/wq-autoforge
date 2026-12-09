# 01 · fit 的精确公式与反解用法

> ✅ 全部为本会话实测结论（EUR/D1，14+ 条 alpha 逐条验证吻合）

---

## 一、公式

```
fit = sharpe × sqrt( returns / max(turnover, 0.125) )
```

**验证样本**（每条都是平台返回的原值）：

| alpha | sharpe | returns | turnover | 公式算出的 fit | 平台实际 fit |
|---|---|---|---|---|---|
| `O0JQEZOd` | 3.23 | 7.83% | 21.09% | 1.968 | **1.97** ✓ |
| `leaLOpv7` | 2.44 | 6.18% | 15.01% | 1.566 | **1.57** ✓ |
| `MP6jlmka` | 3.08 | 7.43% | 18.74% | 1.947 | **1.94** ✓ |
| `58JZ7Wv5` | 1.92 | 6.40% | 7.73% | 1.374 | **1.37** ✓ |
| `j2a5Rrmk` | 2.35 | 7.32% | 14.71% | 1.664 | **1.66** ✓ |

---

## 二、化简形式（换手 ≥ 12.5% 时）

因为 `returns = margin × turnover × 504`，所以 `returns / turnover = margin × 504`：

```
fit = sharpe × sqrt( margin × 504 )
```

> ✅ 实测确认了 `returns = margin × turnover × 504` 这个关系
> （例：`qM7KqN8P` margin 13.27bp × turnover 10.13% × 504 = 6.77% ≈ 实际 returns 6.72%）

---

## 三、反解：想拿到 fit 2，需要什么组合？

由 `fit = sharpe × sqrt(margin × 504)` 反解 `sharpe = fit / sqrt(margin × 504)`：

| 你的 margin | 达到 fit 2 需要的 sharpe | 现实性 |
|---|---|---|
| 6 bp | 3.64 | 很难（接近本项目上限 3.26）|
| 8 bp | 3.15 | 难 |
| 10 bp | 2.82 | 可行 |
| **13.3 bp** | **2.44** | **本项目实测有两条在此区间** |
| 16 bp | 2.19 | 可行（但换手通常已很低，会触发地板）|
| 20 bp | 1.99 | 可行 |

**反过来**：给定 sharpe，需要多少 margin 才到 fit 2？

| sharpe | 需要 margin |
|---|---|
| 2.0 | 19.8 bp |
| 2.35 | 14.4 bp |
| 2.5 | 12.7 bp |
| 3.0 | 8.8 bp |
| 3.26 | 7.5 bp |

✅ 实测印证：`O0JQEZOd`（sharpe 3.23、margin 7.43bp、fit 1.97）—— **只差 0.24bp margin 就能进 fit 2**。
而 `mLaP6r52`（sharpe 3.26、margin 9.20bp、fit 2.21）就是把这个 margin 差值补上后的版本。

---

## 四、12.5% 换手地板：为什么不能把换手压太低

分母是 `max(turnover, 0.125)`：

| 换手 | 分母取值 | 降换手的后果 |
|---|---|---|
| 20% → 15% | 跟着降 | returns/turnover 上升 → **fit 上升** ✅ |
| 15% → 12.5% | 跟着降 | 继续上升 → **fit 上升** ✅ |
| **12.5% 以下** | **锁死在 0.125** | returns 继续掉但分母不动 → **fit 下降** ❌ |

**✅ 实测证据（同一信号，只改 decay）**：

| alpha | decay | 换手 | margin | sharpe | **fit** |
|---|---|---|---|---|---|
| `leaLOpv7` | 2 | 15.01% | 8.23bp | 2.44 | 1.57 |
| `O0W1GkLb` | 4 | **12.18%** | **11.82bp** | 2.31 | **1.75** ← 甜点 |
| `5yDbR2hA` 系（sector, decay 8）| 8 | 9.83% | 14.16bp | 2.20 | 1.64（掉下地板）|

⇒ **判据：把换手压到 12.5–14% 就停手。**

---

## 五、一个反直觉推论：fit 高不等于该交

公式只看 sharpe/returns/turnover 三个数，**完全不反映年度稳定性**。
`qM7KEREv` 用降换手把 fit 从 1.24 提到 1.40，代价是近 3 年 CV 从（原版）水平恶化到 **0.614** —— 被否。

⇒ **fit 是必要不充分条件**。fit 达标后必须再过 `03_robustness_gate.md` 的年度窗口审判。

---

## 六、操作上怎么用

1. 从 `get_alpha_details` 或模拟结果里取 `sharpe / returns / turnover`（或用 `margin` 代替后两者）
2. 代入公式算 fit，看是否与平台一致 —— **若不一致，说明公式在你的场景下不适用，不要硬套**
3. 用反解表算出「离目标 fit 还差多少 margin」，决定该不该调
4. 调参时优先用 `02_decay_grouping_tuning.md` 的旋钮，而不是瞎试算子
