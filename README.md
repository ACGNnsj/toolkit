# toolkit

Windows 本机、单用户、单账号的微博举报辅助工具。当前分支交付 **P3 提交保护、单实例与完整本地 fixture 闭环**：从 URL 导入、材料确认到程序执行当前一条，全程只访问本地 fixture，**真实微博提交禁用**。

## 当前边界

- 服务默认只监听 127.0.0.1，浏览器网络守护默认阻断非 loopback 地址。
- 支持文本/CSV 导入、稳定 ID 去重、材料编辑、逐条确认、暂停/继续、当前一条执行、回执和证据查看。
- unknown 必须人工核对；再次举报必须填写新证据和理由、明确批准，并重新完整确认。
- 使用独立 Chromium profile、单 SessionOwner 和单 worker；不读取系统浏览器配置。
- Windows Local 命名互斥体阻止第二实例创建数据目录、profile 或 worker。
- 每次提交都有 attempt 审计；clicked_at 独立事务提交成功后才允许浏览器点击，点击后异常一律 unknown，禁止自动重放。
- 实际点击至少间隔 60 秒；每个配置时区自然日明确成功 100 条后立即暂停。
- 不访问真实微博，不登录账号，不执行真实举报。P4 的真实站点适配不在当前交付内。
- 运行数据写入 data/，证据等产物写入 artifacts/；数据库和 API 只使用证据相对文件名，运行文件均被 Git 忽略。

## 环境准备

需要 Windows 和 [uv](https://docs.astral.sh/uv/)。Python 3.12 由 uv 提供，不要求修改系统 Python。

在仓库根目录的 PowerShell 中执行：

~~~powershell
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.lock
~~~

requirements.txt 固定三个直接依赖；requirements.lock 固定本次验证的完整依赖环境。

测试与执行需要 Chromium。已有 Playwright Chromium 时会自动使用；也可通过 WEIBO_CHROMIUM_EXECUTABLE 指定 chrome.exe，或安装独立浏览器：

~~~powershell
.venv\Scripts\python.exe -m playwright install chromium
~~~

## 启动与操作

~~~powershell
$env:PYTHONPATH = "src"
.venv\Scripts\python.exe -m weibo_report
~~~

打开 http://127.0.0.1:8000/：

1. 每行粘贴一个公开微博 URL，或粘贴带 url 表头的 CSV；本地测试 URL 可用 ?fixture=success 等参数。
2. 保存举报类型、说明和证据，然后选择“仅确认当前材料”或“确认并执行当前一条”。
3. 程序使用独立 Chromium 会话打开本地 fixture，保存截图与回执；不会访问 URL 中的真实微博域名。
4. 查看 submitted / failed / unknown。unknown 先保存人工核对，再决定是否以新证据解锁再次举报。

可选环境变量：

- WEIBO_HEADLESS=1：后台运行 Chromium；默认显示独立浏览器窗口。
- WEIBO_REPORT_DATA_DIR：改变数据库、profile 和证据的根目录。
- WEIBO_FIXTURE_BASE_URL：改变本地 fixture 服务地址，默认 http://127.0.0.1:8000。
- WEIBO_CHROMIUM_EXECUTABLE：指定 Chromium 可执行文件。
- WEIBO_PORT：改变 loopback 服务端口，默认 8000。
- WEIBO_TIMEZONE：每日限额的 UTC 偏移，例如 +08:00；默认使用系统时区。

健康检查 http://127.0.0.1:8000/api/health 应返回：

~~~json
{"status":"ok","mode":"fixture","real_submission_enabled":false}
~~~

在终端按 Ctrl+C 停止服务。PYTHONPATH 只在当前 PowerShell 会话中生效。第二个实例会立即退出并提示已有实例，不会创建自己的运行数据或浏览器。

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

## 运行测试

~~~powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
~~~

测试使用标准库 unittest，并实际启动、请求和关闭 loopback uvicorn 与真实 Chromium，不需要额外测试框架或真实网络目标。受限环境若出现 playwright-artifacts EPERM，可将 TEMP 和 TMP 指向仓库内的 artifacts/test-tmp 后重跑。

2026-11-27 验证：78 项测试通过，Chromium 149.0.7827.55；除完整 UI 闭环外，还覆盖点击调用异常防重放、浏览器启动失败资源清理、非对象请求体校验、不可操作控件、严格任务 ID、UTF-8 BOM、每任务独立重试、相对证据路径、点击审计失败、跨午夜限额、真实强杀恢复、第二进程零副作用和敏感错误脱敏。重试由已提交的 clicked_at 决定，日限由 SQLite julianday 统一时间坐标后计算。

UI 冒烟截图：[P2 成功闭环](docs/evidence/p2-ui-success.png)。

## 后续阶段

P4 真实站点适配仍需按 docs/specs/weibo-batch-report-route.md 单独验证；当前不得启用真实提交，也不得复用系统浏览器配置。
