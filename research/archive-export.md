# 归档导出与历史队列清理调研

票据：#33（wayfinder:research）。调研日期：2026-12-10。方法：只读源码 + data/report.sqlite3 现场计数（只读连接）。结论前置，证据带路径行号。

## 结论速览

工具目前**没有任何导出/归档端点**：app.py 路由清单里没有 export/archive/backup（:429-732 仅两个文件取回 GET）；csv 只用于入站导入解析（app.py:1,174）。历史台账本身很全：tasks 全字段 + submission_attempts（24 行）+ task_events（364 行，触发器禁改禁删）+ queue 单行，当前 79 条任务（submitted 18 / dismissed 60 / failed 1）。

建议下一轮做**只读导出**（JSON 全量快照 + CSV 任务表），不做清理删除：task_events 的 append-only 设计就是审计命根，清数据等于毁证据链。真要「瘦身」也只做终态任务的导出后软归档标记，不物理删行。

## 可导出字段清单

| 表 | 字段 | 说明 |
|---|---|---|
| tasks | id, original_url, stable_id, canonical_url | 目标定位 |
| tasks | report_type, explanation, evidence, material_hash | 投诉材料终版 |
| tasks | state, previous_task_id, unlock_reason | 状态与重复举报链 |
| tasks | receipt_id, error_code, dismiss_reason, unknown_reviewed_at, submitted_at | 结果侧 |
| tasks | source_uid, published_at, source_text, repost_of, proposal_confidence, proposal_notes | 抓取与拟定审计 |
| submission_attempts | id, task_id, attempt_no, started_at, clicked_at, finished_at, outcome, error_code, evidence_path | 提交台账（24 行） |
| task_events | id, task_id, event_type, created_at, details_json | 事件流（364 行，append-only） |
| queue | paused, last_submit_at | 导出时点状态 |

DDL 证据：core.py:185-230（四表）、:253（v2 列）、:265（v3 任务表全列）。

## 格式取舍

- **JSON 全量快照（推荐主格式）**：四表嵌套导出，带 schema_version 与导出时间；中文/换行无转义问题，导入回灌可直接按 id 对账。缺点：人工翻看不如 CSV 直观。
- **CSV 任务表（推荐副格式）**：只导 tasks，列即上表前四组；中文引号/换行靠 csv 模块标准引用解决（与现有入站解析同库同风格，app.py:174）。适合给人看的清单诉求，但丢 attempts/events 细节。
- **SQLite 整库拷贝（不做端点、只留文档）**：备份语义最全，但把「导出」变成「拷文件」，且 WAL 未落盘时拷贝不一致——本机单用户场景下手工停程序拷贝即可，不值得为它写端点。历史作战数据已有 artifacts/report-before-v3.sqlites 系列备份先例，继续手工即可。

三选结论：JSON 快照 + CSV 任务表两端点，整库拷贝不做端点只写进 README。

## 终态归档策略

- 可归档条件：state ∈ (submitted, dismissed) 且无 submitting/unknown 悬挂；failed 任务保留（可 reopen_failed，清理会断路）。
- 归档动作只做软标记：tasks 加 archived_at 列（v4 与多目标同批迁移），UI 默认折叠已归档；绝不 DELETE 行，task_events 触发器本就禁止删改（core.py:230 后触发器）。
- 归档前置校验：先导出 JSON 快照并校验行数一致，才允许标记归档——防止「清了但没备」。此条建议写进端点逻辑：无最近一次成功导出记录时拒绝归档。

## 导入回灌

不做。理由：重复举报的合法路径是 unlock_repeat + previous_task_id 链接（core.py:971），回灌导入会绕过这条链与 material_hash 校验，审计上反而更乱。若未来需要跨机器迁移，整库拷贝（停机复制 data 目录）已够。

## 建议切片

下一轮最小切片：GET /api/export.json（四表快照）+ GET /api/export.csv（tasks）+ archived_at 列与折叠展示。验收：空库/现库各导一次、行数与现场计数对账（79/24/364）、中文与换行不破版、既有 274 用例全绿。清理类端点本轮明确不做。