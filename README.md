# toolkit

Windows 本机、单用户、单账号的微博举报辅助工具。当前分支交付 **P4 真实站点适配器**：默认仍是只访问本地 fixture 的本地闭环；显式打开真实模式后，程序按操作者逐条确认的当前一条驱动微博普通投诉表单并保存回执。

## 当前边界

- 服务默认只监听 127.0.0.1，浏览器网络守护默认阻断非 loopback 地址。
- 支持文本/CSV 导入、稳定 ID 去重、材料编辑、逐条确认、暂停/继续、当前一条执行、回执和证据查看。
- unknown 必须人工核对；再次举报必须填写新证据和理由、明确批准，并重新完整确认。
- 使用独立 Chromium profile、单 SessionOwner 和单 worker；不读取系统浏览器配置。
- Windows Local 命名互斥体阻止第二实例创建数据目录、profile 或 worker。
- 每次提交都有 attempt 审计；clicked_at 独立事务提交成功后才允许浏览器点击，点击后异常一律 unknown，禁止自动重放。
- 实际点击至少间隔 60 秒；每个配置时区自然日明确成功 100 条后立即暂停。
- 默认不访问真实微博、不登录账号、不执行真实举报；真实站点访问必须显式打开 WEIBO_MODE=real，真实点击还必须额外打开 WEIBO_REAL_SUBMIT=1。
- 真实模式只使用操作者自己已登录的账号和自己提供的公开微博 URL；不做搜索采集、不并发、不多账号。
- 真实站点普通投诉只有两级可点标签（一级类型 → 具体原因），真实回执是成功页 URL，没有回执编号。
- 抓取只读账号时间线：只认 weibo.com/www.weibo.com/m.weibo.cn 的链接，导航后核对落点 host，滚动预算随追溯期放大，触顶回报“窗口未覆盖完整”。
- 投诉原因拟定默认只用本地关键词规则、不联网；配置 OpenAI 兼容端点后由模型拟定，但类型限定在表单选项内、必须引用正文原文为据，失败一律回退关键词并写明原因。
- 运行数据写入 data/，证据等产物写入 artifacts/；数据库和 API 只使用证据相对文件名，运行文件均被 Git 忽略。

## 环境准备

需要 Windows 和 [uv](https://docs.astral.sh/uv/)。Python 3.12 由 uv 提供，不要求修改系统 Python。

在仓库根目录的 PowerShell 中执行：

~~~powershell
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.lock
~~~

requirements.txt 固定三个直接依赖；requirements.lock 固定本次验证的完整依赖环境。

测试与执行需要 Chromium。程序启动时统一解析一次可执行文件：WEIBO_CHROMIUM_EXECUTABLE 指定的路径优先，否则从 ms-playwright 目录里取现存的最新 chromium 构建（Playwright 只认自己那个版本的构建，依赖升级后那个构建常常缺失而旧版还在盘上，不解析就会每次启动报 “Executable doesn't exist”）；也可用 WEIBO_CHROMIUM_EXECUTABLE 指定 chrome.exe，或安装独立浏览器：

~~~powershell
.venv\Scripts\python.exe -m playwright install chromium
~~~

## 启动与操作

~~~powershell
$env:PYTHONPATH = "src"
.venv\Scripts\python.exe -m weibo_report
~~~

打开 http://127.0.0.1:8000/：

1. 在“抓取账号微博”填入账号 UID 或主页链接，程序读取该账号在追溯期（默认 90 天）内的微博并自动拟定投诉原因；也可继续用“导入 URL”手工粘贴。
2. 展开每条任务的“原文”核对抓取内容、拟定理由、命中规则与关键词；按需改写举报类型、说明和证据，然后逐条确认，或用“确认全部待审任务”一次确认整批（未命中规则、使用默认兜底的建议不参与批量确认，必须逐条核对；真实站点只收图片证据的原因，证据须换成本地图片文件，否则该条按材料不完整跳过）。
3. 点“批量提交已确认”，程序按队列顺序逐条提交，每条都有 attempt 审计、证据截图与回执；遇到暂停条件立即停下，不跳过失败项。
4. 查看 submitted / failed / unknown。unknown 先保存人工核对，再决定是否以新证据解锁再次举报；failed 若是点击前失败（本地环境问题，平台没见到任何投诉），点“退回待审重试”可以让它回到待审，修好后重新确认再提交——点击过的失败一律留在终态。

可选环境变量：

- WEIBO_HEADLESS=1：后台运行 Chromium；默认显示独立浏览器窗口。
- WEIBO_REPORT_DATA_DIR：改变数据库、profile 和证据的根目录。未设置时，开发运行用仓库 PROJECT_ROOT/data；frozen（打包 exe）默认 %LOCALAPPDATA%\WeiboBatchReport，且 exe 同级 data\report.sqlite3 会在新根为空时一次性拷贝迁移（外键/完整性/任务数核对，失败留原地告警，不覆盖不删除）。
- WEIBO_FIXTURE_BASE_URL：改变本地 fixture 服务地址，默认 http://127.0.0.1:8000。
- WEIBO_CHROMIUM_EXECUTABLE：指定 Chromium 可执行文件。
- WEIBO_PORT：改变 loopback 服务端口，默认 8000。
- WEIBO_TIMEZONE：每日限额的 UTC 偏移，例如 +08:00；默认使用系统时区。
- WEIBO_MODE=real：切换到真实站点适配器；默认 fixture。
- WEIBO_REAL_SUBMIT=1：允许真实模式执行真实点击；默认关闭。
- WEIBO_DEFAULT_REPORT_TYPE：抓取时若关键词未匹配，用这个“一级类型/具体原因”兜底；也可在页面上按次填写。
- WEIBO_LLM_BASE_URL / WEIBO_LLM_API_KEY / WEIBO_LLM_MODEL / WEIBO_LLM_TIMEOUT：大模型拟定端点，优先于 data\\llm.json。
- WEIBO_LLM_CONFIG：改用别的模型配置文件；WEIBO_LLM_DISABLE=1 强制只用关键词规则。
- WEIBO_RULES_PATH：自定义关键词规则 JSON，覆盖内置规则表。每条规则是 `{"key", "report_type", "keywords", "explanation", "weight", "image_evidence"}`；`image_evidence: true` 表示该原因在真实站点只收图片证据，确认时必须把 evidence 换成本地图片文件（fixture 模式 .png/.jpg/.jpeg/.webp；真实模式只认 .png/.jpg/.jpeg——webp 不在平台公开的图片名单里，会被拒并提示转码），否则该条按材料不完整跳过。文件本身写坏（语法错误、顶层不是数组或对象）不会让程序起不来：抓取时返回 409 说明原因。

健康检查 http://127.0.0.1:8000/api/health 应返回：

~~~json
{"status":"ok","mode":"fixture","real_submission_enabled":false}
~~~

在终端按 Ctrl+C 停止服务。PYTHONPATH 只在当前 PowerShell 会话中生效。第二个实例会立即退出并提示已有实例，不会创建自己的运行数据或浏览器。

## 接入大模型拟定（可选）

关键词拟定器只认固定词表，遇到新话术就交白卷。接入任意 OpenAI 兼容的 `/chat/completions` 端点后，拟定改由模型完成，关键词退为兜底。

~~~powershell
@{
  base_url = "https://api.example.com/v1"
  api_key  = "sk-..."
  model    = "some-model"
  timeout_seconds = 30
} | ConvertTo-Json | Set-Content -Encoding utf8 data\llm.json
~~~

没有 `data\llm.json` 时程序按关键词规则运行，行为与之前完全一致。也可以用 WEIBO_LLM_BASE_URL、WEIBO_LLM_API_KEY、WEIBO_LLM_MODEL、WEIBO_LLM_TIMEOUT 覆盖文件里的同名字段；WEIBO_LLM_DISABLE=1 强制回到关键词；WEIBO_LLM_CONFIG 指向别的配置文件。`data/` 已被 .gitignore 忽略，密钥不会进版本库。

模型受的约束是为了不让它替操作者编理由：

- 只能从表单真实提供的类型里选（即规则表的 report_type 集合），自造类型直接判为无效回复。
- 必须回一段正文里逐字连续的原文（≤60 字）作为依据；找不到这段原文就判为不可信。
- 判“这条没什么可投诉的”是合法回答：类型留空、不套用默认兜底，交给人工。
- 说明控制在 140 字，不许引入正文里没有的事实。
- 任何失败（超时、HTTP 错、回复不是 JSON、类型越界、原文对不上、配置写坏）都在拟定说明里写明原因并回退关键词规则，不会静默编一个理由；配置文件写坏时抓取接口返回 409 说明问题，程序照常启动。
- 密钥不会出现在界面、日志或错误信息里（出现处打码为 `[key]`）。

抓取后的状态栏会写明这次用的引擎、拟定了多少条、判定无可投诉多少条、回退多少次、重试几次；每条任务的“拟定说明”里带 `规则=llm:<model>` 与 `命中=<引用原文>`，一眼可区分于关键词规则的 `规则=fraud-parttime`。关键词规则扫描转发条时只看账号自己写的那段附带文字（客户端标记之后、第一个 @ 或【之前），被转发媒体标题和正文里的词不再替账号命中。

模型端点会限流（实测免费额度下第 6 次调用即 429）：429 就在原地排队等窗口——双倍退避 2/4/8/16/32 秒最多试 6 次，端点回 Retry-After 时优先等它（上限 60 秒）；500/502/503/504 是故障不是排队，仍只重试一次、间隔 2 秒；401 与“根本连不上”不重试，直接回退关键词并把原因写进拟定说明。

已经入队的待审条目不会被重新抓取覆盖（按 stable id 去重），换引擎时要手动重拟：点「用模型重拟没命中的待审项」，它只处理还没写出类型（空类型或默认兜底）且人工没保存过的任务，逐条调用模型、只改类型/说明/拟定说明，证据、状态和去重标识都不动。

被限流回退过的条目（拟定说明里带“已回退关键词”）勾上「只补被限流回退的条目」再点，就只重跑那几条——模型已经判过“没什么可投诉”的不再重复烧额度。

队列顶部有「状态」「只看空类型」「折叠已终态」三个筛选：显式选一个状态时以该状态为准（折叠不再生效），折叠只用于“全部”视图把已终态的行收起来，避免 79 条全量铺满。筛选结果就是批量按钮的作用范围。

逐条读完仍决定不举报的待审条目，填好「不举报理由」（不能为空）再点「标记为不举报」：状态进入 dismissed，界面显示“不举报”，理由保存在任务行和审计日志里，此后不会被确认或执行；看走眼了在该条填恢复理由点「恢复为待审」即可回到 pending_review 重新处理。

同样理由要覆盖一片时，用顶部的「批量不举报理由」加「批量标记不举报」：它只作用于当前筛选里仍是 pending_review 的行，理由必填（留空只提示不动作），确认框会报出条数；接口逐条处理，单条失败只进 skipped 不打断其余，回执写明标记几条、跳过几条。批量不举报是操作者的本地决定，平台侧没有任何提交，随时可逐条恢复。
## 异常恢复与验收

- 若进程在 submitting 中退出，下次启动会把该任务和未完成 attempt 转为 unknown / interrupted，并暂停整个队列；已完成的 attempt 保持原结果。
- unknown 必须先保存人工核对，不能用“继续队列”或再次执行绕过；再次举报只能使用新证据解锁并重新确认。
- 达到每日成功上限后不要当天强行继续；下一配置时区自然日可由操作者明确继续。不要删除数据库或浏览器 profile 来规避恢复流程。
- 可用以下命令单独复验真实强杀恢复和第二进程零副作用：

~~~powershell
.venv\Scripts\python.exe -m unittest tests.test_submit_guards.SubmitGuardTest.test_force_kill_after_click_recovers_unknown_without_replay tests.test_submit_guards.SubmitGuardTest.test_second_process_exits_before_creating_data_or_browser_profile -v
~~~

## 本地 fixture 场景

- success：显示 FAKE-001 回执。
- pre-submit-failure：每个任务首次点击前失败，由服务层自动重试一次。
- no-receipt：点击后无回执，任务进入 unknown，禁止再次执行。
- captcha / login-expired：点击前失败并暂停队列。
- selector-drift / unclickable：控件缺失、不可见或禁用，点击前失败并暂停队列。

fixture 还包含 https://example.invalid/must-be-blocked.png，用于验证外部网络守护。

## 真实站点模式（默认关闭）

真实模式只在操作者确有自己的举报需求时使用：抓取只读取指定账号的公开时间线，提交仍要操作者确认，程序只按确认结果逐条提交。

前置条件：

- 操作者用自己的微博账号在可见 Chromium 中登录（登录与验证码由操作者自己处理，程序不绕过）。
- 把登录态 cookie 导出为 JSON（数组，或 {"cookies": [...]}）放到 data/session/weibo-cookies.json；data/ 已被 Git 忽略，不要提交这份文件。

启动：

~~~powershell
$env:PYTHONPATH = "src"
$env:WEIBO_MODE = "real"
$env:WEIBO_REAL_SUBMIT = "1"   # 不设置则真实点击被拒绝
.venv\Scripts\python.exe -m weibo_report
~~~

操作要点：

- 举报类型写成“一级类型/具体原因”，例如“不实信息/造谣传谣”；真实表单只有两级可点标签，第三段具体原因只存在于标签文案里。
- 说明写在可见的说明框，要求非空、不等于提示语、不超过 140 字。
- 部分原因要求上传证据图片，部分原因要求填写参考来源链接，两者互斥；同时要求两种时适配器会停在提交前，交人工处理。
- 真实回执没有编号：任务保存成功页 URL（https://service.account.weibo.com/success?...），type、from、cat 三个参数齐备才算明确成功。
- 平台禁止投诉自己的微博；页面出现“无法投诉自己”时以 self_report 暂停队列，不会猜测点击。
- 点击前会用隐藏域 #extra_data 核对目标：链接里的 mblogid 换算出的数字 mid 必须等于表单 rid（链接本身已是数字 mid 时直接比对），若链接带作者 uid 则 r_uid 必须一致；不一致或 r_uid 缺失都以 target_mismatch 暂停。
- 真实表单有两种展开形态：违法信息一类原因（开盒挂人、售卖个人信息等）选完二级原因就自动展开，提交按钮直接可见且没有可点的“继续投诉”；人身攻击、不实信息等原因仍需先点“继续投诉”。适配器先判断第二阶段是否已经呈现，已经呈现就直接继续，只有尚未呈现时才要求“继续投诉”按钮存在且可点，点击后说明框与提交按钮都仍不可见才按 selector_drift 暂停。
- 程序启动时会自己建 data/tmp 并把 TMPDIR/TMP/TEMP 指向它，受限环境里 Playwright 临时目录不可写（playwright-artifacts EPERM）不再需要手工设 TEMP；启动后仍报该错说明环境把整个 data 目录设成只读。浏览器起不来时报的是提交前错误，不会产生任何点击。
- 说明文字等于页面当前 placeholder 时按提交前错误拒绝，因为平台把这种输入视为未填写。
- 普通投诉之外的专门权益与侵权流程不在本适配器范围。

只读探测（填写表单并截图，永远不点提交）：

~~~powershell
$env:PYTHONPATH = "src"
.venv\Scripts\python.exe -m weibo_report.probe --url "https://weibo.com/<uid>/<mblogid>" --type "不实信息/造谣传谣" --explanation "说明文字" --headless
~~~

## 运行测试

~~~powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
~~~

测试使用标准库 unittest，并实际启动、请求和关闭 loopback uvicorn 与真实 Chromium，不需要额外测试框架或真实网络目标。受限环境若出现 playwright-artifacts EPERM，可将 TEMP 和 TMP 指向仓库内的 artifacts/test-tmp 后重跑。

2026-12-10 验证：300 项测试通过（在 297 项基线上新增 3 项多登录态切换，再往前是 293 项基线上新增 4 项限流排队，含此前 5 项软归档与 9 项 #39/#40：core 迁移与终态门禁 2 项、API 单条归档/取消 1 项、批量跳过未知与活任务 1 项、浏览器默认折叠与恢复 1 项；含 #29 OCR 取证 16 项单测、含图收集 3 项、取证图端点与待看图浏览器各 1 项；#37 多目标登记 3 项：同帖双目标双任务、state 目标列表、界面按目标筛选；#38 只读导出 2 项：JSON/CSV 对账、空库导出；#39 模型缓存 7 项：同文二次零网络、判无也缓存、429 回退不缓存；#40 漂移：no-tags 标签不存在场景与真实路径 selector_drift 暂停各 1 项；模型限流排队 4 项：429 双倍退避多轮恢复、Retry-After 优先与 60 秒封顶、5xx 仍只重试一次；多登录态切换 3 项：core 注册/门禁、API 切换重绑重抓、浏览器 fixture 禁用控件。schema v6

2026-12-09 验证：241 项测试通过，Chromium 149.0.7827.55；除完整 UI 闭环外，还覆盖点击调用异常防重放、浏览器启动失败资源清理、非对象请求体校验、不可操作控件、严格任务 ID、UTF-8 BOM、每任务独立重试、相对证据路径、点击审计失败、跨午夜限额、真实强杀恢复、第二进程零副作用和敏感错误脱敏、不举报状态的存储/API/浏览器三层闭环与转发关键词只扫自有文字；P4 新增真实适配器契约测试（两级标签链、说明为空或等于提示语时拒绝、成功页回执解析、验证码与登录失效暂停、选择器漂移暂停、继续投诉按钮缺失或点击无效、投诉自己、目标 rid/r_uid 不一致或缺失、数字 mid 与 mblogid 两种链接形态、mblogid 与 mid 互转、无说明框原因仍可提交、点击后异常转 unknown 且不重放）。重试由已提交的 clicked_at 决定，日限由 SQLite julianday 统一时间坐标后计算。大模型拟定档另有 25 项用例：配置加载与覆盖、密钥打码、自造类型/编造原文/非 JSON/传输失败四种回退、判无可投诉时不套默认类型、超长说明截断、分隔符被模型写歪仍能归一化，以及接口层返回引擎统计和坏配置 409；限流重试（429 后成功、持续 429 仍回退、401 与不可达不重试）和重新拟定入口（空建议被模型填上、人工改过的不覆盖、已确认与不存在的 ID 只跳过、非法 ID 列表 409）各有独立用例。

UI 冒烟截图：[P2 成功闭环](docs/evidence/p2-ui-success.png)。

## 后续阶段

P4 已按 docs/specs/weibo-batch-report-route.md 的 10.3 节完成真实站点验证，账号抓取到逐条提交的链路按 10.4 节跑通，10.5 节记录了 2026-12-09 的单条真实复测与受理口径，10.6 节记录了同日的表单形态漂移与关键词误命中修复，10.7 节记录了同日的待审队列清洗：新增不举报状态，60 条标记不举报，35 提交成功，待审清零；10.8 节记录了同日按 #21 拍板落地的四项优化——启动自愈临时目录、真实模式图片口径对齐平台名单、误命中样本回归集、任务列表筛选与批量不举报。仍未核实的公开频率阈值、附件限制和平台受理结果保留为已知边界：阈值无法靠单次提交测出，而要测出来只能故意收紧间隔直到被拒，那正是本工具禁止的做法。P5（Windows 打包）已按 #28 落地，见下方「打包构建」。第一版接受无签名 sideload。

10.14 节记录了同日的模型限流排队：429 双倍退避最多试 6 次、Retry-After 优先（封顶 60 秒）、5xx 仍只重试一次。10.9–10.13 节依次记录 OCR 取证（#29）、多目标登记（#37）、只读导出（#38）、模型缓存与选择器漂移台账（#39/#40）、软归档折叠（#41）。10.15 节记录了同日的多登录态切换：schema v6 的 login_sessions 槽位（default 槽沿用今天路径、命名槽按 key 派生 profile 与 cookies 路径）、注册/切换路由、确认中拒绝切换、抓取与切换互斥、只读导出顺带槽位列表。队列语义（全局暂停、60 秒间隔、每日 100 条）不变，切槽只换身份与落点。

## 图片 OCR 取证（#29）

## 按目标登记（#37）

## 只读导出（#38）

`GET /api/export.json` 导出完整台账快照（`schema_version`、`exported_at`、`tasks`、`submission_attempts`、`task_events`、`queue`）；`GET /api/export.csv` 只导出任务表，供人工翻看。两端点只读，不写库、不删行；不做导入回灌（重复举报仍走 unlock + `previous_task_id` 审计链），也不直接拷 SQLite 文件冒充备份。整库备份请停程序后手工复制数据目录。

抓取按账号登记 `targets` 行（uid 全局唯一，重复抓同一账号复用同一行），每个任务挂 `target_id`，去重键是 `(target_id, stable_id)`：同一条微博被手工导入只记在未登记目标（id=1）下，不会与某账号抓取的条目互相吞掉；抓两次同一账号复用已有任务，不重复入队。`/api/state` 下发 `targets`（含任务计数），界面顶栏可按目标筛选（原生下拉），筛选与状态筛选、折叠终态三者独立组合。手工导入仍走全局去重（返回已有那条），因为它没有账号上下文。schema v4 由 v3 迁移：新增 `targets` 表、种子行 id=1（未登记）、`tasks.target_id` 回填 1，既有 79 条任务与全部审计行不变。真实库已实测迁移对账（v4、79 条、foreign_key_check 空、integrity ok、attempts 24、events 364）。多登录态见下方「多登录态切换」（10.15）：default 槽（沿用今天路径）之外可登记命名槽，切换需填理由、队列有 confirmed/submitting 时拒绝、抓取与切换互斥；队列门禁仍全局计算，不按槽分区。

账号抓取会抽取每条微博的首张图片（`pics`），仅下载 https 图并过三道门：真实模式后缀只认 png/jpg/jpeg、魔数与后缀一致、单张不超过 10MB（10MB 是本地保守值，平台公开口径为单张 <20M，表单附件上限未公开）。落盘到证据目录后以双证门槛判定：RapidOCR（Python 3.14 子进程）与 Windows OCR 同词字面一致且命中框分数不低于 0.80 才放行拟定；0.60–0.80 或双引擎不一致封顶 low 并标记待看图；低于 0.60、零框、下载失败、无关键词命中都落待看图（仍是 pending_review）。通过的取证图可直接复用为证据文件；链接型原因不会被塞文件，无命中时证据仍是帖子链接。待看图任务在界面显示「看取证图核对」并排除批量确认，前后端都拦截。OCR 依赖只在机器级 Python 3.14 解释器中，主程序 .venv(Python 3.12) 不安装 RapidOCR/opencv；缺少 3.14 或 OCR 不可用时只落待看图，不中断整批抓取。

## 模型缓存与选择器漂移台账（#39/#40）

大模型拟定结果带进程内缓存（上限 512，老条目先淘汰）：同一正文在 collect 与重拟之间复用，只缓存成功拟定与判无投诉，429 回退关键词规则不进缓存（重跑仍走模型）。缓存键绑定 chat 对象、endpoint、model、规则指纹与正文哈希，新通道不继承他人答案；stats 增加 `cache_hits`，界面状态串会报「缓存命中 N 条」。重启即失效，不落盘——正文无变化的重复拟定先查缓存，查不到才走网络。

选择器台账与漂移冒烟：表单选择器集中在 `weibo_adapter.py` 头部与 `collector.py` 的 EXTRACT_JS，漂移史与对应场景记在规格 §10.12。漂移已拆三场景——类不存在（selector-drift）、标签不存在（no-tags）、展开按钮消失（no-continue）；标签总数为 0 直接以 `selector_drift` 暂停队列，不降级重试。真实模式图片只认 png/jpg/jpeg、单张 ≤10MB，10MB 是标注为本地策略的保守上限（平台公开发布口径单张 <20M 仅作参照，表单附件上限未公开），不做探测式附件提交。


## 软归档折叠（archived_at）

结清的终态任务可以归档折叠：只给行加 `archived_at` 时间戳，不删行、不改状态、回执与审计全保留。仅 submitted/failed/unknown/不举报四终态可归档，待审/已确认/提交中不可归档；归档和取消归档都要填理由，理由进审计事件。界面默认「未归档」视图隐藏已归档条目，下拉可切到「全部（含已归档）」或「仅已归档」；每张终态卡可单独归档/取消，队列区可按当前筛选批量归档（逐条独立，未知或非终态条目跳过并报原因）。接口：`POST /api/archive`、`/api/unarchive`、`/api/archive-batch`；导出 schema_version=5，JSON 与 CSV 都多一列 `archived_at`。细则见规格 §10.13。

## 打包构建（onedir + 同捆 Chromium 1255）

生产 spec 真源在 packaging/weibo-report.spec（入口 packaging/entry.py，等价 python -m weibo_report；探针 smoke 钩子不带入）。PyInstaller 只作构建依赖，单独声明在 packaging/requirements-build.txt，不进 requirements.txt/requirements.lock。

~~~powershell
uv pip install --python .venv\Scripts\python.exe -r packaging\requirements-build.txt
.venv\Scripts\python.exe -m playwright install chromium
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean packaging\weibo-report.spec
Copy-Item -Recurse "$env:LOCALAPPDATA\ms-playwright\chromium-1255" dist\weibo-report\browsers\chromium-1255
~~~

playwright 1.65.2 期望 chromium-1255（Chrome for Testing 159.0.8154.6）；同捆目录必须是完整的 chromium-1255，不得用旧 chromium-1228 冒充。打包后 resolver 顺序为 WEIBO_CHROMIUM_EXECUTABLE > 同捆 browsers/ > 系统 ms-playwright 缓存 > None。frozen 数据根默认 %LOCALAPPDATA%\WeiboBatchReport（WEIBO_REPORT_DATA_DIR 优先），exe 目录不写运行数据；旧 data\report.sqlite3 首启迁移见上。dist/ 与 build/ 已被 .gitignore 忽略，不进仓。
