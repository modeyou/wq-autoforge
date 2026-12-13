# Phase 1 交付记录

本地 SQLite 已由 v1 升至 v2。升级前用 SQLite backup 备份至 `data/autoforge.pre-phase1-v1.sqlite`，先在副本验证，再升级本地库。重复打开后 READY 0、REVIEW_B 21、PURE_PPA 0。21 条中 4 条稳健性 REJECT，研究状态 REJECTED；其余 17 条研究状态 REVIEW_B。外键检查无错误，完整性检查 ok。

历史有 16 条可确认单数据集、Regular 与 Power Pool 均 PENDING，另 5 条证据不足，三项 UNKNOWN。历史主题检查缺原始 JSON，未推算倍率。新记录只从 PASS 取命中及倍率，完整保留主题检查原文。常规成品须通过严格 RA 检查并有 Regular 或 Atom 资格；独立的 PENDING 不改写为 PASS。

## 文件清单

以下源文件相对 `src/wq_autoforge/`：

- `brain/client.py`、`engine/scheduler.py`、`engine/worker.py`、`ops/control.py`：默认 6000、零预留、8 槽。POST 明确日限拒单才触发平台停机，保留普通 429 退避、CAPTCHA 与远端恢复路径。未使用仓库没有的活动量接口。
- `db/store.py`：候选迁移、预留事务内查重、纽约日平台标记与回滚。
- `gates/checks.py`、`tracks/_common.py`、`tracks/theme_track.py`、`tracks/pyramid_track.py`、`tracks/super_alpha_track.py`：独立资格、B 档及纯 PPA 分流、严格 35/36、RN 缺失告警、异常否决、Fitness 剪枝和单条候选进步增量。
- `ops/research_memory.py`、`ops/candidate_pool.py`、`web/app.py`、`web/static/index.html`、`web/static/pool.js`：续投排序、候选分层与原始证据展示。
- `engine/refiller.py`、`gates/ast_corrector.py`：Theme 数据集分页、推荐与新鲜度排序、本季未用算子、VECTOR 修正及集中度字段拦截。

根目录：`AGENTS.md`、`README.md`、`config/tracks.json`、本记录。工作区原有 `config/plan.json` 已是 6000，保留其权重、版本和补种设置。

测试文件（相对 `tests/`）：

- `test_b_tier_and_polish.py`、`test_brain.py`、`test_candidate_gates.py`、`test_candidate_pool.py`、`test_config_notify.py`
- `test_expression_gates.py`、`test_pyramid_track.py`、`test_quality_upgrades.py`、`test_refiller.py`、`test_research_memory.py`
- `test_scheduler.py`、`test_store.py`、`test_super_alpha_track.py`、`test_theme_track.py`、`test_web_and_mcp.py`

## 验证

全量 pytest：341 passed，2 条依赖弃用告警，157.96 秒。Node 语法检查和本地候选池三个视图的 HTTP 查询通过。未运行真实回测、修改平台属性或提交 Alpha。

最近四条零耗 SuperAlpha 失败均与同区任务重叠；历史事件仅有 IntegrityError 类名，无约束名。回归测试复现等待槽位期间的同指纹争抢，验证只预留、发送、扣费一次。历史失败未重跑。
