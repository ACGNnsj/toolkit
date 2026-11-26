# 单条举报任务闭环原型

可丢弃的本地原型，用于验证：URL 导入 → 稳定 ID 去重 → 材料检查 → 逐条人工确认 → 程序仅提交当前一条 → 回执记录 → 重启恢复。

**只使用本地固定 fixture，不访问或提交真实微博。** 页面服务仅绑定 `127.0.0.1`；驱动浏览器的 context 级路由默认阻断所有非 loopback 请求，fixture 中的 `https://example.invalid/must-be-blocked.png` 用来验证守护确实生效。

## 环境

- Python 3.12
- FastAPI + uvicorn + 标准库 `sqlite3`
- Python Playwright（snake_case API）+ 原生 HTML/CSS/JavaScript
- 提交驱动：独立、可见的 Chromium 持久上下文，单 worker / 单 `SessionOwner`

安装：

~~~bat
uv venv --python 3.12 .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m playwright install chromium
~~~

若机器已有 Chromium，可跳过下载并设置：

~~~bat
set PROTOTYPE_CHROMIUM_EXECUTABLE=C:\path\to\chrome.exe
~~~

测试也会自动探测 `%LOCALAPPDATA%\ms-playwright\chromium-*\chrome-win64\chrome.exe`。测试进程的 `TMP` / `TEMP` 固定到原型 `.artifacts/tmp`，避免系统临时目录不可写。

## 运行

~~~bat
.venv\Scripts\python.exe app.py
~~~

打开 <http://127.0.0.1:8000>。导入下列本地场景 URL，填写举报类型、说明、证据，点击“保存并检查材料”，再点击“确认并执行当前一条”：

| fixture | URL | 预期 |
|---|---|---|
| success | `https://weibo.com/123/AbC123?fixture=success` | `submitted`，回执 `FAKE-001` |
| pre-submit-failure | `https://weibo.com/123/AbC124?fixture=pre-submit-failure` | 提交前失败自动重试一次后成功 |
| no-receipt | `https://weibo.com/123/AbC125?fixture=no-receipt` | 点击后无回执，`unknown`，禁止重试 |
| captcha | `https://weibo.com/123/AbC126?fixture=captcha` | `failed` 并暂停队列，不点击提交 |
| selector-drift | `https://weibo.com/123/AbC127?fixture=selector-drift` | `failed` 并暂停队列，不点击提交 |

URL 中真实微博地址仅作为字符串 fixture；适配器始终导航到本地 `/fixture/{scenario}`。

数据位于 `.artifacts/`：

- `prototype.sqlite3`：原始 URL、稳定 ID、材料、状态、回执、错误、截图路径、队列开关；
- `evidence/`：本地证据截图；
- `chromium-profile/`：独立持久浏览器 profile。

默认实际提交间隔 60 秒，每日成功 100 条即暂停。测试将间隔设为 0 秒或注入假时钟/睡眠，不真实等待。停止服务后删除 `.artifacts/` 可重置原型。

## 单条可重复测试命令

在此目录执行：

~~~bat
.venv\Scripts\python.exe -m unittest discover -s tests -v
~~~

单元测试覆盖 canonicalize / 无法识别、重复与人工解锁、状态迁移、提交前一次重试、no-receipt、重启恢复、每日上限及暂停。浏览器测试使用真实 Chromium 跑 success、no-receipt、提交前重试、captcha、selector-drift 五条 UI 闭环，并验证外部请求被阻断、SQLite 与截图落盘。

## 边界

无账号池、无自动采集、无真实验证码处理、无前端框架、无生产打包。普通微博真实表单字段、回执结构、弹层与频率阈值均未核实；本原型不能据此接入真实站点。
