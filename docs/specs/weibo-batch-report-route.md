# 微博批量举报程序技术路线规格

- 状态：已审定（用户于 2026-11-26 批准）
- 日期：2026-11-26
- 修订：2026-12-07 追加第 10.3 节真实站点实测结论与回执口径（见 #14）
- 修订：2026-12-07 追加第 4.5–4.6 节账号抓取与原因拟定、第 10.4 节实测结论，输入来源由“仅导入 URL”扩展为“指定账号抓取 + 手工导入并存”
- 地图：[ #1 微博批量举报程序技术路线](https://github.com/ACGNnsj/toolkit/issues/1)
- 目标读者：实施、测试与后续维护人员
- 目的地：形成可直接拆分实施任务的技术路线，而不是已经接入真实微博的完成产品

## 1. 目标与边界

首版交付一个 Windows 本机单用户工具：操作者指定一个微博账号（或导入自己提供的公开微博 URL），工具抓取该账号在投诉追溯期内的微博、自动拟定投诉原因并汇总成待审列表；操作者逐条或整批确认后，程序按队列逐条提交，并保存回执、失败与审计记录。

### 1.1 固定约束

- 单微博账号、单实例、单 worker；UI 只监听 127.0.0.1。
- 输入为“指定账号 UID 或主页链接”或文本/CSV 中的公开微博 URL；账号抓取只读取该账号自己的公开时间线，不做关键词搜索、跨账号发现、监控或订阅。
- 程序按关键词规则拟定投诉原因，但拟定结果只是待审建议，不构成违规判定；不允许未经确认的提交。
- 确认可以是逐条确认，也可以是一次确认整批已展示的材料；两种情况都必须由操作者对看到的材料负责，且程序在提交阶段仍逐条执行、逐条留证。
- 程序提交是当前产品决策；验证码、登录失效和异常验证不做绕过。
- 首版默认相邻实际提交至少间隔 60 秒，每日明确成功提交达到 100 条即停。二者是本地可配置安全默认值，不是微博官方阈值，也不是领域模型不变量。
- 真实微博适配器必须通过后续受控实测门禁；本地原型成功不等于真实站点可用。

### 1.2 明确排除

- 多账号、账号池、云端分发、远程控制、并发扩量。
- 私有接口逆向、验证码或平台风控绕过、凭据共享。
- 对同一目标未经新证据和人工解锁的重复举报。
- 首版安装器、自动更新、多人权限、证据导出格式与自动清理策略。
- 跨账号批量、按关键词全网采集、按内容语义自动判定违规、自动选择“最像违规”的账号。
- 对抓取结果做无人值守提交：抓取与提交之间必须有操作者的确认动作。

## 2. 已确认的决策与证据

| 决策 | 结论 | 证据 |
|---|---|---|
| 技术栈 | Python 3.12、FastAPI/uvicorn、标准库 sqlite3、原生 HTML/CSS/JavaScript、Python Playwright | [#3](https://github.com/ACGNnsj/toolkit/issues/3) |
| 浏览器路线 | 独立可见 Chromium 持久会话；登录和人工验证由操作者处理 | [#5](https://github.com/ACGNnsj/toolkit/issues/5)、[#7](https://github.com/ACGNnsj/toolkit/issues/7) |
| 提交执行者 | 逐条人工确认后，由程序只提交当前这一条 | [#6](https://github.com/ACGNnsj/toolkit/issues/6) |
| 状态与去重 | 最小状态机；按稳定微博 ID 去重；再次举报须新证据和人工解锁 | [#8](https://github.com/ACGNnsj/toolkit/issues/8) |
| 闭环可行性 | 本地 fixture 已跑通导入、确认、提交、回执、恢复与防重放 | [#2](https://github.com/ACGNnsj/toolkit/issues/2) |
| 真实站点普通投诉 | 两级标签链路（class → tag）；回执是成功页 URL，没有回执编号 | [#14](https://github.com/ACGNnsj/toolkit/issues/14) |

原型位于 prototype-report-loop 分支的 .scratch/weibo-batch-report-route/prototype/，提交为 5f0be1af7df1393a9af049f9506097c212e96945。父代理独立复跑 .venv/Scripts/python.exe -m unittest discover -s tests -v，结果为 **Ran 16 tests in 17.761s — OK**。

调研同时确认：微博普通投诉、人身权益、涉企和知识产权流程不能混用；抄袭等类型存在专门材料要求。普通表单字段、附件限制、最终弹窗、即时回执/编号和公开数值频率阈值仍未核实。不得把治理分类直接硬编码成稳定的下拉树。

## 3. 推荐总体路线

采用“本地 Web 控制台 + 单任务应用服务 + 单浏览器会话所有者 + SQLite/文件证据库 + 可替换提交适配器”。

~~~text
文本/CSV URL
    ↓
导入与规范化 → SQLite 任务/审计
    ↓
本地 Web 队列：材料、证据、历史、逐条确认
    ↓
ReportService（单 worker、限速、日限、暂停、恢复）
    ↓
ReportSubmitter 边界
    ├─ FixtureSubmitter：本地固定页面，供自动化测试
    └─ WeiboPlaywrightSubmitter：真实站点，受控实测后才启用
    ↓
明确回执 / 提交前失败 / unknown
    ↓
回执、截图、错误与人工核对记录
~~~

**submitted** 只表示取得了明确的提交成功回执，不表示投诉成立或平台已完成处置。后续结果以微博私信和“我的投诉”等可核实入口为准。

## 4. 组件职责

### 4.1 本地 Web UI

- FastAPI 提供 JSON API 和静态页面，原生 HTML/CSS/JavaScript 实现队列、材料编辑、确认、暂停和结果查看。
- 只绑定 loopback，不暴露局域网或公网；首版不做登录体系和远程访问。
- 单条“确认并执行当前一条”必须携带当前任务 ID、当前材料版本和操作者明确动作。
- 整批确认只作用于操作者刚刚看到的待审列表：请求必须显式列出 task_ids，服务端逐条校验状态与材料完整性，不完整的跳过并回报原因，不会因为“点了一次按钮”就确认未展示的任务。
- 批量提交是逐条执行的循环：每一轮仍走单条执行路径（限速、日限、点击边界、暂停条件全部生效），任一条不是明确成功就立即结束本轮，不跳过失败项继续后面的任务。
- 换拟定引擎靠独立的“重新拟定”动作而不是重新抓取：只处理仍为待审、类型为空或为默认兜底、且人工没保存过材料的条目，改的是建议而非结论，跑完仍要人工确认；界面回报改了几条、跳过几条与本次模型用量。重拟支持“只补被限流回退的条目”筛选（按 proposal_notes 里的回退标记），避免把模型已判定无可投诉的条目重复送审。
- 材料在确认后锁定；修改必须回到待检查路径并重新确认。
- 需要上传证据图片的原因，界面提供本地文件选择器：浏览器不会暴露所选文件的本地路径，因此先 POST /api/evidence-file 把图片复制进文件证据库，再用返回的路径作为证据。只接受 png/jpg/jpeg/webp 后缀、非空且不超过 10 MB，其它一律拒绝，不落盘。

### 4.2 ReportService

- 唯一任务调度入口，持有单 worker 锁；所有提交都经过同一状态迁移、限速、日限和审计路径。
- 进程启动时先获取 Windows Local 命名空间下的 ToolkitWeiboBatchReport.SingleInstance 命名互斥体，并持有到进程退出。获取失败的第二实例不得创建 worker、浏览器或提交任务，只提示已有实例并退出或打开已有 UI；启动恢复也必须在获得该锁后执行。
- 启动时执行恢复扫描；遗留 **submitting** 先转 **unknown** 并暂停队列。
- 在任何实际点击调用之前，必须先在独立数据库事务中写入并提交 submission_attempts.clicked_at；持久化失败不得调用点击。clicked_at 是保守的点击派发边界，不证明平台已经收到提交。
- 点击调用一旦开始，之后任何异常、断连、超时或进程退出都按 **unknown** 恢复，禁止自动重试；取得明确结果后再写入终态和证据。
- 不依赖 Playwright 测试运行器的 retry 执行业务副作用重试。
- 浏览器可执行文件必须能解析出来：Playwright 只认自己那个版本的构建，依赖升级后该构建常常缺失而旧版还在盘上，此时每次启动都报 “Executable doesn't exist”，看起来像站点故障其实是环境错配。程序启动时统一解析一次（配置的路径优先，否则从 ms-playwright 目录取现存最新的 chromium 构建），解析不到才交给 Playwright 自己决定。

### 4.3 SessionOwner / ReportSubmitter

- SessionOwner 独占可见 Chromium 持久上下文，使用独立 user_data_dir，禁止多 worker 共用浏览器会话。
- 使用 Python Playwright snake_case API；原型实测版本为 Playwright 1.65.2。
- 真实站点不使用本地 fixture 的 URL 参数或假回执逻辑。
- 真实适配器在点击前验证目标身份、登录状态、表单和关键控件；无法可靠识别时停止，不做猜测性点击。
- 真实站点的选择器、字段和回执解析只能来自受控页面证据，不从原型反推。
- 真实站点实测确认的表单契约：投诉入口是 service.account.weibo.com/reportspam?rid=<mblogid>&type=1；页面只有两级可点标签（li[node-type=classNode] → li[node-type=tagNode]），所谓“具体原因三级”只存在于二级标签的 tip_str 文案；选中二级标签后要先点“继续投诉”展开说明与细则勾选区；说明写在 textarea[node-type=textEl]，要求非空、不等于 placeholder、不超过 140 字；实名授权状态字段是 input[node-type=userRealAuthVal]（真实页面没有 id）；提交控件是 a.mod-btn[node-type=subBtn]，只有 action-type=submit 才表示可以提交。
- 真实站点的证据字段有两种互斥形态：部分原因要求上传证据图片（#file），部分原因要求填写参考来源链接（#originalUrlTextEl）；同一原因同时要求两者时必须停在提交前交给人工处理。
- 真实站点不返回回执编号：成功回执是 service.account.weibo.com/success 页面 URL，携带 type、from、cat 三个参数；receipt_id 保存该完整 URL，判定成功需要同时满足路径以 /success 结尾且三个参数齐备。
- 投诉自己的微博会被平台拒绝：页面直接渲染“投诉失败……目前无法投诉自己”且不渲染举报表单，适配器按 self_report 暂停，不得猜测点击。判定分两层：先等满观察窗口看举报表单是否出现（表单出现即可提交，绝不因页面别处出现文案而误停）；确认无表单后，才在独立文本块里匹配拒绝文案。文本块以长度上限 60 字排除帖子正文，但以拒绝文案开头的块不受长度限制——真实拒绝页会把文案和一段长说明写在同一个块里。被投诉的帖子正文本身可能引述“无法投诉自己”“该内容已被限制展示”，按整页文本匹配会把可正常提交的目标误判成拒绝页。
- 读取页面提示文本失败时不得静默降级：适配器记录该次读取错误，并把随后的“找不到表单”证据标为 selector-drift-notice-unreadable，提示这是读取失败而非页面结构变了。
- 目标内容已被平台限制展示时同样不渲染举报表单：页面只显示“该内容已被限制展示”说明文案，适配器按 already_restricted 停止并暂停队列；这类页面不得记为 selector_drift。
- 点击前必须核对目标身份：隐藏域 #extra_data 的 rid 是数字 mid，链接是 base62 mblogid 时先换算再比较，链接本身已是数字 mid（/detail/<mid>、m.weibo.cn/status/<mid>）时直接比较；链接带作者 uid 时同时比较 r_uid，r_uid 缺失视为无法确认作者。任一不符按 target_mismatch 暂停。
- “继续投诉”控件是说明框与提交控件的唯一展开入口：控件缺失、不可见，或点击后说明框与提交控件都仍不可见，一律按 selector_drift 暂停，不得回退去点其它按钮。toggleeditor=0 的原因不显示说明框，展开成功以提交控件可见为准。
- 说明文字等于说明框当前 placeholder 时平台视为未填写，适配器按提交前错误拒绝，不进入点击。

### 4.4 SQLite 与文件证据库

- SQLite 保存任务、提交尝试、队列状态和追加式审计事件。
- 文件库保存截图、页面证据和必要的诊断产物；数据库只存相对路径和元数据。上传的证据图片落在 artifacts/evidence/ 下以随机名保存，保留原后缀。
- 确认前的材料门禁（材料是否齐全、证据是否符合图片要求）挂在存储层而不是服务层：任何绕过 ReportService 直接调用 store.confirm 的脚本、探针或后续重构同样被拦下，不会因为换了入口就跳过校验。
- 浏览器 profile、storage state、trace、HAR、截图和日志均按敏感产物管理，禁止提交到 Git。
- 首版证据保留到操作者主动删除，不做自动清理；删除必须同时处理数据库引用和文件。

### 4.5 账号抓取（WeiboCollector）

- 输入只接受账号 UID 或 weibo.com 主页链接；其它域名、单条微博链接一律拒绝，避免把“抓取”退化成任意页面爬取。
- 只读取账号自己的公开时间线：滚动主页，解析每张卡片的时间戳与微博链接，只保留作者 uid 等于目标账号的条目；卡片里出现他人链接时记为转发来源，不把原作者微博当成本账号微博。
- 链接只认 weibo.com、www.weibo.com 与 m.weibo.cn 三个 host：其它域名即使路径形如 /<uid>/<mblogid> 也不当微博；m.weibo.cn 的 /status/<id> 链接本身不带 uid，归属由卡片作者链接 /u/<uid> 决定，取不到作者链接时该条不入队。
- 时间戳取卡片内 a[title] 的 title 属性，按北京时间解析。接受所有绝对形态（2026-12-07 17:23、2026-12-07 17:23:45、2026/12/07 17:23、2026-12-07），忽略多余空白；“2 小时前”“12-5 22:51”这类相对或缺年份的文案仍不可用于过滤，因为补年份就是猜。解析不出绝对时间的卡片直接跳过，不猜测。
- 追溯期默认 90 天，可由操作者在界面按次调整；窗口下界包含边界当天。超出窗口的条目不入队。
- 抓取只滚动与读取，不打开举报表单、不点击任何按钮；抓取与提交使用不同的 Chromium profile，避免抓取期间的页面状态影响提交会话。
- 导航后必须核对落点 host：只有 weibo.com、www.weibo.com、m.weibo.cn 继续抓取；被重定向到登录页或其它站点（如 passport.weibo.com）时立即停止并说明落点，不解析该页面上的任何卡片，避免把别的页面内容当成本账号微博。
- 抓取结果按微博稳定 ID 去重：同一 status id 已在库中时不重复建任务，也不覆盖已有材料。
- 滚动停止条件按渲染出的卡片链接增量判断，不依赖时间戳解析成功数：解析不出时间的卡片同样算时间线在增长，连续 3 轮无新卡片才判定到底。滚动预算随窗口天数放大（90 天 40 屏，按天数等比放大约束在 40–400 屏之间），避免 365 天窗口只滚 40 屏就静默截断。达到最大滚动次数仍未触及窗口下界时，抓取结果照常入队，但界面必须回报“窗口未覆盖完整”，由操作者决定是否重跑。

### 4.6 投诉原因拟定（Planner）

- 拟定器有两档，共用同一张类型表（规则表的 report_type 集合），保证建议类型永远落在真实表单的选项内：默认是关键词规则打分器，不联网、不做语义判定；配置了 OpenAI 兼容端点后换成大模型拟定器，关键词退为兜底。同一进程一次抓取只用一个引擎，回退是按条发生的，不是两套结果二选一。
- 每条建议都带来源：规则标识与命中关键词随建议一起写入任务的 proposal_notes（形如“规则=fraud-parttime；命中=刷单”，大模型档为“规则=llm:<model>；命中=<引用原文>”），操作者在确认界面即可核对建议来源，不只在日志里。
- 大模型档的反幻觉约束：模型只能从类型表里选类型，自造类型视为无效回复；必须回一段正文里逐字连续的原文（≤60 字）作为依据，找不到这段原文即视为不可信；判“无可投诉”是合法回答，此时类型留空且不套用默认兜底；说明截在 140 字内。任何失败（超时、HTTP 错误、回复不是 JSON、类型越界、原文对不上）都回退关键词规则，并把失败原因写进 proposal_notes，绝不静默产出一个理由。
- 端点限流是常态而非异常：429/500/502/503/504 各重试一次（间隔 2 秒）再判失败，401 与不可达不重试；重试次数随用量回传界面，避免把限流误读成“模型认为无可投诉”。
- 已入队的待审条目不因重新抓取而改写（去重按 stable id 返回旧任务），因此提供显式的重拟入口：只处理仍为 pending_review、类型为空或为默认兜底、且人工尚未保存过材料的任务；重拟只改类型、说明与 proposal_notes，证据、状态、material_hash 之外的去重标识保持不变，并记一条 redrafted 事件。人工保存过的材料是人的判断，模型不得覆盖。
- 引擎与用量随抓取结果回传界面（engine、model、drafted、declined、fallback、retried）。密钥只从配置文件或环境变量读取，出现处打码为 [key]，不写入数据库与日志；配置文件写坏时按配置错误回报（409），进程照常启动。
- 规则按“具体类型优先于泛化类型”排序，得分相同按规则标识稳定排序，保证同一文本重复运行结果一致。
- 未命中任何规则时 report_type 留空并提示人工选择；操作者可配置一个默认类型兜底，此时建议标记为 default，且仍要求人工核对后才确认。整批确认只收命中规则的建议，confidence 为 default 的条目一律跳过并在界面说明原因，必须由操作者逐条确认，避免兜底文案成批进入提交队列。
- 说明文字由规则模板生成，长度不超过真实表单的 140 字上限；截断时保留省略号。
- 抓取入队时以原帖链接作为默认证据来源。真实站点只接受图片证据的那几类原因（表单标签带 images-uploader=1）无法用链接顶替，因此规则表支持 `image_evidence: true` 标记；被标记的 report_type 在确认环节要求 evidence 指向一个真实存在的图片文件（后缀限 .png/.jpg/.jpeg/.webp），否则按 `image_evidence_required` 跳过并提示替换，绝不把链接或任意存在的文件当成图片证据提交。标记缺失时行为与旧版一致（只校验非空）。
- 规则文件损坏或结构不合预期时按配置错误回报，不得变成未处理的 500，也不得让进程启动失败：JSON 语法错误、字段缺失、顶层不是数组或对象（裸字符串/数字/null）都统一转成配置错误，服务照常起来，抓取时返回 409 说明原因并回退到无图片标记的安全默认值；批量确认遇到不存在的任务 ID 只跳过该条并注明原因，不得让整批失败或让已确认的条目回滚。

## 5. 数据模型

### 5.1 tasks

| 字段 | 含义 |
|---|---|
| id | 任务主键 |
| original_url | 操作者提供的原始 URL，始终保留 |
| stable_id / canonical_url | 可靠解析出的微博稳定身份和规范链接；无法识别时为空 |
| report_type / explanation / evidence | 当前举报材料 |
| state | pending_review / confirmed / submitting / submitted / failed / unknown / dismissed |
| previous_task_id | 再次举报关联的旧任务 |
| receipt_id / error_code | 明确回执（真实站点为成功页 URL）或结构化错误 |
| dismiss_reason | 标记不举报的理由（dismissed 时必填，恢复待审后清空） |
| evidence_image | 结果截图等证据路径 |
| created_at / updated_at / submitted_at | UTC 时间戳 |
| source_uid / published_at | 抓取来源账号与微博发布时间（北京时间 ISO）；手工导入时为空 |
| source_text / repost_of | 抓取到的卡片正文与转发来源链接，供确认时核对 |
| proposal_confidence / proposal_notes | 拟定把握程度与命中说明，便于操作者判断是否直接采纳 |

实施时增加材料版本或 material_hash，防止确认后内容被替换而未重新确认。

抓取相关列由 schema v2 迁移加入，旧库在启动时自动补列；迁移按 schema_migrations 记录版本，可重复执行。

### 5.2 submission_attempts

记录 task_id、attempt_no、started_at、clicked_at、finished_at、outcome、error_code 和证据路径。clicked_at 必须在点击调用前持久化，用来区分“尚未越过点击边界”和“可能已产生提交副作用”；finished_at 和 outcome 单独表示是否取得结果。该边界是限速、审计和恢复的事实来源，不作为平台已受理的证明。

### 5.3 queue

单行保存 paused 和 last_submit_at，其中 last_submit_at 取自最近一次已持久化的 clicked_at。每日成功数按任务的 submitted_at 落入配置时区的哪一天统计；默认使用本机时区，时间戳仍统一保存 UTC。点击与回执跨午夜时，限速按点击日界之前的实际边界计算，成功日限按回执时间对应日期计算。原型暂按 UTC 日期计数，实施时必须完成该时区调整及跨日测试。

### 5.4 task_events

追加记录导入、材料修改、人工确认、暂停/恢复、提交尝试、人工解锁和 unknown 核对。日志不记录密码、完整 Cookie、会话凭据或敏感认证头。

## 6. 状态机与恢复

~~~text
pending_review → confirmed → submitting
pending_review → dismissed → pending_review（两条迁移都须填理由）
                              ├─→ submitted
                              ├─→ failed
                              └─→ unknown
~~~

| 状态 | 含义 | 允许动作 |
|---|---|---|
| pending_review | 已导入，材料待检查 | 编辑、检查、确认；无法识别目标不得确认 |
| confirmed | 操作者已明确确认，尚未点击提交 | 单条执行；重启后可继续 |
| submitting | 已进入提交过程 | 只能由当前 worker 写终态；启动恢复转 unknown |
| submitted | 取得明确成功回执 | 查看、人工跟踪后续处置 |
| failed | 点击提交前失败，或验证码/页面异常导致未点击 | 人工处理；不自动重试 |
| unknown | 可能已经点击，但结果不明确 | 禁止自动重试，必须人工核对 |
| dismissed | 操作者逐条读完后判定不举报 | 填理由后恢复待审；不进入确认、批量确认或执行 |

暂停是队列级开关。验证码、登录失效、选择器变化、异常提示、达到日限和启动恢复都会暂停队列；恢复队列需要操作者明确动作。

failed 分为两种：点击前失败（本地环境问题，如浏览器可执行文件缺失、页面没打开）是本地故障，平台没有见到任何投诉，允许经人工操作退回 pending_review（记录 reopened 事件、清空旧错误码），退回后必须重新确认材料；点击后失败一律按 unknown 处理，不得退回。

因此放宽后的迁移集合是：pending_review → confirmed → submitting → submitted / failed / unknown，外加 failed → pending_review（仅限从未产生 clicked_at 的任务）。退回待审不绕过任何确认门禁：材料仍需重新检查与确认，证据与去重标识不变。另有 pending_review → dismissed 与 dismissed → pending_review，两条都必须填写理由，事件分别为 dismissed 与 reopened_from_dismissed，落 task_events 审计。

提交后出现任何无法识别为明确成功的响应，都按 unknown 处理。若真实实测发现稳定的“明确拒绝”回执，再评审是否新增 rejected，首版不凭空预设。

## 7. 去重与再次举报

1. 保留原始 URL；对已知的微博 Web/移动链接规范化并提取稳定 ID，跟踪参数和 fragment 不作为新身份。
2. 无法可靠识别稳定 ID 时允许保留待检查记录，但禁止确认和提交。
3. 同一稳定 ID 默认只导入一个任务；重复导入返回原任务。
4. 删除后重发的新 ID 视为新目标；不得仅凭正文相似自动合并。
5. 再次举报必须同时满足：旧任务已进入终态、补充新证据、操作者明确解锁、新任务关联旧任务、重新完整确认。
6. unknown 旧任务必须先由操作者核对平台结果，不能把解锁当作绕过核对的捷径。
7. 平台不在投诉入口做重复投诉拦截：提交成功后立即重新打开同一帖子的入口，仍渲染完整表单。所以去重不能指望平台兜底，本地 stable_id 去重与人工解锁是唯一防线。

## 8. 限速、重试与暂停矩阵

| 场景 | 默认行为 |
|---|---|
| 正常执行 | 单 worker 串行；相邻实际提交点击至少间隔 60 秒 |
| 达到每日 100 条明确成功 | 暂停队列，后续任务保持原状态 |
| 点击前网络/导航错误 | 最多自动重试 1 次；仍失败则 failed |
| clicked_at 持久化后无回执、空回执、异常、断连或超时 | unknown，禁止自动重试 |
| 验证码/登录失效 | 点击前转 failed 并暂停，等待人工 |
| 选择器或页面结构变化 | 点击前转 failed 并暂停，禁止猜测性操作 |
| 程序重启发现 submitting | 转 unknown 并暂停 |
| 操作者手动暂停 | 不再领取新任务；正在执行的任务按实际点击边界落盘 |

所有重试和恢复都以 submission_attempts.clicked_at 的持久化为保守副作用边界。该记录未完成时不得调用点击；记录完成后，即使点击调用本身抛出“未执行”或连接类异常，也不得据此推断平台未收到，必须进入 unknown。

## 9. 安全与审计

- 凭据只存在独立浏览器 profile 或平台必要状态中，不进入业务数据库和普通日志。
- 默认拒绝测试浏览器 context 的非 loopback 请求，并阻断 service worker，避免 fixture 意外出网。
- 真实站点适配与 fixture 适配使用不同配置和显式开关，启动页面必须清楚标识当前模式。
- 审计事件采用追加式记录；错误使用结构化代码，截图路径使用相对路径。
- 开发仓库忽略 .venv/、.artifacts/、浏览器 profile、trace、HAR、截图和 SQLite 数据文件。

## 10. 验证策略

### 10.1 本地 fixture 门禁

沿用并保留原型测试，至少覆盖：

- URL 规范化、无法识别、不同链接形式去重、人工解锁与重新确认。
- 合法/非法状态迁移、提交前一次重试、第二次失败不再重试。
- success、no-receipt、pre-submit-failure、captcha、selector-drift 五类真实 Chromium fixture。
- no-receipt 后重复执行返回冲突，点击计数保持 1。
- 重启 submitting → unknown 并暂停；日限和 60 秒间隔使用注入时钟，不真实等待。
- 非 loopback 请求被阻断；SQLite、回执和证据截图实际落盘。
- 在 clicked_at 持久化后、浏览器点击调用前后分别注入异常、断连、超时和进程终止，结果均为 unknown 且自动重试次数为 0。
- 启动两个进程时，第二实例无法取得命名互斥体，不能创建 worker 或浏览器；双进程验收中只有一次点击和一套统一限速/日限。
- 覆盖点击与回执跨配置时区午夜的计数：last_submit_at 取 clicked_at，每日成功数取 submitted_at 的配置时区日期。

补充实施测试：材料确认后不可篡改、提交尝试审计、恢复队列需明确动作，以及 clicked_at 持久化失败时浏览器点击次数为 0。

### 10.2 真实微博受控验证顺序

1. **只读观察**：操作者本人登录，在可见浏览器中打开操作者提供的 URL，记录实际入口和页面结构，不提交。
2. **表单核对**：逐类核对举报类型、说明、证据和附件约束；可填表但在最终提交前停止。
3. **适配器预审**：验证目标身份、登录失效、验证码和选择器异常的暂停行为，不尝试绕过。
4. **受控真实提交**：完成 1–3 后允许实施真实适配器，但真实提交开关必须保持禁用。只有操作者确有合法举报需求并逐条明确确认时，才由程序对当前这一条执行点击；不得为测试制造虚假举报。没有合适真实任务时，真实提交门禁保持未通过，不用假举报替代。
5. **结果核对**：保存提交回执；明确成功回执对应 submitted，后续处置核对单独记录。操作者再通过“我的投诉”或私信跟踪平台结果；后续处置暂时无法核对不会把已明确提交的任务降级为 unknown，只有提交副作用或提交结果不明确才使用 unknown。

真实适配器在 1–3 取得入口、字段和异常证据后即可实施，但只能以禁用真实提交的方式验收。第 4 步取得合法真实任务的字段/回执证据并验证解析后，才允许对后续任务启用真实提交；第 4 步不是用虚假数据换取测试通过的理由。

### 10.3 真实站点实测结论（2026-12-07）

- 只读观察与表单核对：操作者本人在可见浏览器登录后，目标微博 https://weibo.com/5890077522/RuJDgqAIR 的投诉入口解析为 https://service.account.weibo.com/reportspam?rid=RuJDgqAIR&type=1；隐藏域 #extra_data 给出数字 mid（5373252546337693）、操作者 uid 与被投诉作者 r_uid。base62 的 mblogid 与数字 mid 指向同一条微博，URL 的 rid 可直接使用 mblogid。
- 适配器预审：只读探测在不点击提交的前提下，成功选中“不实信息/造谣传谣”（class_id=5、tag_id=505）、填写说明、勾选细则、触发实名授权并让提交按钮进入 action-type=submit，截图留证。
- 受控真实提交：按操作者提供的公开微博 URL 与选定原因，由程序在点击前持久化 clicked_at，随后完成一次真实提交，取得成功页回执 https://service.account.weibo.com/success?type=1&from=19999&cat=5；任务状态 submitted，提交尝试审计为 started_at → clicked_at → finished_at 且 outcome=submitted，证据截图落盘。
- 身份核对证据：真实隐藏域 #extra_data 的 rid=5373252546337693 与链接 mblogid RuJDgqAIR 的 base62 换算结果完全一致（换算规则：右侧每 4 个字符一组转十进制，首组不补零、其余左补 7 位）；同一页面的 r_uid=5890077522 与链接路径中的作者 uid 一致。因此点击前可以只靠页面隐藏域完成目标身份核对，不需要额外接口。
- 自投诉证据：对操作者自己的微博发起投诉时，平台不渲染举报表单，整页只显示“投诉失败……很遗憾，目前无法投诉自己”和“我要投诉的@是：@用户…”。适配器据此在点击前判定 self_report 并暂停，而不是等到等不到表单才报选择器漂移。
- 结论：普通“投诉”流程的真实表单字段、提交按钮与回执形态已核实，可以作为真实适配器的事实来源。平台是否受理投诉以及后续处置结果不由本工具判定，只能由操作者在“我的投诉”或私信中跟踪。
- 仍未核实：公开数值频率阈值、附件大小与格式限制、同一目标的重复投诉处置，以及普通投诉之外的专门权益与侵权流程。

### 10.4 账号抓取与自动提交实测结论（2026-12-07）

- 抓取可行性：使用操作者自己导出的登录态，打开 https://weibo.com/u/5890077522 可直接读到「全部微博」时间线，无登录墙；卡片时间戳在 a[title] 的 title 属性中（如 2026-12-07 17:23），卡片内链接形如 https://weibo.com/<uid>/<mblogid>。据此实现了按账号滚动抓取并按 90 天窗口过滤。
- 抓取实测：对上述账号执行一次抓取，返回 14 条 90 天窗口内的微博，时间从 2026-11-29 到 2026-12-07，全部带发布时刻、正文与转发来源，均进入 pending_review。
- 拟定实测：该账号内容以时政与新闻转发为主，内置关键词规则未命中，全部走 default 兜底（违规营销/标题党、带节奏），说明为通用模板；这正是设计预期——拟定器宁可交白卷也不编造具体罪名。
- 自动提交实测：整批确认 14 条后调用批量提交，程序按 60 秒间隔逐条执行，每条都写入独立的 submission_attempts 记录（started_at → clicked_at → finished_at，outcome=submitted）并保存证据截图；回执为成功页 URL，携带 type、from、cat 三个参数，例如 https://service.account.weibo.com/success?type=1&from=19999&cat=46。queue.last_submit_at 随每次点击更新。13 条提交成功，剩余 1 条因该微博已被平台限制展示而在点击前停止（error_code=already_restricted，clicked_at 为空，无提交副作用）。
- 结论：从“指定账号”到“逐条提交”的完整链路已在真实站点跑通；抓取、拟定、确认、提交四个环节各自可停可查，任何一步失败都不会把未确认的内容送进提交。
- 仍未核实：抓取翻页的深度上限与平台对高频滚动的限制、关键词规则对真实违规样本的召回率、批量提交被平台限流的实际阈值。

### 10.5 单条真实复测与受理口径（2026-12-09）

- 复测动作：对账号 5890077522 于 2026-12-08 17:27 发布的 https://weibo.com/5890077522/Rv0A8qJj9 提交一次真实投诉，原因为“违规营销/标题党、带节奏”（拟定器未命中关键词，走 default 兜底，操作者单条确认后才提交）。审计：started_at 2026-12-08T16:07:22Z → clicked_at 16:07:25Z → finished_at 16:07:25Z，outcome=submitted，回执 https://service.account.weibo.com/success?type=1&from=19999&cat=46，证据截图 data/artifacts/task-15-submitted.png。整个调用 2.7 秒返回。
- 受理口径（前端可观测的全部）：成功页只有三句文案「你的投诉已提交，我们将尽快处理。根据《微博投诉操作细则》你的投诉将由站方判定后处理。」，没有回执编号、没有处理时限、没有查询入口；表单页固定提示「您的投诉将在24小时内受理，请尽量提交详细的投诉说明」，这是受理时效承诺，不是处置结果，程序不据此改写任何状态。能确认的只有“平台接受了这次提交”，是否成立违规、何时处置不可观测。
- 重复投诉入口：提交成功后立即重新打开同一帖子的投诉入口，平台仍渲染完整表单（一级类型节点齐全、实名信息显示已授权），没有出现“已投诉过”的拦截。
- 频率阈值：单次提交测不出阈值。已记录的经验只有 2026-12-07 整批提交以约 63 秒间隔连续 12 次成功且全程无限流提示（submission_attempts 命中记录 clicked_at 12:29:16Z、12:30:19Z、12:31:22Z），这只能说明“60 秒间隔未被限流”，既不是阈值下界也不是阈值本身。要把阈值测出来只能故意收紧间隔直到被拒，那等于把无意义的投诉送进平台，属于本工具明确禁止的做法；因此该阈值保持未知，程序继续使用自己的保守参数（相邻点击 ≥60 秒、每日 100 条成功上限）。

### 10.6 表单形态漂移与关键词误命中修复实测（2026-12-09）

- 漂移事实：任务 74（https://weibo.com/5890077522/RqILSwmXl）首次真实提交在点击前以 selector_drift 停止。真实站点同一张投诉表单有两种展开形态：违法信息一类（class_id=15，如开盒挂人 tag 1514、售卖个人信息 1507）选中二级原因后第二阶段自动展开，“继续投诉”容器存在但不可见（父容器 display:none），提交按钮已可见（action-type=warn，勾选细则后转 submit）；人身攻击（class_id=6）与不实信息（class_id=5）等原因仍需先点可见的“继续投诉”，之后才出现说明框与提交按钮。原适配器硬性要求可点的“继续投诉”，于是把自动展开的形态误判为选择器漂移。
- 修法：先判断第二阶段是否已经呈现（说明框或提交按钮可见），已经呈现就直接继续；只有尚未呈现时才要求“继续投诉”按钮存在且可点，点击后仍不可见才按 selector_drift 暂停。替身页新增 auto-expand 场景与契约用例，人身攻击、不实信息类仍需点“继续投诉”的路径保持原样。
- 误命中事实：74 的正文是“赢麻了 @央视新闻 #游戏显卡溢价70%#【#老外来中国人肉背显卡#】…”的新闻视频转发，“人肉”出自“人肉背显卡”（人力搬显卡），privacy-doxxing 规则以裸词“人肉”命中，被拟成“违法信息/开盒挂人”；同类裸词“开盒”又是游戏开箱用语。
- 修法：privacy-doxxing 只保留开盒挂人、开盒曝光、被人肉、人肉搜索、人肉曝光、户籍信息、身份证号、手机号曝光等具体词，裸词“开盒”“人肉”不再命中；重新拟定时模型同样判定 74 为新闻转发、无可指认的违规内容。
- 最终处置：74 按操作者此前对同账号同形态转发（任务 1–15）的一贯口径人工改判为“违规营销/标题党、带节奏”后再确认提交，审计留痕同时记录模型判无可投诉的说明与人工改判；回执 https://service.account.weibo.com/success?type=1&from=19999&cat=46，started_at 12:22:11Z → clicked_at 12:22:13Z → finished_at 12:22:13Z，outcome=submitted。
- 结论与边界：表单形态变化要么被适配器容错、要么在点击前暂停，不会误点提交；关键词规则改为高精确取向，具体违规仍需模型与人工确认。平台是否受理仍不可观测。

### 10.7 待审队列清洗：不举报状态与转发关键词只扫自有文字（2026-12-09）

- 新增 dismissed（不举报）状态：schema v3 迁移重建 tasks 表放行该状态并增加 dismiss_reason 列，老数据原样保留并经副本验证（79 条总数与外键检查不变）；/api/dismiss 与 /api/reopen-dismissed 均要求理由非空，理由同时落任务行与 task_events 审计日志；dismissed 不进入确认、批量确认或执行，填恢复理由可回 pending_review。界面状态文案显示“不举报”。
- 关键词规则误命中根因：planner 原来对整张卡片文本扫描，转发条里被转发媒体的话题标签和正文也能命中——任务 19 的“内幕曝光”出自北京日报话题标签、任务 29 的“网传”出自三只松鼠致歉声明正文，账号自有文字只是“赢麻了”“唉，资本”。修法：转发条只扫描自有文字（“来自 微博极速版”标记之后、第一个 @ 或【之前），非转发条不变；新增 OwnTextTest 两条用例（媒体词不命中、自有辱骂词仍命中）。
- 队列清洗实测：61 条 pending_review 逐条读自有文字后处置——58 条空类型加 19、29 两条误命中共 60 条标记不举报，每条理由按其自有文字写明依据（仅“赢麻了”的转发、观点/感叹句、无查看权限、#话题#+赢麻了，以及 70 号转载图片注明未取证、可恢复）；只有 35 号自有文字“日本鬼子太坏了”属有把握可投诉，按既有材料（人身攻击/侮辱谩骂）确认并单条提交。
- 35 提交结果：attempt 24 outcome=submitted，started 13:30:26Z → clicked 13:30:28Z → finished 13:30:28Z，回执 https://service.account.weibo.com/success?type=1&from=19999&cat=6，证据截图 task-35-submitted.png。清洗后队列：submitted 18、dismissed 60、failed 1、pending_review 0，队列已暂停。
- 结论与边界：dismissed 是操作者的本地决定而非平台结果，可随时恢复待审；70 号图片内容未取证，只凭文本判定不举报，取证后应恢复复核。平台是否受理仍不可观测。

### 10.8 按 #21 拍板落地的四项优化（2026-12-09）

优化地图 #16 的 #21 拍板只收四项，其余后置；被它阻塞的三张决策票（#17/#18/#20）随之按拍板结论关闭，不再单独出原型或调研。

- 启动环境自愈（对应 #20 的入选部分）：`browser.ensure_temp_dir(base)` 在 data 目录下建 tmp 并导出 TMPDIR/TMP/TEMP，`create_app` 起服务时调用一次。刻意不改 `tempfile.tempdir`——那会把同进程后续所有 mkdtemp 一起搬走，而真正需要它的是 Playwright 派生的浏览器子进程，子进程只认环境变量。此前 74 号两次白跑（pre_submit_error 且 clicked_at=null）就是受限环境下 mkdtemp EPERM。
- 证据图片口径对齐（对应 #17 的入选部分，只做格式不做到取证）：平台公开的图片名单是 GIF/JPG/PNG，webp 不在其中。`core.REAL_IMAGE_SUFFIXES = {".png",".jpg",".jpeg"}`，真实模式由 `create_app` 注入 `service.image_suffixes`，fixture 仍用含 webp 的 `IMAGE_SUFFIXES`；`/api/evidence-file` 与材料校验都读同一份，错误文案按当前模式拼。10MB 上限保留并标注为本地保守值——平台只说单张 <20M，表单附件限制未公开。
- 误命中样本回归集（#22 的第 2 项敞口）：`MisHitRegressionTest` 把三次真实误判钉成用例——「人肉背显卡」不算开盒、「内幕曝光」在话题标签里、「网传」在被转发正文里，另加一条「自有文字里的辱骂仍命中」防止修过头。配套把 `planner.own_text` 的边界写进用例。
- 任务列表筛选与批量不举报（#18 不做独立原型，直接实现最小版）：三个筛选（状态/只看空类型/折叠已终态）在前端过滤 `current.tasks`，显式选状态优先于折叠；`POST /api/dismiss-batch` 对一串 task_id 用同一理由逐条 dismiss，单条失败进 skipped 不中断。批量只动当前筛选里的 pending_review 行，理由必填，仍带确认框。
- 后置项与理由：模型限流排队（#22 第 5 项，实测第 6 次即 429，但真实重拟已能靠「只补被限流回退」分批完成，先不做队列）；打包分发（P5 单列）；图片 OCR 取证（#17 只做格式对齐）；多账号与归档导出（地图迷雾区，未到决策点）。
- 验证：241 项测试通过（Chromium 149.0.7827.55），新增 8 项覆盖上述四项；`node --check` 通过。
### 10.9 打包实施：同捆 Chromium 1255 与 frozen 数据根迁移（%LOCALAPPDATA%，#28）

- 同捆 Chromium 1255：playwright 1.65.2 期望 chromium-1255（Chrome for Testing 159.0.8154.6），onedir 分发须同捆完整的 chromium-1255，不得用本机旧 chromium-1228 冒充。`browser.resolve_executable()` 顺序为 WEIBO_CHROMIUM_EXECUTABLE > frozen 时 exe 同级 browsers/chromium-*/chrome-win64/chrome.exe（新者优先）> %LOCALAPPDATA%/ms-playwright 缓存 glob > None；非 frozen 不读同捆目录。
- frozen 数据根：`app.default_data_dir()` 在 frozen 时默认 %LOCALAPPDATA%/WeiboBatchReport，WEIBO_REPORT_DATA_DIR 仍优先；非 frozen 维持 PROJECT_ROOT/data。probe 与 create_app 共用同一解析。首启迁移只在新根无 report.sqlite3 且 exe 同级 data/report.sqlite3 存在时整库复制，并核对 foreign_key_check 为空、integrity_check=ok、任务数不变；失败删副本、留原地告警，不覆盖已有新库。STATIC 仍走 Path(__file__).with_name(static)，spec datas 收 static 到 _MEIPASS/weibo_report/static。单实例互斥体名不变。
- 生产 spec 真源：packaging/weibo-report.spec（入口 packaging/entry.py 等价 python -m weibo_report，不带探针钩子），collect_all(playwright)、排除 headless shell 与 tkinter/matplotlib/numpy/pandas；PyInstaller 6.22.3 只在 packaging/requirements-build.txt 单独声明，不进 requirements.lock。构建、冷启、体积与无 env 全链路验收数值见 #28 resolution 评论（本节只记口径，不复制大表）。

### 10.10 图片 OCR 取证实测（#29，2026-12-10）

- collector 的 EXTRACT_JS 新增 pics（img.currentSrc 按篇去重，CollectedPost.pics），parse_cards 只保留首图用于拟定、其余留作取证。
- evidence_fetch.download_evidence_image：后缀 png/jpg/jpeg + 魔数 + 10MB 本地保守上限（平台公开口径 <20M，10MB 为本地值）+ 数据根归属校验，落 evidence/collected-<稳定ID>-<序号>。
- ocr.py 解释器隔离：主程序 3.12，RapidOCR+onnxruntime、WinRT 经 py -3.14 子进程（无 winrt 包时只 RapidOCR 判定，不崩）。
- 双证门槛：命中框 >=0.80 且 Windows 同词一致→放行拟定类型（仍走人工确认）；0.60–0.80/不一致封顶 low + 待看图；<0.60/零框/失败→待看图。score 不单独裁决。
- planner.propose_ocr 规则键 ocr:rapidocr+windows，notes 含来源=OCR、双引擎一致、框数、最低 score、命中=，未过标记待看图 low。
- core.collect_account 串联下载→OCR→propose；ocr_matched 才写 evidence 文件（文件/链接两种互斥形态不变），否则回退 post.url；OCR 异常回退文本拟定并强制 low。
- 待看图只能人工单条确认：/api/confirm-batch 跳过 needs_manual_review（仍 pending_review），前端 needsManualView 同步判待看图、accept 按 current.image_suffixes（真实模式含 webp）。
- GET /api/collected-image/{task_id} 只服务数据根内取证图（URL evidence 仍 404）。
- 验证：全量 274 项通过（250 基线 +24 新增），TEMP=D:/toolkit/artifacts/test-tmp，Chromium 149.0.7827.55。

### 10.11 多目标登记实测（#37，2026-12-10）

- schema v4：新增 `targets` 表（uid 唯一、label、days、enabled）与种子行 id=1（未登记）；`tasks.target_id` 外键回填 1，复合索引 (target_id, stable_id)。
- `SQLiteStore.target_id_for(uid, days)` 按 uid 登记或复用；`list_targets()` 带任务计数。`import_collected` 按 (target_id, stable_id) 去重；`import_task`（手工导入，无账号上下文）仍全局去重，返回已有任务。
- `collect_account` 开头登记目标并透传；`/api/state` 下发 `targets`；界面 `#target-filter` 原生下拉按目标过滤，与状态筛选、折叠终态独立组合（显式状态选择优先于折叠的口径不变）。
- 真实库 v3→v4 对账：79 条任务（submitted 18/dismissed 60/failed 1）、attempts 24、events 364 不变，foreign_key_check 空、integrity_check ok，全部 target_id=1（未登记）。
- 不做多登录：抓取与提交共用 data/session 登录态，换号需手工换登录态后重抓。
- 验证：全量 277 项通过（274 基线 +3 新增：同帖双目标双任务、state 目标列表、界面按目标筛选），TEMP=D:/toolkit/artifacts/test-tmp，Chromium 149.0.7827.55。

### 10.12 模型响应进程内缓存与选择器漂移台账冒烟（#39/#40，2026-12-10）

- 模型缓存（#39，依据 research/model-cost.md）：`LlmPlanner` 增加进程级结果缓存（上限 512，老条目先淘汰）。键 = (chat 对象恒等, endpoint, model, 规则指纹, default_type, own_text 正文哈希)；生产共用 llm.chat，故 collect 与 redraft 跨请求命中，新 FakeChat 不继承他人答案；关键词模式不碰缓存。只缓存成功拟定与判无投诉结果，429/传输失败回退关键词规则不进缓存，重跑仍走模型。stats 增加 cache_hits 计数，collect/redraft 状态串回传「缓存命中 N 条」。验收：同文二次调用零网络往返（计数断言）、回退条目重跑仍走模型、既有 llm 用例全绿（ModelCacheTest 7 项）。
- 选择器台账（#40，依据 research/selector-drift.md）：台账表落本节——选择器常量集中在 weibo_adapter.py 头部（classNode/tagNode/textEl/subBtn/userRealAuthVal/continueReportBtn/CAPTCHA×8/#file/#originalUrlTextEl/#extra_data）与 collector.py EXTRACT_JS（article/a[title]/a[href]/img.currentSrc）两处；漂移史记于本节，git log 不作台账。continueReportBtn 漂过一次（违法信息类 class_id=15 选完自动展开、按钮不可见，_expand_form 已先判第二阶段呈现再要求按钮，夹具 auto-expand 覆盖）。
- 漂移拆分冒烟（#40）：replica 场景由笼统 selector-drift 拆为三——类不存在（selector-drift 删 classNode）、标签不存在（no-tags 删全部 tagNode，类列表保留）、展开按钮消失（no-continue 删 continueReportBtn 且不再降级）。真实路径上标签总数为 0 直接以 selector_drift 暂停队列（Halted，不做 pre_submit_error 重试）；浏览器层 fixture 同步注册 no-tags（app.py SCENARIOS + fixture.html #submit-report 改 id），断言错误能区分拒绝页（self_report/already_restricted）/选择器失效（selector_drift）/身份不一致（target-mismatch 类）。
- 图片口径标注（#40）：真实模式只认 png/jpg/jpeg、单张 ≤10MB（evidence_fetch.MAX_EVIDENCE_BYTES/core REAL_IMAGE_SUFFIXES），10MB 是本地保守上限、标注「本地策略，非平台阈值」；平台公开发布口径单张 <20M 仅作参照，投诉表单附件上限未公开。不得对真实站点做探测式附件提交，只在正常逐条提交中顺带记录实际接受/拒绝。
- 验证：全量 288 项通过（279 基线 +9 新增：ModelCacheTest 7 项、test_missing_tags_is_selector_drift、test_no_tags_fixture_pauses_queue；含既有 selector-drift/no-continue/continue-no-effect 冒烟），TEMP=D:/toolkit/artifacts/test-tmp，Chromium 149.0.7827.55。未做：多登录、限流排队、Ollama 预置、真实附件实测（均后置项，见 #34/#35 调研）。

### 10.13 软归档折叠：终态时间戳、默认隐藏、可逆（2026-12-10）

- 软归档只加列不删行：schema v5 给 `tasks` 加 `archived_at TEXT` 与索引 `tasks_archived_idx`，不改状态机 CHECK（`src/weibo_report/core.py` SCHEMA_V5）。归档是叠加在终态上的折叠标记，任务状态、回执与全部审计行原样保留；与 v3 的 `dismissed`（仍在工作流内、尚可恢复待审）分工明确：dismissed 管「决定不举报」，archived_at 管「已终态、从眼前收起」。
- 门禁：仅 `submitted`/`failed`/`unknown`/`dismissed` 四终态可归档，`pending_review`/`confirmed`/`submitting` 归档抛 `InvalidTransition`（「only a finished task can be archived」），活任务绝不从眼前消失；归档与取消归档都必须填理由（空理由 `MaterialError`），理由进 `task_events` 的 `archived`/`unarchived` 事件；重复归档/未归档取消同样拒绝。取消归档只清时间戳，不改状态。
- 接口：`POST /api/archive`、`POST /api/unarchive`（单条，`required_task_id` 校验）、`POST /api/archive-batch`（逐条独立，空理由整批跳过并报 `archive_reason_required`，未知条目报 `not_found`，非终态报 `not_terminal`，`src/weibo_report/app.py`）。导出同步：`export_snapshot` 的 `schema_version` 升至 5，JSON 任务行与 CSV 列（`TASK_CSV_COLUMNS` 新增 `archived_at`，置于 `submitted_at` 之后）都带该列。
- 界面：队列区新增 `#archive-filter` 下拉（默认「未归档」，可选「全部（含已归档）」「仅已归档」），与状态筛选、目标筛选、折叠终态独立组合（`app.js visibleTasks` 先过归档再过其余）；每张终态卡带归档理由框与按钮，已归档显示「已归档：<时间>」并可取消归档；批量归档只取当前筛选内的终态未归档条目，`confirm` 后调 `/api/archive-batch`，结果写 `#filter-status`。终态判定统一走 `TERMINAL_STATES`（含 dismissed），不再单列 submitted/failed/unknown。
- 验证：全量 293 项通过（288 基线 +5 新增：core 软归档 2 项、API 单条/批量 2 项、浏览器折叠恢复 1 项；连带导出断言改 schema_version=5 并断言 archived_at 列存在），TEMP=D:/toolkit/artifacts/test-tmp，Chromium 149.0.7827.55。未做：真实库批量归档的运营动作、按时间自动归档（都留给操作者逐批决定）。

### 10.14 模型限流排队：429 双倍退避、Retry-After 优先（2026-12-10）

- 问题：免费端点第 6 次调用即 429，旧逻辑对所有可重试状态一视同仁——等 2 秒再试一次便回退关键词，限流窗口根本等不过去，整批被限流的条目只能靠「只补被限流回退的条目」事后重跑。
- 语义（`src/weibo_report/planner.py` `_reply`）：429 走排队——双倍退避 2s、4s、8s、16s、32s，最多试 6 次，首次成功（有类型或判无投诉）即返回；端点回 `Retry-After` 时该等待优先于退避步，但封顶 60 秒。5xx（500/502/503/504）性质不同（故障而非排队），仍只重试 1 次、固定等 2 秒；401、连接失败、超时与坏回复一次失败直接回退，不变。
- 透传（`src/weibo_report/llm.py`）：`LlmError` 新增 `retry_after` 字段；HTTP 错误时解析 `Retry-After` 头，仅整秒数（delta-seconds）形式可信，HTTP-date、负值与垃圾值一律回 None 走退避阶梯。
- 注入缝：`LlmPlanner(..., sleep=...)` 可注入等待函数，缺省用 `time.sleep`；等待时才解析（`(self._sleep or time.sleep)(wait)`）——构造时绑死原始 `time.sleep` 会让测试的 `mock.patch("weibo_report.planner.time.sleep")` 失效（实测 147 秒真实睡眠、6 项假失败），故只存注入值、调用时决定。
- 验证：新增 4 项（429 多轮恢复、Retry-After 优先、封顶 60 秒、5xx 只重试一次），既有持续 429 用例改断言试满 6 次且 slept=[2.0,4.0,8.0,16.0,32.0]；全量 297 项通过（293 基线 +4 新增），TEMP=D:/toolkit/artifacts/test-tmp，Chromium 149.0.7827.55。未做：跨进程限流队列、按端点自适应并发——单进程串行拟定已够，429 排队只是等窗口，不改拟定顺序。

### 10.15 多登录态切换：命名槽、默认槽路径不动、确认中拒绝切换（2026-12-10）


登录态 = profile 目录 + cookies 文件两件套。schema v6 新增 `login_sessions` 表：`default` 槽沿用原路径（`chromium-profile` / `collector-profile` / `session/weibo-cookies.json`），现有登录态一字不动；命名槽按 key 派生 `chromium-profile-<key>`、`collector-profile-<key>`、`session/weibo-cookies-<key>.json`。操作者仍手工换登录态（在槽目录下放 cookies、手动登录），程序不做自动登录。

- 注册与切换：`POST /api/login-sessions` 登记新槽（key 只认 `^[a-z0-9][a-z0-9_-]{0,31}$`，重复注册不改 label）；`POST /api/login-session-switch` 带非空理由切换：先关旧浏览器上下文，再把 adapter/collector（以及注入的 service.submitter）的 profile_dir 与 cookies_path 重绑到新槽。切换与抓取互斥（抓取在切换期间直接拒绝，切换走 `_switch_lock`）；队列里有 `confirmed` / `submitting` 任务时拒绝切换，防止已确认任务被换到另一登录身份下提交；`pending_review` 任务切到新槽后仍可审可提交（用新登录态提交）是预期语义。切换写 `task_events` 队列级审计（`login_session_switched`，带 login_session_id、key 与理由）。
- 队列语义不变：per-identity 的日限/间隔暂不按 profile 分区，全局暂停、60 秒间隔、每日 100 条仍按原语义计算。切换只换身份与落点，单实例互斥体与 `queue` 单行表语义不动。
- 真实模式启动按 DB 里活动槽的路径装配 adapter/collector（`default` 槽即今天的路径）；`GET /api/state` 下发 `login_sessions` 与 `active_login_session`；只读导出顺带导出 `login_sessions`（含派生路径）。界面在抓取区有登录态下拉与切换理由输入，fixture 模式禁用两控件。
- 红测先行（core 槽位注册/门禁、API 切换后重绑重抓、浏览器 fixture 禁用）再实现 v6 与重绑；全量测试结果见提交说明。
## 11. 实施拆分与验收

| 阶段 | 交付 | 验收 |
|---|---|---|
| P0 工程基线 | Python 3.12 venv、依赖锁定、loopback FastAPI、敏感目录忽略 | 空应用可启动，测试命令可重复 |
| P1 领域与存储 | URL 规范化、任务/尝试/事件表、状态机、去重、恢复 | 核心单元测试覆盖全部迁移和恢复 |
| P2 本地闭环 | 原生 UI、fixture、SessionOwner、截图与回执 | 原型 16 项及新增浏览器测试全绿 |
| P3 保护策略 | Windows 跨进程单实例锁、60 秒间隔、每日 100、点击边界持久化、提交前一次重试、暂停与人工解锁 | 副作用边界、双进程和审计测试全绿 |
| P4 真实站点探针与适配 | 只读和表单证据、真实适配器字段映射、默认禁用的真实提交开关 | 已完成：只读探测、字段映射与一次真实自动提交回执验证（见 10.3）；真实提交开关默认关闭，需显式开启 |
| P5 可选打包 | PyInstaller 或等价 Windows 打包探针 | 单独评审；不阻塞本地开发版 |

P0–P3 是可独立验收的本地 MVP；P4 决定能否启用真实微博提交；P5 不属于首版必要路径。工作量估算应在 P4 前按本地 MVP 与真实适配器分开，避免把未知页面工作误算成已完成。

## 12. 风险与未覆盖项

| 风险/缺口 | 处理 |
|---|---|
| 普通表单字段与回执未核实 | 已于 2026-12-07 实测核实（见 10.3）；附件限制、专门权益流程与平台受理结果仍未核实 |
| 平台对重复投诉和自动化行为有限制 | 稳定 ID 去重、人工确认、保守限速、日限和暂停；不保证平台受理 |
| 页面更新导致选择器失效 | 失败关闭、保存证据、暂停队列；维护策略待首次真实变化后评审 |
| 提交后结果不明 | unknown 禁止自动重试，人工查询平台结果 |
| 本地日界理解不一致 | UTC 存储、配置时区统计，补跨日测试 |
| 崩溃发生在浏览器与数据库之间 | 以点击边界和恢复扫描兜底；增加强制终止测试 |
| 敏感产物泄露 | 独立目录、Git 忽略、日志脱敏、不提交认证状态 |

首版不承诺真实微博提交成功率、平台受理结果、固定官方频率阈值、安装包或长期无人值守运行。

## 13. 最终验收口径

本技术路线在以下条件满足时视为审定完成：

- 上述组件、数据、状态、浏览器边界、限速暂停、审计、测试和实施顺序得到用户确认。
- 本地 fixture 的 16 项原型测试及新增实施门禁保持可重复通过。
- 真实微博普通投诉表单与回执已由 2026-12-07 的真实站点实测补齐；附件限制、频率阈值与平台受理结果继续保留为已知边界。
- 后续实施票能够直接引用本文档拆分，而不需要重新决定技术栈、提交执行者、状态机或去重原则。

## 14. 参考材料

- [微博 Web 流程与平台约束报告](https://github.com/ACGNnsj/toolkit/blob/research-weibo-web-flow/.scratch/weibo-batch-report-route/research/07-weibo-web-flow.md)
- [Playwright 单会话与测试替身报告](https://github.com/ACGNnsj/toolkit/blob/research-playwright-harness/.scratch/weibo-batch-report-route/research/05-playwright-harness.md)
- [闭环原型结论](https://github.com/ACGNnsj/toolkit/blob/prototype-report-loop/.scratch/weibo-batch-report-route/prototype/PROTOTYPE.md)
- [Playwright persistent context](https://playwright.dev/docs/api/class-browsertype#browser-type-launch-persistent-context)
- [Playwright 认证状态敏感性](https://playwright.dev/docs/auth#core-concepts)
- [Playwright route.fulfill](https://playwright.dev/docs/api/class-route#route-fulfill)
