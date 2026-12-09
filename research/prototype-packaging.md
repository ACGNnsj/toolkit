# #26 打包探针实测报告（onedir + 同捆 Chromium）

- 票面：地图 #23 子票 #26 打包探针半路。基线 master 856d4b5，构建解释器 .venv Python 3.12.15。
- 对应拍板（#25）：onedir 目录分发 + 同捆完整 Chromium 锁版本，第一版无签名，frozen 数据默认 %LOCALAPPDATA%（env 可覆盖），系统缓存仅兜底。
- 证据等级：B＝本机实测（命令与原始输出摘要见各节）；A＝仓内代码核对。本机 Windows，uv 0.13.10。
- 边界遵守：未提交 dist、未改 src/（git status 仅未跟踪的 research/，requirements.lock SHA256 前后一致 0D3BBB...34867）；产物全在 gitignored 的 artifacts/probe-packaging/；未访问真实站点、未点击任何真实提交（fixture 链路全程 loopback）。

## 结论先行

| 项 | 结果 | 一句话证据 |
|---|---|---|
| 1 冷启动 | 通过 | 从启 exe 到 /api/health 返回 fixture：2581 ms（首次）/ 1203 ms（默认数据根轮）；远低于 #25 重评线 30 秒 |
| 2 data 路径 | 部分通过 | env 覆盖通过（数据全落 env 目录、exe 目录零写入）；默认路径未实现：无 env 时写到 exe 同级 data/（dist/weibo-report/data/report.sqlite3），不是 %LOCALAPPDATA%/WeiboBatchReport——当前 master 无 frozen 分支，本探针按不改 src 未补，实施票必须补 |
| 3 单实例 | 通过 | 第二实例 exit=1、stderr 提示另一个实例已在运行且未创建浏览器或工作线程、第二数据目录未创建、dist 文件数 774 不变、首实例 health 仍 ok |
| 4 浏览器发现 | 绕过通过、原生未通 | 同捆 browsers/chromium-1228/chrome-win64/chrome.exe（149.0.7827.55）经 WEIBO_CHROMIUM_EXECUTABLE 成功拉起 persistent context 并跑通 fixture 提交（回执 FAKE-001）；但 resolver 原生不认同捆目录（只认 env 指定 + 系统缓存 glob），且 driver 默认指向不存在的 chromium-1255——实施票须二选一：给 resolver 加同捆档，或发版时固定 PLAYWRIGHT_BROWSERS_PATH 并对齐版本 |

- 实测体积：解包 570.7 MB（#24 估 550-650 MB，落区间内；低于 800 MB 重评线）；zip（Optimal）248.2 MB。不含浏览器本体 148.1 MB，其中 _internal 141.0 MB、driver 108.9 MB、browsers/ 422.6 MB、主 exe 7.1 MB。
- 构建可复跑：见第 2 节确切命令（uv pip 装 PyInstaller 6.22.3 后 PyInstaller onedir）。
- 实施票先处理三件事（按风险排序）：(1) resolver 加同捆 Chromium 档并与 playwright 1.65.2 期望的 1255 对齐（现同捆源 1228 仅经 env 绕过跑通，版本错位未消除）；(2) frozen 数据根默认 %LOCALAPPDATA% 分支（含旧 data/ 一次性迁移，与 #25 一致）；(3) 保留本探针的 driver/tmp 结论：driver 默认解析路径不存在时必须靠 env 指路，且系统 TEMP 不可写时须先把 TMP 指到数据根（app 本身 ensure_temp_dir 已做，单独用 driver 的脚本要自理）。

## 1 环境与版本（确切值）

| 组件 | 版本/值 | 来源命令 |
|---|---|---|
| 基线 commit | 856d4b5（master） | git log --oneline -1 |
| Python（构建与运行解释器） | 3.12.15（.venv，uv 管理） | .venv Scripts python.exe --version |
| uv | 0.13.10 | uv --version |
| PyInstaller | 6.22.3（另含 altgraph 0.17.5、pefile 2024.8.26、pyinstaller-hooks-contrib 2026.11、pywin32-ctypes 0.2.3、setuptools 84.2.1、packaging 26.4） | uv pip list |
| playwright | 1.65.2（期望 chromium revision 1255，Chrome for Testing 159.0.8154.6） | requirements.txt；driver/package/browsers.json |
| 同捆 Chromium 源 | LOCALAPPDATA ms-playwright chromium-1228，chrome.exe FileVersion 149.0.7827.55，436026456 字节 | 本机实测 |
| fastapi / uvicorn | 0.165.0 / 0.54.0 | importlib.metadata |

注：.venv 无 pip 模块（python -m pip 报 No module named pip），故用 uv pip install --python .venv Scripts python.exe pyinstaller。该命令只改 .venv，requirements.lock 哈希前后一致（0D3BBB2AEAF11C24A8309704D3A50C34AB62E207527CBEAC00093EA831034867），满足不要混进 requirements.lock。

## 2 构建（可复跑）

### 2.1 临时构建环境

    uv pip install --python .venv\Scripts\python.exe pyinstaller
    .venv\Scripts\python.exe -c "import PyInstaller; print(PyInstaller.__version__)"  (输出 6.22.3)

### 2.2 探针入口与 spec（均在 artifacts/probe-packaging/，gitignored，未进主线）

- entry.py：等价于 python -m weibo_report——multiprocessing.freeze_support() 后委托 weibo_report.__main__:main（即 SingleInstance() + uvicorn.run(create_app(), host=127.0.0.1, port=WEIBO_PORT 或 8000)）。另含两个仅探针的本地冒烟钩子（产品入口不得带）：--probe-driver-check（打印 bundled driver 解析出的 chromium 路径后退出）、--probe-chromium-smoke 加 exe 与 html 参数（用 bundled driver 以指定 exe 无头拉起并加载本地 fixture 页）。
- probe.spec：onedir（EXE exclude_binaries + COLLECT）；pathex 指 src/；datas 收 src/weibo_report/static/ 全部 5 文件到 _MEIPASS/weibo_report/static（对应 app.py:37）；collect_all 收 playwright driver（实测 108.9 MB）；hidden imports 补 uvicorn 协议组与 weibo_report.weibo_adapter/collector；excludes 仅 tkinter/matplotlib/numpy/pandas。不收 headless shell：构建期与产物内均无 headless 目录（实测计数 0）。

### 2.3 构建命令（原样复跑，仓根执行）

    .venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --distpath artifacts\probe-packaging\dist --workpath artifacts\probe-packaging\build artifacts\probe-packaging\probe.spec

构建日志 artifacts/probe-packaging/logs/build2.log（尾行 Build complete，exit 0）。唯一 warning 为 Hidden import tzdata not found（本应用未用，不影响运行）。

### 2.4 同捆 Chromium（可执行做法）

    Copy-Item -Recurse $env:LOCALAPPDATA\ms-playwright\chromium-1228 artifacts\probe-packaging\dist\weibo-report\browsers\chromium-1228

布局 dist/weibo-report/{weibo-report.exe, _internal/, browsers/chromium-1228/chrome-win64/chrome.exe}，文件总数 774。关键约束（已实测）：当前 resolve_executable()（src/weibo_report/browser.py:31-40）只读 WEIBO_CHROMIUM_EXECUTABLE 或 LOCALAPPDATA/ms-playwright 下 chromium-*/chrome-win64/chrome.exe glob，不读同捆 browsers/；Playwright 本体默认解析到 _internal/playwright/driver/package/.local-browsers/chromium-1255/...（不存在）。故探针用 env 指路（见 3.4），实施票须给 resolver 增加同捆目录一档（排在系统缓存之前），或统一用 PLAYWRIGHT_BROWSERS_PATH 指向同捆根——二者择一，须与 1255 版本对齐一起定（见第 5 节）。

## 3 四项验证（命令与原始输出摘要）

运行环境变量（除标注外四轮一致）：WEIBO_PORT=18126（轮次3 用 18127/18128）、WEIBO_CHROMIUM_EXECUTABLE 指同捆 chrome.exe 绝对路径、WEIBO_HEADLESS=1、fixture 模式（不设 WEIBO_MODE，默认 fixture；WEIBO_FIXTURE_BASE_URL=http://127.0.0.1:端口）。

### 3.1 冷启动耗时（通过）

方法：Start-Process weibo-report.exe（隐藏窗口、输出重定向到日志）计时，轮询 GET /api/health 直至成功。轮1（env 数据根 artifacts/probe-packaging/data-default）原始输出摘要：PID=42332，COLD_START_MS=2581，HEALTH status ok mode fixture real_submission_enabled false，日志确认 Uvicorn running on http://127.0.0.1:18126。

轮3（默认数据根，18127 端口）复测 COLD_MS=1203。结论：onedir 无解压冷启约 1.2-2.6 秒，远低于 30 秒重评线。

### 3.2 data 路径（部分通过：env 子项通过，默认子项未实现）

子项 A — env 覆盖（WEIBO_REPORT_DATA_DIR）：通过。启动前数据根为空目录；启动后出现 report.sqlite3、tmp/（ensure_temp_dir 落位）、artifacts/；fixture 提交后另有 chromium-profile/ 与 artifacts/task-2-submitted.png。dist 文件清单轮1/轮2 未新增（均为 774），即 exe 目录零写入。任务2 回执 EXECUTE_OK_STATE=submitted RECEIPT=FAKE-001，evidence_image=task-2-submitted.png，execute 1999 ms。

static 全部 200：根路径 200（3418 字节）、/fixture/success 200、/static/index.html 200、app.js 200（16377 字节）、style.css 200、fixture.html 200、weibo_replica.html 200（13959 字节）。datas 布线正确。

子项 B — 默认路径（无 env）：未实现，与 #25 不一致。轮3 无 env 启动 health 1203 ms ok，但新增 dist/weibo-report/data/report.sqlite3（exe 同级 data/），dist 774 到 775，_internal/data 不存在。根因 create_app 默认 PROJECT_ROOT/data（src/weibo_report/app.py:249）。实施票必须加 frozen 分支指向 LOCALAPPDATA/WeiboBatchReport 并做旧 data 迁移。轮3 的 dist/data 已清理恢复 774。

附带发现：URL 须带 stable_id（detail/status 形态，core.py:21-49）；纯 loopback URL 任务 confirm 409 且队列 paused，属既有门禁；execute 前需 pause paused=false（轮2 实测）。

### 3.3 单实例（通过）

方法：首实例运行中以不同数据目录 data-second 再启同 exe 同端口。结果 SECOND_EXIT=1 ELAPSED_MS=1441，stderr 为另一个实例已在运行提示，SECOND_DATADIR_EXISTS=False，DIST 774 不变，首实例 health 仍 ok。互斥体在建目录前拒绝（single_instance.py:28-30）。

### 3.4 浏览器发现（绕过通过、原生未通）

1. driver 默认解析指向不存在的 .local-browsers/chromium-1255/.../chrome.exe（Test-Path False）。
2. 未设 TMP 时 mkdtemp EPERM 于系统 TEMP（exit 1）；TMP 指 tmp-smoke 后成功。app 链路 ensure_temp_dir 已规避，裸 driver 脚本须自理。
3. 同捆 exe 指路冒烟 exit 0（7076 ms）；frozen app 经 WEIBO_CHROMIUM_EXECUTABLE 拉起 persistent context 跑通回执 FAKE-001。删 env 后回退系统缓存或缺失 1255，目标机必失败。版本错位 1228 vs 1255：能跑非锁定一致，实施票须补 1255 复跑。

## 4 体积实测（对照 #24）

解包 570.7 MB（774 文件，估 550-650）；browsers/ 422.6 MB；_internal/ 141.0 MB 其中 driver 108.9 MB；不含浏览器 148.1 MB；主 exe 7.1 MB；headless shell 0 未收录；zip Optimal 248.2 MB（估约 300）。低于 800 MB 重评线。

## 5 失败面清单

F1 resolver 不认同捆（阻断：加同捆档或 PLAYWRIGHT_BROWSERS_PATH）。F2 版本错位 1228 vs 1255（须同捆 1255 复跑）。F3 frozen 默认数据根未实现（须加 LOCALAPPDATA 分支+迁移）。F4 系统 TEMP 不可写 EPERM（app 已规避，独立脚本自理）。F5 无签名 NotSigned（与 #25 一致，MOTW 未验）。F6 端口冲突 exit=3 Errno 10048 英文无中文引导（建议修复）。F7 tzdata hidden import 缺失（无碍）。F8 控制台中文乱码（仅呈现）。阴性：static、driver 收录、headless 排除均无问题。

## 6 已验与未验

已验：构建复跑、冷启、env 全链路、static 200、单实例、env 指路浏览器、端口冲突、体积签名基线。未验：无 env 目标机发现、1255 全链路、LOCALAPPDATA 默认根与迁移、真实下载 SmartScreen、真实模式、probe 第二 exe frozen 化、断网运行、AV 扫描。

## 7 产物与复核路径

本报告 research/prototype-packaging.md。构建目录 artifacts/probe-packaging/（dist/weibo-report 774 文件、zip 248.2 MB、entry.py、probe.spec、build/、logs/、data-default/、tmp-smoke/）。进程已全退（残留 0，18126/18127/18128 REFUSED），git status 仅 research/ 未跟踪。

## 附：证据索引

启动链单实例 src/weibo_report/__main__.py:13-23、single_instance.py:28-30；数据根 app.py:39,249；浏览器 browser.py:31-40、app.py:254；临时目录 browser.py:13-28；static app.py:37,317；回执 app.py:229、fixture.html:31；stable_id core.py:21-49,677-678。
