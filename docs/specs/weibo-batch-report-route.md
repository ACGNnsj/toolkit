# 微博批量举报程序技术路线规格

- 状态：已审定（用户于 2026-11-26 批准）
- 日期：2026-11-26
- 修订：2026-12-07 追加第 10.3 节真实站点实测结论与回执口径（见 #14）
- 地图：[ #1 微博批量举报程序技术路线](https://github.com/ACGNnsj/toolkit/issues/1)
- 目标读者：实施、测试与后续维护人员
- 目的地：形成可直接拆分实施任务的技术路线，而不是已经接入真实微博的完成产品

## 1. 目标与边界

首版交付一个 Windows 本机单用户工具：操作者导入自己提供的公开微博 URL，工具整理任务和证据，操作者逐条检查后明确确认，程序只执行当前这一条提交，并保存回执、失败与审计记录。

### 1.1 固定约束

- 单微博账号、单实例、单 worker；UI 只监听 127.0.0.1。
- 输入仅为文本/CSV 中的公开微博 URL；不做搜索、采集、监控或目标发现。
- 不自动判断违规，不允许未经逐条确认的整批提交。
- 程序提交是当前产品决策；验证码、登录失效和异常验证不做绕过。
- 首版默认相邻实际提交至少间隔 60 秒，每日明确成功提交达到 100 条即停。二者是本地可配置安全默认值，不是微博官方阈值，也不是领域模型不变量。
- 真实微博适配器必须通过后续受控实测门禁；本地原型成功不等于真实站点可用。

### 1.2 明确排除

- 多账号、账号池、云端分发、远程控制、并发扩量。
- 私有接口逆向、验证码或平台风控绕过、凭据共享。
- 对同一目标未经新证据和人工解锁的重复举报。
- 首版安装器、自动更新、多人权限、证据导出格式与自动清理策略。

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
- “确认并执行当前一条”必须携带当前任务 ID、当前材料版本和操作者明确动作，不能对整个队列隐式生效。
- 材料在确认后锁定；修改必须回到待检查路径并重新确认。

### 4.2 ReportService

- 唯一任务调度入口，持有单 worker 锁；所有提交都经过同一状态迁移、限速、日限和审计路径。
- 进程启动时先获取 Windows Local 命名空间下的 ToolkitWeiboBatchReport.SingleInstance 命名互斥体，并持有到进程退出。获取失败的第二实例不得创建 worker、浏览器或提交任务，只提示已有实例并退出或打开已有 UI；启动恢复也必须在获得该锁后执行。
- 启动时执行恢复扫描；遗留 **submitting** 先转 **unknown** 并暂停队列。
- 在任何实际点击调用之前，必须先在独立数据库事务中写入并提交 submission_attempts.clicked_at；持久化失败不得调用点击。clicked_at 是保守的点击派发边界，不证明平台已经收到提交。
- 点击调用一旦开始，之后任何异常、断连、超时或进程退出都按 **unknown** 恢复，禁止自动重试；取得明确结果后再写入终态和证据。
- 不依赖 Playwright 测试运行器的 retry 执行业务副作用重试。

### 4.3 SessionOwner / ReportSubmitter

- SessionOwner 独占可见 Chromium 持久上下文，使用独立 user_data_dir，禁止多 worker 共用浏览器会话。
- 使用 Python Playwright snake_case API；原型实测版本为 Playwright 1.65.2。
- 真实站点不使用本地 fixture 的 URL 参数或假回执逻辑。
- 真实适配器在点击前验证目标身份、登录状态、表单和关键控件；无法可靠识别时停止，不做猜测性点击。
- 真实站点的选择器、字段和回执解析只能来自受控页面证据，不从原型反推。
- 真实站点实测确认的表单契约：投诉入口是 service.account.weibo.com/reportspam?rid=<mblogid>&type=1；页面只有两级可点标签（li[node-type=classNode] → li[node-type=tagNode]），所谓“具体原因三级”只存在于二级标签的 tip_str 文案；选中二级标签后要先点“继续投诉”展开说明与细则勾选区；说明写在 textarea[node-type=textEl]，要求非空、不等于 placeholder、不超过 140 字；实名授权状态字段是 input[node-type=userRealAuthVal]（真实页面没有 id）；提交控件是 a.mod-btn[node-type=subBtn]，只有 action-type=submit 才表示可以提交。
- 真实站点的证据字段有两种互斥形态：部分原因要求上传证据图片（#file），部分原因要求填写参考来源链接（#originalUrlTextEl）；同一原因同时要求两者时必须停在提交前交给人工处理。
- 真实站点不返回回执编号：成功回执是 service.account.weibo.com/success 页面 URL，携带 type、from、cat 三个参数；receipt_id 保存该完整 URL，判定成功需要同时满足路径以 /success 结尾且三个参数齐备。
- 投诉自己的微博会被平台拒绝：页面直接渲染“投诉失败……目前无法投诉自己”且不渲染举报表单，适配器按 self_report 暂停，不得猜测点击。
- 点击前必须核对目标身份：隐藏域 #extra_data 的 rid 是数字 mid，链接是 base62 mblogid 时先换算再比较，链接本身已是数字 mid（/detail/<mid>、m.weibo.cn/status/<mid>）时直接比较；链接带作者 uid 时同时比较 r_uid，r_uid 缺失视为无法确认作者。任一不符按 target_mismatch 暂停。
- “继续投诉”控件是说明框与提交控件的唯一展开入口：控件缺失、不可见，或点击后说明框与提交控件都仍不可见，一律按 selector_drift 暂停，不得回退去点其它按钮。toggleeditor=0 的原因不显示说明框，展开成功以提交控件可见为准。
- 说明文字等于说明框当前 placeholder 时平台视为未填写，适配器按提交前错误拒绝，不进入点击。

### 4.4 SQLite 与文件证据库

- SQLite 保存任务、提交尝试、队列状态和追加式审计事件。
- 文件库保存截图、页面证据和必要的诊断产物；数据库只存相对路径和元数据。
- 浏览器 profile、storage state、trace、HAR、截图和日志均按敏感产物管理，禁止提交到 Git。
- 首版证据保留到操作者主动删除，不做自动清理；删除必须同时处理数据库引用和文件。

## 5. 数据模型

### 5.1 tasks

| 字段 | 含义 |
|---|---|
| id | 任务主键 |
| original_url | 操作者提供的原始 URL，始终保留 |
| stable_id / canonical_url | 可靠解析出的微博稳定身份和规范链接；无法识别时为空 |
| report_type / explanation / evidence | 当前举报材料 |
| state | pending_review / confirmed / submitting / submitted / failed / unknown |
| previous_task_id | 再次举报关联的旧任务 |
| receipt_id / error_code | 明确回执（真实站点为成功页 URL）或结构化错误 |
| evidence_image | 结果截图等证据路径 |
| created_at / updated_at / submitted_at | UTC 时间戳 |

实施时增加材料版本或 material_hash，防止确认后内容被替换而未重新确认。

### 5.2 submission_attempts

记录 task_id、attempt_no、started_at、clicked_at、finished_at、outcome、error_code 和证据路径。clicked_at 必须在点击调用前持久化，用来区分“尚未越过点击边界”和“可能已产生提交副作用”；finished_at 和 outcome 单独表示是否取得结果。该边界是限速、审计和恢复的事实来源，不作为平台已受理的证明。

### 5.3 queue

单行保存 paused 和 last_submit_at，其中 last_submit_at 取自最近一次已持久化的 clicked_at。每日成功数按任务的 submitted_at 落入配置时区的哪一天统计；默认使用本机时区，时间戳仍统一保存 UTC。点击与回执跨午夜时，限速按点击日界之前的实际边界计算，成功日限按回执时间对应日期计算。原型暂按 UTC 日期计数，实施时必须完成该时区调整及跨日测试。

### 5.4 task_events

追加记录导入、材料修改、人工确认、暂停/恢复、提交尝试、人工解锁和 unknown 核对。日志不记录密码、完整 Cookie、会话凭据或敏感认证头。

## 6. 状态机与恢复

~~~text
pending_review → confirmed → submitting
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

暂停是队列级开关。验证码、登录失效、选择器变化、异常提示、达到日限和启动恢复都会暂停队列；恢复队列需要操作者明确动作。

当前原型把 failed 也视为终态，再次处理通过新证据、人工解锁和关联任务完成。首版不默认增加 failed → pending_review；若实施要放宽，必须另行评审，避免绕过重新确认。

提交后出现任何无法识别为明确成功的响应，都按 unknown 处理。若真实实测发现稳定的“明确拒绝”回执，再评审是否新增 rejected，首版不凭空预设。

## 7. 去重与再次举报

1. 保留原始 URL；对已知的微博 Web/移动链接规范化并提取稳定 ID，跟踪参数和 fragment 不作为新身份。
2. 无法可靠识别稳定 ID 时允许保留待检查记录，但禁止确认和提交。
3. 同一稳定 ID 默认只导入一个任务；重复导入返回原任务。
4. 删除后重发的新 ID 视为新目标；不得仅凭正文相似自动合并。
5. 再次举报必须同时满足：旧任务已进入终态、补充新证据、操作者明确解锁、新任务关联旧任务、重新完整确认。
6. unknown 旧任务必须先由操作者核对平台结果，不能把解锁当作绕过核对的捷径。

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
