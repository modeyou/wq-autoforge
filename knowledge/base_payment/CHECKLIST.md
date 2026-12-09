# CHECKLIST · 每个新 alpha 过一遍

> 复制这段，逐项打勾。**顺序很重要**：免费检查在前，花钱的 prod 在最后。

---

## 阶段 0 · 硬门槛（任一不过 → 弃，不要浪费时间）

```
[ ] ra_failed_count == 0
[ ] checks.fail == []
[ ] MATCHES_THEMES 出现在 pass 里（否则拿不到主题倍数）
[ ] 算子数 < 8（统计 group_zscore/subtract/ts_mean/ts_rank/... 的总个数，内层外层都算）
[ ] 字段数 1–2
[ ] 无 trade_when / add / multiply
[ ] 区域/宇宙/延迟/maxTrade 符合目标主题要求
```

## 阶段 1 · fit 体检（免费）

```
[ ] 取 sharpe / returns / turnover（或 margin）
[ ] 算 fit = sharpe × sqrt(returns / max(turnover, 0.125))
[ ] 与平台返回的 fitness 核对是否吻合（不吻合 → 公式在此场景不适用，别硬套）
[ ] 换手在 12.5–14% 吗？
      ├─ 否且 > 17% → 有免费提升空间，参考 02 升 decay
      └─ 否且 < 12.5% → 已经在亏 fit，考虑降 decay
[ ] 用反解表算「离目标 fit 还差多少 margin」
```

## 阶段 2 · 稳健性审判（免费，`get_alpha_yearly_stats`）

```
[ ] failed_ra_count 再确认一次 == 0
[ ] 近 3 年 sharpe 逐年为正
[ ] 近 3 年 CV   = std/mean < 0.40        （≥0.60 直接弃）
[ ] 衰减比       = 末年/全期 ≥ 0.50       （<0.30 直接弃）
[ ] 平坦年数（近 3 年 |sharpe|<0.3） == 0
[ ] 近 3 年 max/min ≤ 3                   （>5 直接弃）
[ ] sub_universe_sharpe ≥ 1.0（全部）
[ ] margin ≥ 5bp
[ ] Top-5 集中度（工具算不出 → 标"未验证"，不要编）
[ ] 能用一句话说清信号方向
[ ] 全历史 CV/厂字形 → 只记为软观察，不作为否决理由
```

**⚠️ 特别检查**：如果这条 alpha 是靠**降换手**提上来的 fit，重点看近 3 年 CV ——
换手越低年度波动越大，这是最常见的隐藏地雷。

## 阶段 3 · 多样性（免费，本地）

```
[ ] check_self_correlation → self < 0.50
[ ] compute_mutual_correlation（与手上已有篮子）→ 两两 < 0.50
[ ] 若与某条 > 0.50，先试换分组 / 换 decay 让它降下来，再决定取哪一条
```

## 阶段 4 · prod corr（花钱，每 180 秒 1 次 — 放最后）

```
[ ] 候选已过阶段 0–3 全部
[ ] 用 Start-Sleep 显式等到 retry_after+3 秒，再单次调用
[ ] prod < 0.70
[ ] 余量 = 0.70 − prod ≥ 0.02？  （<0.01 视为不可用，提交后只会涨）
```

## 阶段 5 · 定稿

```
[ ] 属性：color = GREEN
[ ] 属性：name = "<prod 4位小数>_<self 4位小数>"（如 0.6857_0.3533）
[ ] 属性：descriptions 三段式英文，用真实换行分隔
     Idea: ...
     Rationale for data used: ...
     Rationale for operators used: ...
[ ] 状态确认 UNSUBMITTED（提交动作留给你手动做）
[ ] 记入 tracking 交付清单
```

## 阶段 6 · 提交（手动，用户自己执行）

```
[ ] 提交前在平台再复核一次 PROD_CORRELATION（我给的数是快照，池子会漂移）
[ ] 按余量从大到小分批，每天 2 条左右
[ ] 越早交越好 —— OS daily rank 是累积的
```

---

## 一页纸速查：常见坑

| 坑 | 后果 | 规避 |
|---|---|---|
| 换手压到 12.5% 以下 | fit 反而下降 | 停在 12.5–14% |
| 靠降换手提 fit | 近 3 年 CV 变差，被稳健性否掉 | 重点查 CV |
| prod 余量 0.005 就交 | 提交后越线 | 余量 ≥ 0.02 |
| 沿用别族的「换分组」结论 | 有的族提 fit、有的族毒化 prod | 每族重新做二维扫描 |
| 先花 prod 配额再审计 | 浪费不可再生配额 | 免费审计在前 |
| 连续快速探测 prod | 永远差几秒错过 | `Start-Sleep` 显式等边界 |
| 用上个月的主题倍率 | 布局踩空 | 每月查 `get_messages` |
| 把最好的 alpha 留到最后交 | OS 累积时间不够 | 好的早交 |
| 算子一大堆堆 fit | 技能判定表里算子 ≥8 是 REJECT | 尽量 ≤5 |
