# WorldQuant BRAIN 顾问 Agent 知识库

> 私有资料：仅供当前顾问本人研究和本地 Agent 使用。不得将 BRAIN 的 Alpha、代码、PnL、数据字段、数据集、平台文档或论坛内容发布到公开仓库、社交平台或其他第三方渠道。

- 建档日期：2026-09-15（Asia/Shanghai）
- 数据来源：当前账号的官方 BRAIN API、顾问排行榜、官方 Learn/FAQ、用户指定的中文论坛置顶 01–05 及其近期链接文章
- 证据口径：明确区分“官方规则”“账号实时数据”“论坛经验”“推断/设计建议”
- 安全口径：本文不记录邮箱、密码、JWT、Cookie、完整 Alpha 表达式或论坛大段原文

## 1. 当前结论

当前账号不是从零开始，而是一个“有较大历史研究池、已有提交基础，但 2026 年中断、组合集中且收入权重为零”的恢复型账号。

最重要的赚钱问题依次是：

1. 从 2026 Q4 开始恢复稳定而非盲目的提交节奏，先满足 Quarterly Payment 的 20 个不同提交日资格。
2. 将官方 Value Factor 从平均水平 `0.5` 向上提升。
3. 改善当前为 `0` 的 Weight Factor。
4. 降低平均 Production Correlation；当前 `0.6348` 已较接近 `0.7` 门槛。
5. 打破 IND/D1 和 Price Volume 的历史集中，扩大 Region × Delay × Category 覆盖。
6. 在 Regular Alpha 之外建立独立的 SuperAlpha 和 Osmosis 组合路线。

未来 Agent 不应是随机表达式生成器。正确方向是：有经济假设、有状态、可恢复、保存失败证据、逐层筛选、以组合边际贡献为目标，并在提交前保留人工批准。

## 2. 当前账号基线

### 2.1 身份与研究池

以下均为 2026-09-15 的账号只读数据：

- 国家/地区：CN
- Onboarding：`CONSULTANT_APPROVED`
- 账号状态：approved、verified
- 等级：GOLD
- 账号创建：2025-08-03
- OS Alpha：120 个
- 近 12 个月 OS Alpha：55 个
- 2026 年至今 OS 提交：0 个
- 可见 IS Alpha：至少 10,000 个（接口计数上限）
- 隐藏 IS Alpha：584 个

注意：不能将“可见至少 10,000”和“隐藏 584”简单相加成精确 IS 总数。恢复研究时应先索引、去重和筛选旧结果，不能直接全量重跑。

### 2.2 官方顾问排行榜指标

官方位置：[Consultant Leaderboard](https://platform.worldquantbrain.com/competition/consultant)

2026-09-04 的站内公告说明，本轮 Value Factor 使用截至 2026-07-31 的此前三个月 Alpha 和 SuperAlpha：

- `valueFactor = 0.5`
- `weightFactor = 0`
- `dataFieldsUsed = 54`
- `submissionsCount = 43`
- `meanProdCorrelation = 0.6348`
- `meanSelfCorrelation = 0.5173`
- `superAlphaSubmissionsCount = 0`

解释：

- 官方资料给出的 VF 范围是 0–1，平均值约为 0.5；当前 VF 处于平均基线。
- Weight Factor 为零是当前最直接的收入短板。
- 平均 ProdCorr 虽低于 0.7，但安全余量不大；继续提交同模板、同数据、同塔变体可能恶化组合独特性。
- SA 提交为零，说明 SuperAlpha 收入和组合增强路线尚未启动。

### 2.3 Pyramid 分布

- Pyramid API 返回 211 个 Region × Delay × Category 组合。
- 当前非零组合仅 14 个，覆盖约 6.6%。
- Pyramid 统计共计入 80 个 Alpha。
- IND/D1：65/80，占 81.25%。
- USA/D1：15/80，占 18.75%。
- IND/D1/Price Volume：32/80，占全部的 40%。
- 其余较多的组合包括 USA/D1/Option 10、IND/D1/News 8、IND/D1/Model 5。

Pyramid 接口带日期和不带日期的返回相同，推测其日期过滤可能被忽略；当前数据应视为快照，不能当作精确的历史时间序列。

### 2.4 当前 Dynamic Pyramid Multiplier

Multiplier 是当前 Base Payment 的激励信号，不是 Alpha 质量或真实 VF 的替代指标。

2026-09-15 的突出方向：

- DEU/D0/Sentiment：2.0（当前唯一 2.0）
- CHN/D0/Fundamental：1.9
- CHN/D1/Other：1.9
- JPN/D0/Sentiment、Analyst、News：1.9
- DEU/D0 多个类别：1.9
- GBR/D0 多个类别：1.9

Agent 应把 multiplier 当作候选队列的软权重，每日刷新；不能为了倍率牺牲经济逻辑、数据历史长度、OS 稳定性、相关性或可投资性。

### 2.5 付款与消息

- 历史 Base Payment：USD 44.51，共 24 条记录
- 2026 年 Base Payment：USD 0
- Other Payment：USD 100，共 1 条记录
- 站内消息总数：352
- 最近读取的 20 条消息全部未读

近期重要更新：

- 2026-09-04：Value Factor 更新
- 2026-09-09：`vector_neut` 向所有顾问开放
- 2026-09-11：新增 GLB/D1 Risk Handled Crowding Factors / Fast Factors Theme
- 2026-09-14：停止顾问向 `ILLIQUID_MINVOL1M` universe 提交
- 多条 Osmosis allocation 提醒

Agent 在每次研究会话启动时，应先读取最新 messages、settings、operators、datasets 和 multipliers，避免使用已经失效的规则。

## 3. 收入机制

### 3.1 Base Payment

官方参考：[How can you earn more Base payment?](https://support.worldquantbrain.com/hc/en-us/articles/4672184130455-How-can-you-earn-more-Base-payment)

官方材料将 Base Payment 的影响因素分为：

1. Quantity
2. Quality
3. Value Factor
4. Self-Growth

已确认的提高方向：

- 保持稳定的高质量提交，而非短期集中补量。
- Alpha 在 sub-universe 或 super-universe 尽量保留至少 70% 的 Sharpe。
- Turnover 尽量低于 30%。
- Margin 尽量高于 4 bps。
- 不得为了通过相关性测试加入噪声或故意破坏 Alpha 表现。
- 使用简单、合理、可解释的参数，例如常见时间尺度 5、20、60、120、252。
- 提高数据、操作符、Region、Delay、Category 和 PnL 风格的多样性。
- 使用 Theme/Dynamic Pyramid Multiplier 提高 Base 的 Quality 部分。

官方未披露 Quantity、Quality、VF、Self-Growth 到美元金额的完整精确映射。社区关于“四项加总后做分位排名”的说法只能视为经验解释。

Theme 只影响 Base Payment 的 Quality，不直接影响 Quarterly Payment：

- [Does the Theme affect my quarterly payment?](https://support.worldquantbrain.com/hc/en-us/articles/6314751547159-Does-the-Theme-affect-my-quarterly-payment-Can-I-still-get-high-quarterly-payment-if-I-miss-a-Theme)

### 3.2 Value Factor

官方参考：[What is the Value Factor?](https://support.worldquantbrain.com/hc/en-us/articles/11591947651607-What-is-the-Value-Factor)

官方能够确认的定义：

- VF 范围为 0–1，官方材料称平均值约为 0.5。
- VF 是近期新提交 Alpha 和 SuperAlpha 组合在隐藏 OS 区间的表现。
- 它综合考虑单体表现、近期提交的多样性、相对于自己历史提交和其他顾问提交的独特性。
- VF 同时影响 Base Payment 和 Quarterly Payment。
- 官方没有公开精确计算公式。

当前公告比旧 FAQ 的时态更可靠：2026-09-04 的刷新使用截至 2026-07-31 的前三个月数据。后续应以每次站内更新公告和 leaderboard 的实际窗口为准。

提高真实 VF 的方向：

- 优先高质量 Single Dataset/Atom，但不能为了标签提交低质量 Alpha。
- 同时检查 10 年 IS、Last 2Y、逐年 PnL、隐藏 Test Period、sub-universe 和跨 region 稳定性。
- 避免短历史、少样本造成的虚高 Sharpe。
- 关注新 Alpha 对已有个人组合及 BRAIN pool 的增量贡献，而非只看单体 Fitness/Sharpe。
- 真实 PnL 相关矩阵优先于 Pyramid 标签；不同 Pyramid 仍可能高度相关。
- 不要为追求每日数量提交明显不稳的 Alpha。

### 3.3 `wqb-mcp` 的 trendScore 不是官方 VF

`value_factor_trendScore` 是 MCP 作者实现的代理诊断指标：

```text
S_A = Atom/Single Dataset Alpha 占比
S_P = 已覆盖 Pyramid 数 / 当前 Pyramid 总数
S_H = 各 Pyramid 分布的归一化熵
trendScore = S_A × S_P × S_H
```

用途：观察 Atom 占比、Pyramid 广度和分布均衡是否改善。

限制：

- 不是 WorldQuant 官方 VF 公式。
- 最多读取 500 个 OS Regular Alpha，未分页。
- Alpha 详情查询失败会被静默跳过。
- Pyramid 总数会随平台 multiplier 清单变化，跨期值不一定可直接比较。
- 它没有完整模拟官方对隐藏 OS、ProdCorr、个人历史和顾问池独特性的处理。

当前账号仅覆盖 14 个 Pyramid；以 206 个 multiplier 组合为分母时，`S_P ≈ 0.068`。它只说明广度是明显短板，不能推导真实 VF；真实官方 VF 已由 leaderboard 确认为 0.5。

### 3.4 Quarterly Payment

官方参考：

- [What is the Quarterly Payment?](https://support.worldquantbrain.com/hc/en-us/articles/4702810979351-What-is-the-Quarterly-Payment)
- [How can you earn more Quarterly Payment?](https://support.worldquantbrain.com/hc/en-us/articles/7316141125399-How-can-you-earn-more-Quarterly-Payment)
- [VF 和 Weight 对 Quarterly 的影响](https://support.worldquantbrain.com/hc/en-us/articles/6161094877079-How-much-impact-do-Weight-and-ValueFactor-OS-performance-have-on-a-Quarterly-Payment)
- [Quarterly 偏低的主要原因](https://support.worldquantbrain.com/hc/en-us/articles/6161075815831-Which-component-of-the-score-for-the-Quarterly-Payment-could-have-resulted-in-a-lower-amount-Could-you-provide-any-feedback-to-improve)

当前资格条件：

- 一个自然季度内，至少在 20 个不同自然日各提交一个或以上 Alpha。
- 用于满足资格的 Alpha 不能在该季度内被 decommission。
- 合资格顾问最低可能获得 USD 100；最高档可达 USD 25,000。该区间不是收益保证。

主要计算驱动：

1. 所有 Alpha 和 SuperAlpha 的季度 Average Net Weight。
2. 当季新 Alpha 和 SuperAlpha 的 Value Factor。

官方说明两者对 Quarterly Payment 的影响大致相似。Net Weight 是每天全部 Alpha/SA 的净权重之和，再取季度日均。即使 VF 和 Weight 都为零，只要满足资格，仍可能获得最低档季度付款。

当前账号 Weight Factor 为零，因此只提高 VF 不足以最大化收入；需要同时提高 Alpha 被采用、获得净权重以及进入组合的概率。

### 3.5 中国大陆 2026 付款节奏

官方参考：[2026 Payment dates Mainland China](https://support.worldquantbrain.com/hc/en-us/articles/28325770907415-2026-Payment-dates-Mainland-China)

- Base 按月计算，但发票通常按双月周期处理。
- 累计金额超过 USD 10 才预计生成发票。
- Workday 批准后通常约 10 个工作日到账。
- Q1/Q2/Q3/Q4 Quarterly 公布日期：2026-05-27、2026-08-25、2026-11-24、2027-02-23。
- 对应发票日期：2026-06-30、2026-09-30、2026-12-31、2027-03-31。

截至 2026-09-15，Q3 只剩 16 个自然日。账号 2026 年至今无提交，因此 Q3 已无法从零满足 20 个不同提交日资格。第一个完全可控的收入周期应是 2026 Q4，自 10 月 1 日起规划。

### 3.6 Osmosis

论坛参考：[玩转 Osmosis：最高 2 倍收益放大器](https://support.worldquantbrain.com/hc/zh-cn/community/posts/43002825233687)

论坛文章所述当前机制：

- 至少配置 3 个不同 Region × Delay scope。
- 每个 scope 至少 10 个 Alpha。
- 每个 scope 的 Osmosis Points 必须精确合计 100,000。
- 每周日 23:59 EST 截取分配，随后 7 天用于计算。
- Daily Osmosis Rank 映射到约 1–2 倍 Base Payment 乘数。
- Combined Osmosis Performance 会影响 Genius 季度评估。
- 获得 Osmosis 分配的 Alpha 可能更早获得 Weight。

Agent 的 Osmosis 模块必须使用 Alpha 日 PnL 相关矩阵和组合风险调整表现分配点数，不能简单按单体 Sharpe 排序。当前已知历史组合只有 IND/D1 与 USA/D1 两个非零 Region × Delay，需先准备第三个可靠 scope。

## 4. 顾问提交的官方硬门槛

官方参考：[Consultant Submission Tests](https://platform.worldquantbrain.com/learn/documentation/consultant-information/consultant-submission-tests)

非 CHN 普通 Alpha：

- D1 Fitness > 1.0；D0 Fitness > 1.5
- D1 Sharpe > 1.58；D0 Sharpe > 2.69
- Turnover > 1% 且 < 70%
- 单只股票最大权重 < 10%，并需满足足够的持仓覆盖
- Self Correlation < 0.7；否则 Sharpe 至少比相关 Alpha 高 10%
- Production Correlation 使用相同逻辑，但比较整个顾问池
- 通过 sub-universe、Bias 和 IS Ladder/Check-IS-Sharpe

CHN：

- D1：Sharpe ≥ 2.08、Returns ≥ 8%、Fitness ≥ 1.0
- D0：Sharpe ≥ 3.5、Returns ≥ 12%、Fitness ≥ 1.5
- Robust Universe 至少保留原版本约 40% 的 Returns 和 Sharpe

Single Dataset/Atom：

- 整个表达式只使用一个数据集；允许额外使用 country、exchange、market、sector、industry、subindustry 六个 grouping 字段。
- `inst_pnl()` 和 `convert()` 会被视为使用 `pv1`。
- 不走完整 IS Ladder，而检查 Last 2Y Sharpe：D1 2.38、D0 3.96。
- Turnover < 30% 时，相关 PASS_THRESHOLD 乘以 0.85。

Agent 不能只检查最终 `PASS/FAIL`；必须保存每个检查的名称、实际值、阈值、适用类别和失败原因。

## 5. 置顶 01–05 的定位

1. [01 新顾问入门指南](https://support.worldquantbrain.com/hc/zh-cn/community/posts/43030071187479)：API、收入、Value Factor、Alpha 类型和经验导航。
2. [02 API/模板/wqb/本地检测](https://support.worldquantbrain.com/hc/zh-cn/community/posts/43179259800471)：Machine Alpha、字段/模板、multi-simulate、本地相关性和结果持久化。
3. [03 SuperAlpha](https://support.worldquantbrain.com/hc/zh-cn/community/posts/43208281917591)：Selection、Combination、相关性选择、组合理论和 SA 自动化。
4. [04 高 Value Factor 经验合集](https://support.worldquantbrain.com/hc/zh-cn/community/posts/32032776365079)：高 VF 顾问经验、PPAC、ATOM、三个月组合监控和相关性讨论；已读取全部 58 条评论。
5. [05 AI/MCP 工作流](https://support.worldquantbrain.com/hc/zh-cn/community/posts/43320471694999)：AIAC、MCP、字段/算子/论文/跨地区工作流及多 Agent Skill。

这些帖子大多是索引页，应当用于建立学习路线，不能把“读取索引”误认为“读完索引中的所有文章”。

## 6. 近三个月筛出的重要文章

筛选窗口为 2026-06-15 至 2026-09-15，按主帖发布日期判断。当前 01–05 链接中共确认 6 篇，正文和现有评论均已读取。

### 6.1 [严禁将 BRAIN 内容发布至第三方平台](https://support.worldquantbrain.com/hc/zh-cn/community/posts/43319649278359)

- 日期：2026-09-08
- Agent 必须本地或私有化运行。
- Alpha、代码、PnL、数据字段/数据集、文档、截图和论坛内容不得进入公开仓库或公开平台。
- 论坛评论明确建议已有 GitHub/Gitee 代码立即设为 private。

### 6.2 [玩转 Osmosis](https://support.worldquantbrain.com/hc/zh-cn/community/posts/43002825233687)

- 日期：2026-08-26
- Osmosis 是当前最直接的 Base Payment 放大路线之一。
- 选择和配点必须基于组合 PnL、相关性和分散化，不按单 Alpha Sharpe 简单排序。

### 6.3 [Grandmaster 复盘 Q2 的 224 个 Alpha](https://support.worldquantbrain.com/hc/zh-cn/community/posts/42215210781719)

- 日期：2026-07-25
- 单体质量改善不等于组合边际质量改善：加入 Q2 后累计 PnL 上升，但组合 Synthetic Sharpe 从 15.65 降到 15.27；Q2 cohort 与旧池日 PnL 相关约 0.76。
- 46 个 Power Pool only 中，33 个因 ProdCorr > 0.7，占 71.74%；相关性是主要瓶颈。
- 新增 SuperAlpha 对组合的边际贡献优于继续堆 Regular。
- 字段数与 Sharpe 的 Spearman 相关约 0.03，复杂度不是质量保证。
- High-TVR 候选需要继续检查 After Cost、Investable、Liquid 和 Orthogonal；该案例中 Investable 通过率最低。
- 提交量应均匀拆到各月，避免季度末集中补量。

### 6.4 [论坛 HTML 排版组件](https://support.worldquantbrain.com/hc/zh-cn/community/posts/42215740602135)

- 日期：2026-07-25
- 对因子发现帮助有限，但适合 Agent 报告层：结论、证据、限制和附录分开；平台发布后需回读校验。

### 6.5 [五个 Agent Skill 的完整研究工作流](https://support.worldquantbrain.com/hc/zh-cn/community/posts/42274443124119)

- 日期：2026-07-28
- 建议角色：Orchestrator、Research、Repair、Robustness、Labs Data Analysis。
- 每批实验使用 `primary + ablation + control + variant`，先验证假设。
- 模拟前再次验证 operator 名称、参数签名和适用 scope。
- 稳健性审计未完成时硬阻断属性设置和提交。
- 保存失败记忆，但加入时间/环境衰减，防止永久封死研究空间。
- 数据先验只能决定采样优先级，不能永久硬编码。
- 作者约 280 次模拟、9 个数据集，目标 3 个合格数据集，最后仅完成 1 个；说明工程化不等于自动保证成功。
- 帖子下载包引用了部分不存在的模块/命令，不能原样复制后宣称可运行。

### 6.6 [CNHKMCP QuantFlow 提示词](https://support.worldquantbrain.com/hc/zh-cn/community/posts/42714622464407)

- 日期：2026-08-14
- 内容主要是安装包、启动 Flask 和建立快捷方式，不是成熟的研究方法或 Agent 状态机。
- 结合此前对 `cnhkmcp` 的安全审计，不采用该包；继续使用已审计的 `wqb-mcp`。

## 7. 高 Value Factor 经验的共识

定向阅读过的代表性帖子：

- [VF 0.67 → 0.98 → 0.99](https://support.worldquantbrain.com/hc/zh-cn/community/posts/30933525139863)
- [VF 0.5 → 0.02 → 0.81 → 0.99](https://support.worldquantbrain.com/hc/zh-cn/community/posts/34422872295191)
- [本地 trendScore 分析方案](https://support.worldquantbrain.com/hc/zh-cn/community/posts/34407009062167)

社区经验中可信度较高的共同方向：

- 优先 Single Dataset/Atom，但质量高于标签。
- 从数据集和字段语义出发，先用少量简单模板筛选。
- 对同一数据集先选择代表性 Alpha 测试 neutralization，避免笛卡尔积搜索。
- 不提交历史过短、近年走平、仅靠远年表现支撑的信号。
- 同一热门 Pyramid 内大量相似模板会损害 ProdCorr 和真实组合价值。
- Base pay、multiplier、IS Fitness 都不能单独代表 OS 质量。
- VF 通常呈平台期和阶梯式变化，应按滚动窗口评估，不因单日代理指标改变战略。
- 数量不能替代质量；可以少提交一天，不应强行提交明显不稳的 Alpha。

仍未获得官方答案、不能硬编码的事项：

- 裸字段绿色 check 是否足够进入模板阶段。
- ProdCorr 超过 0.7 时在何种情况下仍值得提交。
- ATOM 标签与 Fitness/组合质量的最佳平衡。
- VF 的精确官方公式。
- 社区提出的固定 `P_MAX=67` 已过时，不能继续使用。

## 8. 顾问 Agent 的目标架构

### 8.1 模块

1. **Platform Monitor**
   - 读取 messages、operators、settings、datasets、fields、multipliers 和活动窗口。
   - 维护规则版本和观察日期。

2. **Account/Portfolio Baseline**
   - 索引 OS/IS Alpha、PnL、年度表现、检查结果、Pyramid、相关性和提交日期。
   - 建立最近三个月滚动组合视图。

3. **Dataset Researcher**
   - 分析字段含义、覆盖率、历史长度、更新频率、分布、缺失和异常。
   - 判断是否满足 Single Dataset/Atom 条件。

4. **Hypothesis Registry**
   - 每个研究方向必须记录经济假设、来源、数据集、预期方向、适用市场和失效条件。
   - Idea 应来自人工判断、论文或可解释的金融机制；自动化负责实现和验证，不负责无约束地产生噪声想法。

5. **Expression Generator**
   - 从简单模板开始。
   - 限制算子深度、字段数量和参数集合。
   - 生成后再次对照实时 operator schema 校验。

6. **Staged Simulator**
   - 阶段 0：字段 × 少量模板，筛掉无信号、低覆盖和异常权重。
   - 阶段 1：只对代表候选测试 neutralization。
   - 阶段 2：有限 group/时序变换和消融实验。
   - 阶段 3：完整稳健性、相关性和组合评估。

7. **Robustness Gate**
   - 检查 10 年 IS、Last 2Y、年度 PnL、Test Period、sub-universe、跨 universe/region、turnover、margin、weight、drawdown 和参数稳定性。
   - Failed RA/PPA、阈值和实际值必须结构化记录。

8. **Correlation and Portfolio Controller**
   - 先做本地 self-correlation 和表达式/字段去重。
   - 对少量最终候选请求平台 ProdCorr，尊重频率限制。
   - 使用 PnL 相关矩阵、相关性簇和增量组合表现评估候选。
   - 同时监控 Atom 占比、Pyramid 广度和分布均衡，但不把代理分数当真实 VF。

9. **SuperAlpha/Osmosis Builder**
   - 与 Regular 挖掘分离。
   - Selection 可考虑相关性图、最大独立集和风险平价。
   - Combination 单独优化。
   - Osmosis 按 scope 构造低相关组合并管理 100,000 点分配。

10. **Submission Gate**
    - 汇总全部官方检查、经济解释、相关性、组合边际贡献和季度提交节奏。
    - 默认只生成提交候选；最终提交需用户明确批准。

11. **Experiment Store / Failure Memory**
    - 保存所有表达式、设置、结果、错误、淘汰原因和来源证据。
    - 去重相同/等价表达式。
    - 对失败证据记录时间、环境、Region 和 Dataset，并允许随规则/数据变化衰减。

### 8.2 推荐状态机

```text
IDEA
  -> DATA_VALIDATED
  -> EXPRESSION_VALIDATED
  -> SCREENED
  -> ROBUSTNESS_PASSED
  -> CORRELATION_PASSED
  -> PORTFOLIO_POSITIVE
  -> REVIEW_REQUIRED
  -> APPROVED_FOR_SUBMISSION
  -> SUBMITTED
  -> OS_MONITORING
```

任一步失败都进入 `REJECTED` 或 `REPAIRABLE`，保存原因；禁止静默跳过失败检查。

## 9. 近期赚钱行动框架

### 2026-09 下半月：准备期

- 不为已经无法满足的 Q3 20 日资格追量。
- 清点 120 个 OS Alpha 和旧 IS 池，建立本地索引、PnL 相关矩阵和失败分类。
- 确认可用 SA、Osmosis、Theme 和 Region 权限。
- 从旧 Alpha 里筛选可用于 Osmosis 的候选，并识别缺失的第三个 Region × Delay scope。
- 设计 Q4 数据集和 Pyramid 研究队列。

### 2026 Q4：第一可控收入周期

- 从 10 月 1 日开始规划至少 20 个不同提交日。
- 提交节奏按月和周均匀分配，不在季度末补量。
- 每个提交必须通过稳健性和组合增量门槛。
- 优先扩展未覆盖 Pyramid，并对当前高 multiplier 方向做可解释的数据可用性研究。
- 建立至少三个可靠 scope 的 Osmosis 组合。
- 单独启动 SA 研究与组合模块。
- 每次 VF/Weight 更新后，回看对应三个月 cohort，而不是只调整最近几天策略。

## 10. 合规和工程硬约束

官方参考：[Consultant Dos and Don'ts](https://platform.worldquantbrain.com/learn/documentation/consultant-information/consultant-dos-and-donts)

- 不公开凭证、Alpha、PnL、字段、数据集、文档、截图或论坛内容。
- 工作区、Git 仓库、数据库、日志和备份均保持私有。
- 使用官方 BRAIN API 完成研究自动化；论坛只做用户明确指定的少量定向阅读，不做定时或全站爬取。
- 遵守 simulation、correlation 和访问频率限制；正确处理 `Retry-After`。
- 自动化用于减少重复工作，不作为无约束 Alpha 思想来源。
- 不添加噪声绕过相关性，不通过参数穷举过拟合。
- 不静默修复非法输入，不将部分结果报告为成功。
- 不自动提交、不自动 decommission、不自动改 Osmosis 分配，除非用户对明确批次授权。

## 11. 已知不可访问或待核验资料

01 收入板块有 21 个实质链接。17 个原链接已完整读取；Osmosis 的原链接返回 403，但相同内容通过有效链接读取。以下三项仍不可取得正文：

- Theme Calendar：旧 tutorial ID 已返回 404。
- PROD 前 Weight / OS 测试时长 FAQ：英文 403、中文 404。
- 香港 2026 付款日期：当前 CN 账号返回 403/404，可能为区域权限。

后续待验证：

- 当前 Genius 等级规则、各等级实时门槛和奖励区间。
- 当前账号是否已解锁 own/non-self/global SuperAlpha，以及各自候选范围。
- Weight 从零提升的实际平台选择反馈。
- 120 个 OS Alpha 的逐个类型、区域、数据集、年份表现和相关簇。
- 旧 IS 池去重后的有效研究资产规模。
- 官方每次 VF 更新的实际滚动窗口是否持续保持三个月且截止上上月底。

## 12. 证据等级

后续 Agent 输出中的每个结论应标注：

- **E1 本机实测**：当前账号 API、实际回测、PnL、检查结果。
- **E2 平台实时数据**：官方文档、messages、operators、settings、multipliers、leaderboard。
- **E3 外部或社区证据**：论坛经验、论文、博客和其他顾问案例。
- **Inference**：由 E1–E3 推导的设计判断，必须注明假设，不能冒充官方规则。

数值、规则、来源和观察日期都必须可回溯；重要结论需要独立的反例检查或消融实验。

## 13. 定向深度阅读补充（2026-09-15）

本轮围绕知识库缺口定向读取 21 个独立页面，全部成功读取正文；按页面去重后共覆盖约 911 条评论。论坛帖子均为社区经验，除明确标出的 Help Center 页面外，不能升级为官方规则。

### 13.1 提交质量、相关性和组合收入

- [到底要交什么样的 Alpha？](https://support.worldquantbrain.com/hc/en-us/community/posts/32226888249239)（2025-09-01，176 条评论）
- [Product Correlation 攻略](https://support.worldquantbrain.com/hc/zh-cn/community/posts/35129651186967)（2025-09-23，112 条评论）
- [Combined Alpha Performance](https://support.worldquantbrain.com/hc/en-us/community/posts/35928620962839)（2025-10-28，106 条评论）
- [为什么低相关性重要](https://support.worldquantbrain.com/hc/en-us/community/posts/35104873705111)（2025-09-22，34 条评论）
- [Daily/Quarterly、OS 和 SA Weight 讨论](https://support.worldquantbrain.com/hc/en-us/community/posts/34396312551959)（2025-08-23，7 条评论）
- [组 SA 时如何选择高质量因子](https://support.worldquantbrain.com/hc/zh-cn/community/posts/32034293019671)（2025-05-12，24 条评论）

共同结论：

- 提交决策不是单指标排序，而是“可交易质量 × 稳健性 × 新颖性 × 对已有组合的增量贡献”。
- 高 Sharpe/Fitness 不代表值得提交；低 ProdCorr 也不代表 Alpha 本身优质。
- Quantity 的价值是形成多样组合和更稳定的估计。盲目凑数会损害隐藏 OS、VF 和组合表现。
- 相关性应既作门控，也作连续惩罚特征。不能只在 0.7 两侧做二元判断。
- 不得用噪声、无经济意义变换或故意降低表现的方式压低相关性。
- 真正的分散来自经济机制、PnL、region、delay、category、dataset、template 和 neutralization 的差异，而不是同一表达式的参数变体。
- Agent 应对 PnL 构建相关网络并按簇选代表，每个簇限制提交密度。

重要纠错：论坛 Combined Alpha Performance 帖中存在“组合 Sharpe 等于个体 Sharpe 算术平均”的错误。正确做法是先聚合各 Alpha 的收益/PnL，再用组合均值、波动率和协方差计算组合 Sharpe。任何 Agent 组合模块都不得使用个体 Sharpe 简单平均代替真实组合计算。

社区帖中关于 ProdCorr 的四年窗口、低于 0.5 即优质、超过 0.7 不获 Weight、长期高相关会封号等表述，没有全部获得官方独立确认。尤其“封号”没有可靠官方证据，不得写入系统判定。

关于 SA 的 Weight 是否回流到底层 Alpha、Alpha 是否可能在 PROD 前获得 Weight、OS 测试具体时长，社区观点互相冲突，原官方 FAQ 又不可访问；这些字段保持 `UNKNOWN`，不得推断。

### 13.2 数据集、字段质量和 Coverage

- [[BRAIN TIPS] 6 ways to quickly evaluate a new dataset](https://support.worldquantbrain.com/hc/en-us/community/posts/11807866133911)（2023-01-20，15 条评论，社区精选）
- [Weight Coverage common issues and advice](https://support.worldquantbrain.com/hc/en-us/articles/19248385997719-Weight-Coverage-common-issues-and-advice)（Help Center，页面显示 2026-07-03）
- [如何拯救高 Turnover 因子](https://support.worldquantbrain.com/hc/zh-cn/community/posts/30927669645207)（2025-07-01，24 条评论）
- [本地自相关和 Check Submission 提效](https://support.worldquantbrain.com/hc/en-us/community/posts/28524742174359)（2025-04-08，39 条评论）
- [减少无效回测](https://support.worldquantbrain.com/hc/en-us/community/posts/36248601073175)（2025-11-11，19 条评论）
- [AI 跑数百次仍找不到信号：池塘还是鱼饵](https://support.worldquantbrain.com/hc/en-us/community/posts/39319955780887)（2026-03-26，83 条评论）
- [基于相似字段生成 Alpha](https://support.worldquantbrain.com/hc/en-us/community/posts/35797714275223)（2025-10-22，4 条评论）
- [基于操作符生成 Alpha](https://support.worldquantbrain.com/hc/en-us/community/posts/35591278645015)（2025-10-13，8 条评论）
- [MCP 结合论文实践](https://support.worldquantbrain.com/hc/en-us/community/posts/36221002981271)（2025-11-13，7 条评论）

每个字段进入表达式生成前，必须建立 `FieldProfile`：

- region、universe、delay、dataset、category、field type
- 官方 description coverage 与实际每日 coverage
- long/short instrument count 和权重覆盖
- 数据历史起止、缺失连续段、更新时间/频率
- 非零比例、边界、分位数、离群、偏度、单边/双边、离散/连续
- 是否需要 vector 聚合，以及允许的 grouping
- 观察日期、平台版本和探针表达式

字段诊断时可使用简单探针，但必须明确其含义：

- `field != 0`：观察非零覆盖。
- `ts_std_dev(field, N) != 0`：用多个合理窗口推断变化频率。
- 长窗口中位数、绝对值阈值和缩放探针：观察中心、边界和分布。
- 诊断阶段若使用常数信号且 Neutralization 非 None，常数可能被中性化为零，因此诊断 setting 必须受控。

官方 Weight/Coverage 页面确认：

- 单一股票权重不能超过 book size 的 10%。
- 多头或空头任一侧持仓数量低于约 10、总数低于约 20 时容易触发覆盖失败。
- 应查看 coverage 时间序列，特别是历史开头的异常低覆盖。
- Backfill 窗口应由真实更新频率支持；不能用巨大窗口掩盖低质量数据。
- 离群或分布失衡可尝试 rank、group_rank、log、scale 或 zscore，但必须保留经济解释。
- 多种合理处理仍不能解决覆盖问题时，应放弃该字段或 Idea，而不是无限修补。

### 13.3 无效回测、去重和黑名单

社区常见无效字段证据包括：资源错误、`is_nan` 行为近似常数、PnL 全零、两个字段的 PnL 几乎相同。不能把特定历史 USA 样本永久升级为全局黑名单。

黑名单记录必须包含：

- region、universe、delay、dataset、field
- 观察日期、平台/数据版本
- 失败类型、错误文本和复现次数
- 探针表达式和 setting
- 失效/重新验证日期

表达式去重分两级：

1. **精确等价**：只有平台语义已验证时，才可用 AST canonicalization 消除交换律等价，如部分 `add/multiply/min/max/and/or`。
2. **近似等价**：`corr/covariance`、`vector_neut`、代数变形、窗口变化等只能进入相似簇，不能硬删除。社区实测 `a-b` 与 `-(b-a)` 也未必产生完全相同的平台结果。

Agent 必须保存表达式的原始形式、标准化 AST、语义 hash 和实验结果；不能仅凭字符串相似判重。

### 13.4 本地相关性与官网检查

社区提效流程通常是：先排除已有平台 FAIL、flat/异常 PnL、低覆盖、短历史和同字段高相关簇，再请求 SelfCorr 和 ProdCorr。

本地 PnL 相关性计算：

- 平台返回累计 PnL 时，应先取 daily difference，再计算相关性。
- 不应使用累计 PnL 的 `pct_change` 代替每日 PnL。
- 必须确认选择的是当前常规 PnL 列，而非错误的 recordset/辅助列。

本地 Pearson 与平台相关性可能存在明显偏差，Alpha List 与 Check Submission 显示也可能不同。因此：

- 本地相关性只用于排序、聚类和预筛。
- 在平台阈值附近设置灰区，不做本地硬拒绝。
- 最终 SelfCorr、ProdCorr 和 Submission 结论必须来自当前官网接口。
- 相关窗口和阈值从实时规则层取得，不能照抄论坛里的固定四年或固定阈值实现。

### 13.5 Turnover 修复

社区常用粗略关系 `return ≈ turnover × margin` 只能作为诊断直觉，不是官方公式。

可能的有限修复手段包括 decay、`trade_when`、`target_tvr`、`hump`、`delta_limit` 等平滑或限变方法。正确流程是：

1. 保存未经修复的 baseline。
2. 先判断换手来自真实快速信号，还是缺失、离群、噪声和不必要的重新排序。
3. 根据原 turnover 区间选择少量修复候选，不生成几十个笛卡尔积变体。
4. 比较 gross/after-cost、Sharpe、Fitness、Returns、Margin、PnL 形态和 Realization Horizon。
5. 对参数邻域、年度表现和 sub-universe 重新验证。
6. 如果降低 turnover 同时破坏信号逻辑或费后质量，则拒绝该修复。

目标不是 turnover 越低越好，而是信号兑现速度、调仓速度和交易成本相匹配。高 turnover、慢兑现的候选应重点审查；低 turnover、快兑现也可能错过主要收益窗口。

### 13.6 AI 搜索失败与停止条件

高频失败模式：

- 模板和字段经济含义错配。
- 大量变体来自同一结构，信息量和多样性很低。
- LLM 贪心地在局部参数附近反复搜索。
- 无法区分“字段无信号”和“表达式实现错误”。
- 只挑大量试验中的偶然尖峰，形成多重试验过拟合。
- 用更多 token 和模拟次数替代研究假设。

建议每个研究 arm 采用阶段预算：

```text
PROBE -> CALIBRATE -> PIVOT_ONCE -> EXPAND or STOP
```

- `PROBE`：单字段/少模板探针，确认字段和方向是否有信号。
- `CALIBRATE`：一至两轮有限参数或 neutralization 对照。
- `PIVOT_ONCE`：若失败，至少进行一次结构性转向，而非只改窗口。
- `EXPAND`：只有均值、上限、通过率、离散度和 operator-family 多样性共同给出证据时扩展。
- `STOP`：达到预算且结构性转向仍无证据时停止，保存 anti-pattern。

论坛作者的固定统计阈值、所谓 95% 判断准确率和每日约 500 次回测出 1 个 RA 都是单人历史回顾，不能直接硬编码。由于同模板表达式高度相关，普通独立样本 t 检验也不可靠。未来应按 canonical cluster/seed 分层抽样或 bootstrap，并在本账号历史数据上校准。

### 13.7 表达式生成与论文路线

LLM 生成表达式后必须经过：

- 当前 operator allowlist
- arity、参数类型、keyword 和可用 region/delay 检查
- data field 存在性、类型和 dataset 归属检查
- vector 字段先通过合法 `vec_*` 聚合为 scalar
- grouping 字段和 neutralization 的兼容检查
- AST 解析、复杂度预算和未知标识符拒绝

相似字段替换应优先同 dataset，并按 description 和经济语义匹配，而不是只比较字段名字。第一轮只替换一个组成部分，保留其他 setting，得到可比较基线。

论文路线必须记录论文假设、预期方向、horizon、condition 和失效机制。实验顺序是：

```text
单信号 baseline -> 论文核心组件 -> 每次增加一个组件 -> 窗口/符号/平滑 -> 完整稳健性
```

论文只提供经济假设，不能替代 BRAIN 环境中的 coverage、中性化、交易成本、相关性和 robust 验证。

## 14. SuperAlpha、跨区域和稳健性补充

### 14.1 阅读来源

- [SuperAlpha 入门手册](https://support.worldquantbrain.com/hc/zh-cn/community/posts/34018758785303)（2025-08-08，44 条评论）
- [组 SA 时如何选取高质量因子](https://support.worldquantbrain.com/hc/zh-cn/community/posts/32034293019671)（2025-05-12，24 条评论；已在上一组计数）
- [稳定产出 own 三五 SA 架构](https://support.worldquantbrain.com/hc/zh-cn/community/posts/35480270155543)（2025-10-10，128 条评论）
- [根据 GLB Alpha 迁移其他地区](https://support.worldquantbrain.com/hc/zh-cn/community/posts/35239747718679)（2025-09-27，10 条评论）
- [IND Robust Universe Sharpe 优化](https://support.worldquantbrain.com/hc/zh-cn/community/posts/36617664667159)（2025-11-27，25 条评论）
- [风险中性化指南](https://support.worldquantbrain.com/hc/zh-cn/community/posts/35954596858903)（2025-10-29，25 条评论）
- [单数据字段挖掘](https://support.worldquantbrain.com/hc/zh-cn/community/posts/27319802497687)（2024-10-29，21 条评论）

### 14.2 SA 候选池与组合

SA 分为 Selection 和 Combo 两层。Agent 应先估算 Selection 能选出的池规模，再使用 SA 模拟额度。

候选池至少记录：

- own/not-own 和账号权限范围
- User/Consultant 生命周期
- region、delay、universe、neutralization
- classification、category、dataset/field/operator count
- turnover、margin、long/short count
- self/prod correlation
- submission date、tag/color、本地研究簇
- Performance Comparison、PnL 和稳健性结果

社区共识：

- 先区分 own/not-own，再控制复杂度、相关性和分散，最后做表现筛选。
- 不直接按历史 Sharpe/Returns 选最高的一组，避免历史拟合。
- Turnover、long/short、category、tag 更适合分层抽样，不宜设极端单调阈值。
- Combo 从等权 baseline 开始，再证明复杂权重是否有增量。
- 帖子建议不给组成 Alpha 负权重，但这属于社区实践原则。
- 社区“Fitness > 5、Sharpe > 5、ProdCorr < 0.5”的“三五 SA”只是非正式标杆，不是官方提交规则。
- `combo_a` 不同 mode 的经济含义在帖子中被明确标为猜测，Agent 不得当成事实。

复杂权重函数必须 clip 和 normalize。禁止直接使用类似 `1/(turnover*correlation*long_count)` 的形式，因为任一分母接近零都会造成权重爆炸。Selection 阈值也必须做邻域扰动测试。

### 14.3 SA 任务工程

原社区代码存在成功/失败共用状态、多线程共享 session、无幂等键、无租约和无限网格等问题，不能直接复制。

建议任务状态：

```text
PENDING
RUNNING
SUCCEEDED
FAILED_RETRYABLE
FAILED_FINAL
SKIPPED_INVALID
```

要求：

- 幂等任务键和租约，防止重复模拟。
- 明确失败原因、有限重试和恢复点。
- 生成网格后先去重、预算排序和 Selection dry-run。
- 本地维护 cluster/tag 分组；随机修改平台颜色会改变账号属性，默认禁止。
- own RA 池质量和多样性不足时，SA 无法弥补底层缺陷。

### 14.4 跨区域迁移

跨区域迁移的是经济机制，不是字段名字：

1. 分离原 Alpha 的经济假设、核心字段和算子骨架。
2. 根据数据来源映射目标区域，例如 APAC→ASI、EMEA→EUR、AMER→USA。
3. 优先目标区同 dataset；否则按 category、字段语义、coverage、历史长度和使用度找替代。
4. 候选字段池控制在约 3–8 个。
5. 第一轮只改变 region/field，保持 decay、delay、neutralization 等变量可比。
6. 优胜者再做至多两轮有经济意义的算子调整。
7. 保存字段映射、Simulation ID、指标、失败检查和调整历史。

泛化失败同样是证据，可帮助区分全球机制、区域特有机制和数据供应商差异。相同 dataset 不保证目标区存在相同字段或足够 coverage。

### 14.5 IND Robust Universe 修复

社区提出以距阈值约 0.1 作为“局部修复或重构”的分流经验，这不是官方阈值，只能配置为 heuristic：

- 差距很小：允许有限局部修复。
- 差距明显：优先重构信号，不无限微调。

建议顺序：

1. 保存 baseline 和全部 checks。
2. 调整有数据含义的 backfill/时间窗口。
3. 尝试与信号类型匹配的 neutralization。
4. 必要时加入少量标准化或稳定处理。
5. 最后才微调 winsorize、power 和 decay。
6. 选择算子更少、解释更清晰且其他指标未恶化的版本。

Robust 修复成功仍不代表可提交；社区代表案例最终仍因相关性过高没有提交。

### 14.6 Neutralization 实验

论坛讨论过 FAST、SLOW、SLOW_AND_FAST、CROWDING、STATISTICAL、REVERSION_AND_MOMENTUM 等风险中性化。实际支持列表必须从当前 region/delay settings 实时获取。

- Neutralization 是小规模对照实验维度，不是让单个指标勉强过线的旋钮。
- 低 turnover 可把 SLOW 作为候选起点；高 turnover 可把 FAST/SLOW_AND_FAST 作为候选起点，但都不是全局规则。
- 必须同时比较 Sharpe、Fitness、Margin、Turnover、Robust、ProdCorr 和计算成本。
- Neutralization 效果明显依赖 dataset 和信号；不能把某一种永久绑定 Fundamental、Momentum 等类别。
- SLOW_AND_FAST 在 GLB 可能更耗资源，应先小批量验证。

### 14.7 单字段研究路线

优先字段特征：经济含义独立、历史足够长、实际 coverage 稳定、不是已经高度拥挤的同质字段。社区“long/short 两侧至少 50”只是个人过滤线，应通过本账号数据校准。

推荐漏斗：

```text
dataset metadata
-> field profile
-> 少量时序预处理
-> 表达式/相关性分簇剪枝
-> group 横截面处理
-> 有机制时才进入第三阶段
-> 按失败原因有限修复
```

Alpha 的 tag、name 和本地分类会影响后续 SA 候选池质量，应从最初研究阶段保持结构化。

## 15. Agent 决策规则升级

在第 8 节架构基础上，统一漏斗升级为：

```text
CAPABILITY_CHECK
-> POOL_HYGIENE
-> RESEARCH_HYPOTHESIS
-> FIELD_PROFILE
-> FIELD_OR_REGION_MAPPING
-> EXPRESSION_GENERATION
-> AST_AND_TYPE_VALIDATION
-> EXACT_DEDUPLICATION
-> LOCAL_SCREENING
-> SELECTION_DRY_RUN
-> BUDGETED_SIMULATION
-> FAILURE_DIAGNOSIS
-> LIMITED_REPAIR
-> ROBUSTNESS_AUDIT
-> LOCAL_CORRELATION_CLUSTERING
-> OFFICIAL_CORRELATION_CHECK
-> PORTFOLIO_INCREMENT_TEST
-> HUMAN_REVIEW
-> STOP_BEFORE_SUBMIT
```

每个候选最终只能得到三种建议：

- `SUBMIT_CANDIDATE`：通过硬检查，组合有增量，等待人工批准。
- `OBSERVE_OR_REPAIR`：存在可解释、有限修复空间，尚不可提交。
- `REJECT`：硬检查失败、证据不足、过拟合或对组合无增量。

每个决定必须附带：

- 规则版本与实时平台快照
- 经济假设和来源
- 实验预算与已尝试次数
- 全部硬检查值及阈值
- 本地/官网相关性及灰区说明
- 加入前后真实组合指标
- 决策原因、反证和不确定项

## 16. 新增知识对当前账号的影响

当前 `meanProdCorrelation = 0.6348`，下一批 Alpha 不能以“低于 0.7 即可”为目标。应主动降低新候选的相关性分布，同时拒绝低相关但低质量的信号。

建议下一步在不模拟的前提下先完成：

1. 对 120 个 OS Alpha 获取 PnL、类型、region/delay/category 和检查结果。
2. 将累计 PnL 转为 daily PnL，构建相关矩阵和相关簇。
3. 按费后质量、年度/近期稳定、参数稳定、Pyramid 和相关簇筛选 RA 池。
4. 测算每个候选对当前组合净 Sharpe、波动和 drawdown 的真实边际贡献。
5. 确认当前账号可用的 own/not-own SA 权限和最小 Selection 数量。
6. 形成多个风格不同的 SA/Osmosis 候选池，先运行 Selection dry-run，不立即模拟。
7. 以旧 IS 池校准 FieldProfile、失败黑名单、本地相关性灰区和研究 arm 停止条件。

这一步会把“论坛经验”转化为本账号自己的 E1 实测阈值，是实现顾问 Agent 之前最重要的数据准备。
