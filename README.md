# toolkit

Windows 本机、单用户、单账号的微博举报辅助工具。当前分支只交付 **P0 Python 工程基线**：应用可启动、测试可运行、本地目录已建立，并明确保持**真实微博提交禁用**。

## 当前边界

- 服务默认只监听 127.0.0.1。
- 当前只有首页和 /api/health，不包含任务、数据库或浏览器提交实现。
- 不访问真实微博，不登录账号，不执行举报；P4 真实站点适配仍需另行验证。
- 运行数据写入 data/，证据等产物写入 artifacts/；两者中的运行文件均被 Git 忽略。

## 环境准备

需要 Windows 和 [uv](https://docs.astral.sh/uv/)。Python 3.12 由 uv 提供，不要求修改系统 Python。

在仓库根目录的 PowerShell 中执行：

~~~powershell
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.lock
~~~

requirements.txt 固定三个直接依赖；requirements.lock 固定本次验证的完整依赖环境。

## 运行测试

~~~powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
~~~

测试使用标准库 unittest，并实际启动、请求和关闭 loopback uvicorn 服务，不需要额外测试依赖或真实网络目标。

## 启动

~~~powershell
$env:PYTHONPATH = "src"
.venv\Scripts\python.exe -m weibo_report
~~~

打开：

- 首页：http://127.0.0.1:8000/
- 健康检查：http://127.0.0.1:8000/api/health

健康检查应返回：

~~~json
{"status":"ok","mode":"fixture","real_submission_enabled":false}
~~~

在终端按 Ctrl+C 停止服务。PYTHONPATH 只在当前 PowerShell 会话中生效。

## 后续阶段

P1–P3 按 docs/specs/weibo-batch-report-route.md 和对应实施票推进；当前不得提前启用真实提交，也不得复用系统浏览器配置。
