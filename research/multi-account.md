# 多账号与多目标管理的数据模型调研

票据：#32（wayfinder:research）。调研日期：2026-12-10。方法：只读源码盘点（master 7e57bfc），未改代码、未触真实站点。结论前置，证据均带路径行号。

## 结论速览

当前工具是单操作者、单登录态、单队列、进程级单实例：一个 operator 账号登录一个浏览器 profile，抓取任意目标账号的帖子进同一条队列，提交侧逐条确认后串行发出。做「多账号」有两层含义，必须分开：

1. **多目标账号（抓谁）**——低成本、已有地基：抓取参数每请求已带 account/days，tasks 已有 source_uid 列，去重键已是全帖 stable_id。补一个目标登记表 + 按目标筛选/计数即可，不动提交链路。
2. **多登录账号（用谁提交）**——高成本、高风险：登录态只有一个（共享 session cookie 文件 + 两个 profile），单实例互斥体与单队列状态机都是为单登录态写死的。多登录等于多进程/多数据根，等于把「单实例」假设拆掉，安全门禁（间隔≥60s、每日上限、暂停）都要按账号重新定义。不建议下一步做。

建议下一轮只做第一层（多目标登记与按目标管理），多登录账号明确排除在范围外，待出现真实第二登录态需求时另开地图。

## 现状表

| 面 | 现状 | 证据 |
|---|---|---|
| schema | schema_migrations 版本 1/2/3；tasks 含 source_uid/published_at/source_text/repost_of/proposal_confidence/proposal_notes（v2）、dismiss_reason（v3）；submission_attempts、queue（单行 id=1：paused/last_submit_at）、task_events（append-only 触发器禁止 UPDATE/DELETE） | core.py:181-230（DDL）、:253（v2 加列）、:265（v3 重建表） |
| 去重 | 双入口都按 stable_id 全局查最新一条，命中即返回旧任务、不新建：import_task :441、import_collected :504；无 stable_id 时 import_task 按 original_url 兜底 | core.py:441、:504 |
| 提交计数 | successful_between 按本地日界全队计数，达 daily_limit（默认 100）在 execute 前 set_paused(True,"daily_limit")；间隔 interval_seconds 默认 60 查 queue.last_submit_at | core.py:871、:1095、:1341-1342、:1429-1432 |
| 登录态 | 提交与抓取共用同一 cookies_path（data/session/weibo-cookies.json）；两个 Chromium profile 分离（chromium-profile 提交用 / collector-profile 只读抓取） | app.py:353、:360、:368 |
| 数据根 | default_data_dir：WEIBO_REPORT_DATA_DIR > frozen %LOCALAPPDATA%/WeiboBatchReport > 项目 data/；migrate_legacy_data 只做整库一次性拷贝 | app.py:49-55、:86 |
| 单实例 | Windows 命名互斥体 Local\ToolkitWeiboBatchReport.SingleInstance，__main__ 入口持有 | single_instance.py:10-11、__main__.py:7,17 |
| 自投诉 | 提交前页面无表单 + 短块提示判定：「无法投诉自己」→ self_report、「该内容已被限制展示」→ already_restricted，均 Halted(pause=True)，在点击前 | weibo_adapter.py:46,50,435-442,448 |
| 采集参数 | /api/collect 每请求带 account（resolve_uid 校验）+ days（1-365）+ default_type；collect_account(account, days=) 逐帖 import_collected(source_uid=post.author_uid) | app.py:475、collector.py:60、core.py:1192,1276 |
| UI 状态 | /api/state 一次性下发全部 tasks + paused/last_submit_at/interval/daily_limit/mode/image_suffixes，前端按状态筛选 | app.py:411 |

## 冲突点（多目标）

- 去重是全局的：同一帖被两个目标抓到只建一条任务，source_uid 取第一次抓到的帖子作者。做多目标后需要决定：按 (目标, stable_id) 复合去重（同一帖可为两个目标各有一条任务），还是保持全局一条并在任务上记多来源。推荐复合键——两个目标是两个独立投诉意图，材料与确认状态不应互相覆盖；但这意味着 tasks 需要 target_id 列，UNIQUE 从 stable_id 索引改为 (target_id, stable_id) 逻辑唯一（应用层查重即可，不必上 DB 约束）。
- 每日上限与暂停是全局单行 queue：多目标同队提交时，100 条/日与 paused 对所有目标共享。这对多目标是正确语义（风控按登录账号算，不按目标算）；但 UI 若按目标切换视图，暂停状态必须全队一致，不能出现「这个目标暂停、那个目标继续提交」的假象。
- 证据目录与 artifact_dir 是数据根单例（app.py:375 artifacts/），取证图命名 collected-<id>-<seq> 已按 task_id 区分，多目标无需改目录结构，只需按任务归属查询。

## 冲突点（多登录）——否决项

- profile 与 cookie：提交/抓取共用同一 cookies_path，四处构造写死同一路径（app.py:353-373）；两个登录态需要两套 profile+cookie+互斥体名，__main__ 的单实例直接挡死并行。
- 安全门禁语义：间隔/日限/暂停都在 queue 单行上；多登录下必须改为 per-account 队列行，且「暂停全部」与「暂停单个」要区分，submitted 计数要按账号分开。工作量约等于把状态机按账号分区重写一遍。
- 结论：多登录不进下一轮。真需要时改为「多数据根多进程」（每个登录态一份安装目录/env 数据根），而不是一个进程多账号轮换——后者会让互斥体、cookie 互踩与暂停语义全部失守。

## 实体关系建议（schema v4，仅多目标层）

- 新增 targets 表：id、uid、label、days、created_at；tasks 加 target_id 外键（旧行回填到默认目标「未登记」）。
- 去重：应用层按 (target_id, stable_id) 查最新一条；stable_id 为空时 URL 兜底不变（import_task 手工导入无目标时 target_id 可空并归默认目标）。
- queue 保持全局单行不变：间隔/日限/暂停按登录态全局，多目标共享——文档明记这是有意设计，不是缺口。
- UI：目标下拉筛选（全部/某目标）+ 顶部计数按目标分组；/api/state 增加 targets 数组与按 target 过滤参数，默认仍全量以免破坏既有脚本。

## 迁移路径

1. v4 迁移仿 v3 的 _migrate_v3 模式（独立连接、关外键、重建 tasks 加列、回填默认目标、外键检查）——core.py:347 有现成范式可抄，不必新造机制。
2. import_collected 增加 target 参数（默认 None=未登记目标），collect_account 签名保持不变、从 collector 目标参数透传 target_id。
3. 不动 previous_task_id/unlock_repeat 链路：重复举报解锁仍按任务链，与目标无关。

## 未决项

- 同一帖跨目标时，人工确认后的材料是否互相提示（「已在另一目标确认过」）——建议下一轮只做只读提示，不做自动同步。
- 目标删除语义：只允许停用（enabled=0），不删 tasks，避免证据链断裂；本调研不拍板 UI。

## 建议切片

下一轮实施最小切片：targets 表 + v4 迁移 + collect 时登记目标 + UI 按目标筛选与计数。验收：既有用例全绿、v3→v4 副本迁移后 79 行任务数不变且外键检查通过、多目标同帖双任务各一份材料。