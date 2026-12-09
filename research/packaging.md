# #24 打包分发方案与 Chromium 同捆取舍调研

- 票面：#24（地图 #23 子票 A）。基线：master 856d4b5（2026-12-09）。
- 证据等级：A＝仓内代码 / 本次只读探测；B＝本机实测数值；C＝外部通则（PyInstaller 行为）。
- 本票边界：未改 src/，未建任何打包脚本；探针留 #26。本文只给 #25 拍板用。OCR 链路见同目录 ocr-evidence.md（#27）。

## 结论摘要

- **推荐：onedir 目录分发 + 同捆完整 Chromium + frozen 时数据默认落 %LOCALAPPDATA%。** onefile 不推荐：Chromium 占 payload 大头，单文件只是把 400MB+ 压成一个难维护的巨型 exe，还要每次启动全量解压。
- 复用系统 Playwright 缓存只适合本机自用（现状即如此），不适合分发：目标机仍须装浏览器，且 1255/1228 版本漂移会原样复活。
- 第一版接受无签名 sideload（SmartScreen 点「仍要运行」放行）；签名留到有证书或第三方分发时再议（§5）。

## 1. 现状盘点

### 1.1 启动链

- 入口是 `python -m weibo_report`：`src/weibo_report/__main__.py:14-24` 的 main() 先进 SingleInstance()，再 `uvicorn.run(create_app(), host=127.0.0.1, port=WEIBO_PORT 或 8000)`。【A】
- 仓根无 pyproject.toml / setup.py / spec 文件，靠 `PYTHONPATH=src` + uv 的 .venv（Python 3.12.15）启动；requirements.txt 只固定 fastapi / uvicorn / playwright 三个直接依赖，requirements.lock 固定 16 个传递依赖。【A】
- `create_app()`（`src/weibo_report/app.py:248-283`）装配顺序：解析浏览器可执行文件一次 → `ensure_temp_dir(data_dir)` → 按 `WEIBO_MODE=real` 分真实 / fixture 装配适配器与采集器 → 建 ReportService（SQLite 在 data_dir/report.sqlite3，证据产物在 data_dir/artifacts）。【A】
- 第二入口是只读探针 `python -m weibo_report.probe`：填真实表单、截图、绝不点击提交。【A】`src/weibo_report/probe.py:1-9,34-39` frozen 后须保留为第二 exe 或主 exe 的隐藏参数（实施票定，见 §4）。

### 1.2 路径逻辑（frozen 适配面）

| 路径 | 现行解析 | 依据 |
|---|---|---|
| 数据根 data_dir | `WEIBO_REPORT_DATA_DIR`，否则 `PROJECT_ROOT/data`；PROJECT_ROOT 是 app.py 的 parents[2] | `src/weibo_report/app.py:39,249`；probe 同式 `src/weibo_report/probe.py:34` |
| 数据库 / 配置 / 会话 | data_dir 下 report.sqlite3、llm.json（或 WEIBO_LLM_CONFIG）、session/weibo-cookies.json | `src/weibo_report/app.py:262,281,364` |
| 浏览器 profile | data_dir 下 chromium-profile/（提交）与 collector-profile/（抓取）分离 | `src/weibo_report/app.py:261,268,276` |
| 证据与截图 | data_dir/artifacts/evidence/（上传证据图）、同级提交过程截图 | `src/weibo_report/app.py:283,463-467` |
| 临时目录 | data_dir/tmp/，并导出 TMPDIR/TMP/TEMP 给子进程（不改 tempfile.tempdir 全局） | `src/weibo_report/browser.py:13-28` |
| 静态资源 STATIC | `Path(__file__)` 同目录 static/，挂载 /static | `src/weibo_report/app.py:37,317` |

关键约束：frozen 下 `parents[2]` 会指到解包临时目录，绝不能沿用。程序根应取 `sys.executable` 的父目录（onedir），`_MEIPASS` 只用于只读资源（static），数据根另走 env 或 %LOCALAPPDATA%（§4）。

### 1.3 环境变量全表（frozen 后须保持同名同语义）

| 变量 | 语义 / 默认 | 依据 |
|---|---|---|
| WEIBO_REPORT_DATA_DIR | 数据根覆盖；默认 PROJECT_ROOT/data | app.py:249、probe.py:34 |
| WEIBO_MODE | =real 切真实站点；默认 fixture | app.py:259 |
| WEIBO_PORT | loopback 端口，默认 8000 | __main__.py:18 |
| WEIBO_CHROMIUM_EXECUTABLE | 浏览器可执行路径，优先于自动发现 | app.py:254、probe.py:39 |
| WEIBO_HEADLESS | =1 后台运行 Chromium，默认显示窗口 | app.py:263,270 |
| WEIBO_REAL_SUBMIT | =1 才允许真实模式点击提交 | app.py:265 |
| WEIBO_REPORT_BASE | 真实投诉站基址，默认 REAL_REPORT_BASE | app.py:260、probe.py:36 |
| WEIBO_FIXTURE_BASE_URL | 本地 fixture 服务地址 | app.py:275 |
| WEIBO_RULES_PATH | 自定义关键词规则 JSON | app.py:250 |
| WEIBO_LLM_CONFIG / WEIBO_LLM_BASE_URL / WEIBO_LLM_API_KEY / WEIBO_LLM_MODEL / WEIBO_LLM_TIMEOUT / WEIBO_LLM_DISABLE | 大模型拟定端点配置，优先于 data/llm.json | app.py:364、README 接入大模型段 |
| WEIBO_DEFAULT_REPORT_TYPE | 抓取未命中时的兜底类型 | README 可选环境变量段 |
| WEIBO_TIMEZONE | 每日限额时区偏移（如 +08:00） | app.py configured_timezone |
| PLAYWRIGHT_BROWSERS_PATH | 代码未读，Playwright 运行时读；同捆布局可用它指向包内浏览器 | C（Playwright 通则） |
| LOCALAPPDATA | resolver 拼 ms-playwright 缓存路径 | browser.py:33 |
| TMPDIR / TMP / TEMP | ensure_temp_dir 在启动时写入数据根 tmp | browser.py:24-28 |
| PYTHONPATH | 仅开发启动需要（src 布局），frozen 后不再需要 | README 启动段 |

### 1.4 单实例锁

- `SingleInstance` 用 kernel32 CreateMutexW，互斥体名 ToolkitWeiboBatchReport.SingleInstance（Local 命名空间）。【A】`src/weibo_report/single_instance.py:10-14`
- frozen 下同样有效，与 exe 文件名无关；第二实例在创建任何数据目录 / profile / worker 之前退出。【A】`src/weibo_report/__main__.py:14-24`
- 注意：互斥体名跨版本不变 ⇒ 新旧版本不能并行，升级须先退旧实例。这是既有语义，分发不改。

### 1.5 浏览器发现（打包核心）

- `resolve_executable()` 顺序：WEIBO_CHROMIUM_EXECUTABLE 指定的路径 > `%LOCALAPPDATA%/ms-playwright` 下最新的 `chromium-*/chrome-win64/chrome.exe` > None（交 Playwright 自己找）。【A】`src/weibo_report/browser.py:31-40`
- 三个启动点共用同一解析结果：fixture 的 SessionOwner（`src/weibo_report/app.py:153`）、collector（`src/weibo_report/collector.py:269`）、真实适配器（`src/weibo_report/weibo_adapter.py:252`），另加 probe（`src/weibo_report/probe.py:39`）；均为 `launch_persistent_context`，且仅当 executable_path 有值才传入。【A】
- 实测痛点：Playwright 1.65.2 自带构建缺失（期望 1255、本机只有 1228）时靠旧构建顶上能跑，但这是漂移容忍而非保证。【B】resolver 只认完整 chromium，不认 headless_shell 构建；同捆应放完整 chrome-win64 与现有 glob 对齐，或扩展 resolver 认同捆目录（实施票二选一，探针在 #26 验）。

## 2. 选项对比

| 方案 | 体量 | 冷启动 | 单实例 | data 路径 | 杀毒 / SmartScreen | 升级 | 离线 | 版本漂移 |
|---|---|---|---|---|---|---|---|---|
| **onedir + 同捆 Chromium（推荐）** | 解包约 550-650MB（第 3 节实测相加），zip 分发估 300MB 上下 | 秒开，无解压 | 互斥体不变 | env 或 %LOCALAPPDATA%，不能默认 exe 同级（可能只读） | 无签名仍触发 SmartScreen；多文件普通 exe 误报面小于自解压（C） | 整目录按版本替换，data 独立不动 | 可用 | 浏览器随包锁定 |
| onefile + 同捆 Chromium | 单 exe 约 0.5GB+，Chromium 二进制难压缩，省不下多少 | 每次启动全量解压数百 MB 到临时目录，慢且占盘（C） | 不变 | 最容易指错到解包目录，必须写 frozen 分支 | 自解压形态最招 AV 误报（C） | 替换 exe 即升级 | 可用 | 随包锁定 |
| onedir + 复用系统 Playwright 缓存 | 约 150-180MB | 快 | 不变 | 同 onedir 策略 | 不带 Chromium 则无该误报面 | app 与浏览器分开升级 | 目标机须先跑 playwright install（约 400MB 下载） | 原样复活（本仓吃过的亏） |
| onedir + 首启下载 Chromium | 初始小 | 第一次慢（下载约 400MB） | 不变 | 同 onedir 策略 | 下载器需借 playwright install 子进程或自写 | 浏览器可独立更新 | 无网机器不可用 | 版本可锁，下载源可用性成变量 |

推荐与代价：选 **onedir + 同捆完整 Chromium**。代价是分发物是一个文件夹而非单文件、首次下载大、无签名 SmartScreen。不选 onefile 的理由：payload 被 Chromium 主导，onefile 省的只是外观，付出的是每次解压启动与更高误报面。不选系统缓存的理由：分发目标是别的机器开箱可用；本机自用现状不打包也能跑，不必为它选型。PyInstaller 之外的等价方案（cx_Freeze 等）同为目录形态，结论不变；Nuitka 编译对本仓无额外收益（Playwright driver 是外部子进程文件，照样要带）。【C】

## 3. 体量估算（本机实测，B）

| 组成部分 | 实测大小 | 说明 |
|---|---|---|
| 完整 Chromium（chromium-1228/chrome-win64） | 417MB | 现行 resolver 命中的就是完整构建，同捆应带这一份 |
| headless shell（chromium_headless_shell-1228） | 271MB | 现代码不用（resolver glob 不认它），同捆可不带，省 271MB |
| playwright Python 包 | 116MB（其中 driver 110MB，含 Node 驱动二进制） | frozen 须 collect_all 收录 driver 数据 |
| .venv 全量 | 135MB（Python 3.12.15，uv 管理，无 pip 模块） | 含上面 playwright 包；解释器与 stdlib 本体约 30-50MB（C 估） |
| 本应用源码 + static | <1MB | A：src/weibo_report 全部文件 |

合计：onedir 解包合理区间 **550-650MB**；zip 分发受 Chromium 可压性限制，估 **300MB 上下**（C，#26 探针实测压缩后大小再定）。参照：系统 python 是 3.15.2，与项目 .venv 的 3.12.15 不是同一解释器，打包构建必须用项目解释器（与 #27 的解释器对齐结论一致）。

## 4. frozen 适配清单（实施票工作面，本票只列）

1. **基准路径 helper**：frozen 时程序根取 `sys.executable` 父目录（onedir）；`sys._MEIPASS` 只用于只读资源（static）。数据根默认：frozen → `%LOCALAPPDATA%/WeiboBatchReport`，env `WEIBO_REPORT_DATA_DIR` 优先；非 frozen 维持 `PROJECT_ROOT/data` 不变开发体验。
2. **STATIC 解析**走同一 helper（_MEIPASS/static 优先，回退 `__file__` 同目录）；datas 收录 static/ 全部文件（index.html、app.js、style.css、fixture.html、weibo_replica.html）。
3. **浏览器顺序**扩展为：env 指定 > 同捆目录（exe 同级 browsers/，与现有 `chromium-*/chrome-win64` glob 对齐则免改调用方；或经 PLAYWRIGHT_BROWSERS_PATH）> 系统缓存 glob > None。
4. **PyInstaller 收录**：入口等价于 `python -m weibo_report` 的模块文件；`collect_all('playwright')` 收 driver；缺失的 hidden imports 按探针报错补。.venv 里用 `uv pip` 装 pyinstaller，**不要**把打包依赖混进 requirements.lock（构建环境单独声明）。
5. **probe 入口**二选一：第二 exe，或主 exe 隐藏参数（如 `--probe`），保留只读填表不点击语义。
6. **数据迁移**：首启若新数据根为空而旧根（exe 同级 data/ 或 env 旧指向）存在 report.sqlite3，提示或自动拷贝一份（实施票定，须做外键一致性检查，沿用 v3 迁移在副本上验证的做法）。
7. **不改语义**：ensure_temp_dir 仍建在数据根 tmp/ 下；单实例互斥体名不变；frozen 解压目录不复用作任何持久路径。

## 5. 签名与 SmartScreen（只给结论）

- 无签名 exe 从浏览器下载后首启会触发 SmartScreen 拦截页，操作者点「更多信息 → 仍要运行」可放行。（C 通则）
- onedir 的主 exe 同样触发，只是扫描面小于 onefile 自解压形态。
- 代码签名证书（OV/EV）成本与身份未定；第一版接受无签名分发给操作者本人。若分发对象变成第三方，签名与安装器（Inno Setup / NSIS）升级为前置项，列入 #25 重评触发条件。

## 6. 探针验证方法（留 #26，30 分钟可验）

1. **构建（约 10 分钟）**：临时 uv venv 装 requirements.lock + pyinstaller；spec 用 onedir，入口 `src/weibo_report/__main__.py`，datas 收 static/，collect_all playwright，排除 headless shell。记录产物大小（验第 3 节估算）。
2. **fixture 全链路（约 10 分钟）**：设 `WEIBO_REPORT_DATA_DIR` 到临时空目录（同时验 frozen 数据根默认与 env 覆盖），默认 fixture 模式启动 exe → `/api/health` 应为 fixture；UI 导入一条样例走到 fixture 回执；确认 static 资源 200、数据根下 report.sqlite3 / tmp / evidence 落位正确、exe 目录无写入。注意 loader / loopback 校验：服务只监听 127.0.0.1，验收请求走本机回环。
3. **浏览器与互斥体（约 10 分钟）**：同捆 Chromium 拉起 persistent context（probe 只读填表，或对本地 fixture 页做一次抓取冒烟）；第二次启动 exe 应被互斥体拒绝且不建新目录；断网跑构建后副本，确认 fixture 链路离线可用（真实模式另需登录态，不在本探针内）。

失败判定：任一断言不过即回炉 spec。常见坑按概率排：playwright driver 数据未收全、STATIC 路径解析错误、同捆 Chromium 版本与 playwright 锁定不一致导致 executable_path 绕过失效。

## 7. 给 #25 的拍板建议

- 打包形态：onedir 目录分发，第一版接受无签名。
- Chromium：同捆完整构建并锁版本；系统缓存仅作兜底顺序的最后一档。
- 数据落点：frozen 默认 %LOCALAPPDATA%/WeiboBatchReport，env 可覆盖，旧 data/ 一次性拷贝迁移。
- 重评触发：探针实测解包体超过 800MB 或冷启动超过 30 秒 → 回评 onefile / 首启下载；出现第三方分发需求 → 签名与安装器另开票。

## 附：证据索引

| 结论 | 依据 |
|---|---|
| 启动链与单实例 | `src/weibo_report/__main__.py:14-24`、`src/weibo_report/single_instance.py:10-14` |
| 装配与路径 | `src/weibo_report/app.py:37-39,248-283,317,463-467` |
| 临时目录与浏览器解析 | `src/weibo_report/browser.py:13-40`；三启动点 `app.py:153`、`collector.py:269`、`weibo_adapter.py:252` |
| probe 入口 | `src/weibo_report/probe.py:1-9,34-39` |
| 无打包现状 | 仓根无 pyproject.toml / setup.py / *.spec / *.iss；requirements.txt 仅三个直接依赖 |
| 体量与版本 | 本机 du 实测（第 3 节）；.venv Python 3.12.15、系统 python 3.15.2 |
| PyInstaller / SmartScreen 通则 | C：官方文档与发行通则，数值以 #26 探针实测为准 |