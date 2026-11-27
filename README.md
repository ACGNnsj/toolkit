# toolkit

Windows 本机、单用户、单账号的微博举报辅助工具。当前分支交付 **P2 本地 Web 队列与浏览器 fixture 闭环**：从 URL 导入、材料确认到程序执行当前一条，全程只访问本地 fixture，**真实微博提交禁用**。

## 当前边界

- 服务默认只监听 127.0.0.1，浏览器网络守护默认阻断非 loopback 地址。
- 支持文本/CSV 导入、稳定 ID 去重、材料编辑、逐条确认、暂停/继续、当前一条执行、回执和证据查看。
- unknown 必须人工核对；再次举报必须填写新证据和理由、明确批准，并重新完整确认。
- 使用独立 Chromium profile、单 SessionOwner 和单 worker；不读取系统浏览器配置。
- 不访问真实微博，不登录账号，不执行真实举报。P3 的跨进程/强杀保护与 P4 的真实站点适配不在当前交付内。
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

健康检查 http://127.0.0.1:8000/api/health 应返回：

~~~json
{"status":"ok","mode":"fixture","real_submission_enabled":false}
~~~

在终端按 Ctrl+C 停止服务。PYTHONPATH 只在当前 PowerShell 会话中生效。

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

2026-11-27 验证：65 项测试通过，Chromium 149.0.7827.55；除完整 UI 闭环外，还覆盖点击调用异常防重放、启动失败、不可操作控件、严格任务 ID、UTF-8 BOM、每任务独立重试和相对证据路径。

UI 冒烟截图：[P2 成功闭环](docs/evidence/p2-ui-success.png)。

## 后续阶段

P3 按 docs/specs/weibo-batch-report-route.md 和对应实施票推进；当前不得提前启用真实提交，也不得复用系统浏览器配置。
