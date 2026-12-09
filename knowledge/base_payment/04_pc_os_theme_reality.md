# 04 · prod corr、OS rank 与主题倍率的实况

> 分清两类信息：✅实测 / 📋平台公告 / 💬社区经验（未验证）

---

## 一、相关性三道闸门（成本天差地别）

| 工具 | 成本 | 查什么 | 什么时候用 |
|---|---|---|---|
| `compute_mutual_correlation` | **免费、不限次**（纯本地 PnL）| 自己这批 alpha 之间的两两相关 | 每轮都用，筛篮子 |
| `check_self_correlation` | **免费、不限次**（本地增量缓存）| 与已提交 OS 池的相关 | 每次都用 |
| `check_correlation` | **每账号每 180 秒 1 次**（平台，与 PPA 检查共享同一槽位）| **与生产池的真相关** | 候选已过全部 IS 门槛 + 稳健性审计之后，才用一次 |

### 那条 0.70 悬崖
- 用户口径：**PC > 0.7 收益缩水约 40%，且影响 WF 增长** 💬
- 我在整个项目中把 `prod < 0.70` 当硬门槛执行，实测 14 条的 prod 落在 0.507–0.686 之间 ✅

### 余量要多厚才安全
✅ 实测教训：
- `78Ykop6Q` prod **0.6998**（余量 0.0002）→ 技术上过线，**我一律不用**
- 提交后生产池变大，prod 只会涨不会跌 ⇒ **余量 < 0.01 的候选视为不可用**
- 建议：**余量 ≥ 0.02**（即 prod ≤ 0.68）才考虑提交

### 本次得到的 prod 分布（供参考量级）
| alpha | prod | 余量 | 是否建议用 |
|---|---|---|---|
| `1YNrRj8X` | 0.5070 | 0.193 | ✅ 最安全 |
| `78LewaJQ` | 0.5725 | 0.128 | ✅ |
| `qM7KEREv` | 0.5771 | 0.123 | prod 安全但稳健性被否 |
| `3qo8JN5Q` | 0.5961 | 0.104 | ✅ |
| `O0W1GkLb` | 0.6044 | 0.096 | ✅ |
| `RREGvwZd` | 0.6486 | 0.051 | ✅ |
| `VkNvaebA` | 0.6551 | 0.045 | ✅ |
| `j2YqYOQ9` | 0.6625 | 0.038 | ✅ |
| `mLaP6r52` | 0.6857 | **0.014** | ⚠️ 紧 |

---

## 二、配额争用：一个必须掌握的战术

### 症状
`check_correlation` 返回 `correlation_busy`，两种措辞：
1. *"The previous platform correlation check finished less than 180s ago"*
2. *"**Another** platform correlation check is already running for this account"* ← 说明是**同账号的另一个进程**在占

### ✅ 有效战术：显式等待跨过 180 秒边界
```powershell
Start-Sleep -Seconds <retry_after + 3>
```
然后立刻单次调用 `check_correlation`。

**效果**：这一招让我在一轮里成功做了 4 次 prod 实测（是之前几轮的总和）。
不用它的话，靠连续探测往往永远差几秒 —— 因为别人在反复刷新那个窗口。

### 反例（不要做）
连续快速重复调用同一个 `check_correlation` —— 既浪费调用，又经常刚好差 1–5 秒错过。

---

## 三、OS daily rank：最容易被忽略的一环

💬 用户口径：**没有 OS daily rank，哪怕 alpha 做出来收益也起码缩水 80%。**

✅ 我这边能确认的事实：本项目的 14 条 alpha **全部是 `UNSUBMITTED`**，`self` 池只有 16 条 OS alpha ——
也就是说在提交之前，这些 alpha 的 OS 收益是 **0**，一切都只是账面。

**推论**：
1. **早交 > 晚交**，因为 OS rank 是累积的
2. 主题有截止日期（EUR 主题 11/9–12/6），但 base 收益看的是 OS 历史长度
3. 分批提交时，**别把最好的留到最后** —— 它们需要时间累积 OS

---

## 四、⚠️ 主题倍率：别用过时的表

💬 社区帖子给的排序：`GLB ARC THEME > 3X THEME > 2.5X THEME > 2X THEME`
💬 同 fit 阶层内：`FIT5 > fit2 > fit1(pc0.3) > fit1`

### 但这是 9–10 月的经验，当月不成立

📋 平台公告实况（2026-11 月，我查过消息流）：

| 主题 | 期间 | 倍率 |
|---|---|---|
| **EUR/D1 Risk Handled** | 11/9 – 12/6 | **2X**（另有 3X 两条子路径：RA 子 alpha / 单数据集+未用字段）|
| **GLB/D1 Power Pool Nov'26** | 10/26 – 11/22 | **1X**（条件：GLB、Delay1、AMER Sharpe > 1）|

📋 **ARC 2026 已结束**：比赛期 9/7–10/11，最终榜单 2026-11-10 发布。

**⇒ 帖子里排第一的「GLB theme + ARC」这个组合在 11 月不存在。**
GLB 现在能吃到的是 **1X 主题 + 一个独立的 $15,000 奖池比赛**（80 名，第 1 名 $600，71–80 名 $115）——
那是竞赛奖金，不是 base 倍率，两者要分开算账。

### 操作建议
**每个月初重新查一次 `get_messages`，确认当月主题清单与倍率**，别用上个月的判断布局。

---

## 五、主题 3X 的三条子路径（我实测都走不通，供你参考）

📋 EUR 主题公告写了两个 3X 通道：
- 3X for **Child Alphas of Region Agnostic Alphas**
- 3X for **Single Dataset alphas** that use at least one datafield not yet used

✅ 我的实测结果：

| 通道 | 结果 |
|---|---|
| 单数据集 | 不成立。CROWDING 会把单数据集的 prod 地板抬到 0.78–0.86（同一 SNR 公式在 RAM 下 0.6926，在 CROWDING 下 0.7834）|
| RA 子 alpha | 本环境走不通。14 次 `type=REGION_AGNOSTIC` 模拟全部 CANCELLED 且无错误文本 |
| 主题叠加 | 当月没有第二个 EUR 主题可叠 |

⇒ 本项目最终交付的全部是 **2X**。
