
---

## 2. OCR 环节

### 2.1 本机实测安装状态（B，只读探测）

| 探测 | 结果 |
|---|---|
| `where tesseract` | 未找到（INFO: Could not find files） |
| 默认 `python`（3.15.2，`C:\\Users\\ASUS\\AppData\\Local\\Programs\\Python\\Python315`）`import` 检查 | `pytesseract/easyocr/rapidocr_onnxruntime/paddleocr/paddle/cv2/PIL/winrt/winsdk` 全部 False；`pip list` 无 OCR 相关包 |
| Python 3.14.8 全局环境 | `rapidocr-onnxruntime 1.2.3`、`onnxruntime 1.31.1`、`opencv-python 5.0.0.93`、`pillow 13.0.0` 可用；`winrt-Windows.Media.Ocr 4!10.0.28000.2705`（含 Foundation/Globalization/Graphics.Imaging/Storage/Streams 一组）可用；`paddleocr/paddle/pytesseract/easyocr` 仍无 |
| RapidOCR 模型体积（实测文件大小） | `ch_PP-OCRv3_det_infer.onnx` 2,432,880 B + `ch_PP-OCRv3_rec_infer.onnx` 10,690,752 B + `ch_ppocr_mobile_v2.0_cls_infer.onnx` 585,532 B ≈ 13.7 MB（包目录合计约 14 MB，不含 cv2 113 MB 与 onnxruntime 本体） |
| Windows OCR 语言 | `available_recognizer_languages = [en-US, zh-Hans-CN]`；`try_create_from_language(zh-Hans-CN)` 返回可用引擎（本机已装中文语言包） |
| 本仓依赖 | `requirements.txt` 只有 `fastapi/uvicorn/playwright`，OCR 零依赖声明。【A】`requirements.txt:1-3`——即「系统装了」不等于「本项目环境能 import」，打包/复现时须显式补依赖或固定解释器 |

系统：Windows 10.0.26300.9974。【B】

### 2.2 候选对比表

| 维度 | Tesseract（chi_sim） | RapidOCR（rapidocr-onnxruntime） | PaddleOCR（本体） | Windows.Media.Ocr |
|---|---|---|---|---|
| 中文截图精度 | 干净印刷体尚可；照片/低清/聊天截图显著弱于 PP-OCR 系。【C】第三方同场基准：中文与单据场景 PaddleOCR 全对、Tesseract 有数字误读。【C】`docsapi.co` PaddleOCR vs Tesseract 基准（2026-06-17/11-03 更新） | PP-OCRv3 中英模型同源导出，精度与同级 PaddleOCR 接近。【C】官方仓 RapidAI/RapidOCR；本机合成样本 6/6 精确（见 2.3）。【B】 | 最高潜力档（PP-OCRv5/v6），拍照歪斜、手写、多语更强。【C】PaddleOCR 3.0 技术报告（arXiv:2507.05595） | 内置引擎对齐清晰截图可用；本机合成样本：清晰/模糊精确、半尺寸小图空结果。【B】 |
| 安装体积 | 本体数十 MB 级（官方 Windows 预构建）+ `chi_sim.traineddata` 另下（官方 tessdata 仓，fast 版数 MB、best 版更大）。【C】tesseract-ocr 官方 README/Installation | 模型 13.7 MB + onnxruntime + opencv（本机实测；opencv 占大头约 113 MB，若项目已依赖 PIL/numpy 仍需另装 cv2）；pip 一条命令。【B】 | 最重：`paddlepaddle` 本体数百 MB 级 + 首次运行下载模型；且对 Python 版本挑剔。【C】官方安装文档（未本机实测数值，标 C） | 零安装（系统组件）；代价是中文语言包须已装，本机已装。【B】 |
| 运行依赖（本机是否已装） | **未装**：无二进制、无 pytesseract。【B】 | **3.14 已装可 import**（`RapidOCR()` 构造成功）；3.15 默认解释器无。【B】 | **未装**：两解释器均无 paddle/paddleocr。【B】 | **3.14 已装可调**（winrt 一组包）；3.15 无。异步调用需走 `StorageFile->BitmapDecoder->recognize_async`。【B】 |
| 速度（单行短图，本机合成） | 未测（未安装） | 冷启动首张约 3.8 s（含模型加载），其后每张 1.8-2.6 s。【B】 | 未测（未安装）；纯 CPU 同级模型通常慢于 ONNX 导出。【C】 | 每张 0.00-0.04 s（同批样本）。【B】 |
| 置信度输出 | TSV 输出逐词置信度（0-100）。【C】官方 tessdoc Output Formats | 逐文本框返回 `score`（0-1）。【C】RapidOCR 官方文档 v1.4.4；本机实测单框 0.832-0.917。【B】 | 逐框置信度，与 RapidOCR 同源接口。【C】 | **无逐词/逐框置信度**：`OcrWord` 只有 `text` 与 `bounding_rect`。【B+C】本机实测 `OcrWord` 无 `confidence` 属性（AttributeError）；Microsoft Learn `Windows.Media.Ocr.OcrWord` 页同样只列 Text/BoundingRect |

### 2.3 合成样本实测（B，本票自造，非公开图、非真实取证图）

方法：PIL + msyh.ttc 28px 黑字白底，2 句（`刷单兼职日结垫付返利`、`加微信私信我领资料扫码进群`）× 3 变体（原图 320/404px 宽、缩小一半 160/202px 宽、高斯模糊 σ≈1.2），共 6 图。RapidOCR 用默认 PP-OCRv3 模型；Windows 用 `zh-Hans-CN`。判定：整串精确相等。

| 样本 | RapidOCR | Windows.Media.Ocr |
|---|---|---|
| clean-clean（320×68） | 精确，3.84 s（首张含加载），score 0.832 | 精确，0.04 s |
| clean-small（160×34） | 精确，2.09 s，score 0.900 | **空结果**，0.00 s |
| clean-blur（320×68） | 精确，2.21 s，score 0.898 | 精确，0.01 s |
| chat-clean（404×68） | 精确，3.77 s，score 0.864 | 精确，0.01 s |
| chat-small（202×34） | 精确，1.82 s，score 0.870 | **空结果**，0.00 s |
| chat-blur（404×68） | 精确，2.62 s，score 0.917 | 精确，0.01 s |

读法（注意上限）：合成图是「单行、纯黑纯白、已知字体」，6/6 只能证明链路通，不能外推真实截图（聊天 UI、表情、描边、压缩痕）。有信息量的差分是两点：① 小字号下 Windows 直接交白卷而 RapidOCR 照常出字；② RapidOCR 的 score 在「全对」样本也只有 0.83-0.92，门槛不能拍脑袋设 0.95。样本图未落入仓库（仅系统 Temp）。

### 2.4 选型建议（供拍板，非本票代码）

- 首选 **RapidOCR**：本机已装、模型 13.7 MB、逐框置信度、pip 可装进项目环境。代价：引入 `onnxruntime+opencv`，须锁版本进 `requirements.lock`，且默认解释器与项目现行 Python 版本要对齐（本机 OCR 只在 3.14，项目默认 `python` 是 3.15——落地前须先定解释器）。
- Windows.Media.Ocr 只作**副手/交叉核对**：快且免费，但无置信度、小图空转，单独用无法做 §3 的低置信分级。
- Tesseract 不推荐作截图主引擎：未安装、中文截图精度最弱（C），唯一优势是无重型运行时；除非打包体积压倒一切。
- PaddleOCR 本体不推荐：精度上限最高但依赖最重、未安装，RapidOCR 已是其模型 ONNX 导出，能拿到大部分收益。若探针证明 PP-OCRv3 不够，再升 RapidOCR 的 v4/v5 模型文件而非引入 paddle 本体。

### 2.5 外部视觉识别 API（仅备选，不默认推荐）

仅当「接受按张计费 + 证据图外发第三方」被拍板时才成立。代价须写明：① 每图调用成本与限流；② 取证图含人脸/昵称/可能的个人信息，外发即数据出境与留存风险，与本工具「只读本地、loopback、操作者确认」的既有边界冲突；③ 需 API Key 管理与失败重试。本地引擎已够用时不应引入。【A（既有边界，见 `src/weibo_report/llm.py:7` 密钥只落本地）/ C（服务形态）】

---

## 3. 审读环节：OCR 文本怎么进判定、失败怎么标、图落哪

### 3.1 OCR 文本的定位：进 planner 做「新增来源的一次拟定」，不进自动判定（A）

现管线：collector 抓正文 -> `planner_propose(post.text, repost_of=...)` 拟定 -> 落任务时存 `proposal_confidence/proposal_notes`（含规则键与命中词）-> 操作者人工确认后才可提交。【A】`src/weibo_report/core.py:1202-1221`、`src/weibo_report/core.py:1066-1077`（`_proposal_notes`）、`src/weibo_report/planner.py:37-44`（`Proposal` 结构）。

关键词拟定的既有语义（OCR 应复用、不得另起一套）：

- 无命中返回空 `report_type` + `confidence=none` + 备注「未匹配到可投诉类型，请人工选择」。【A】`src/weibo_report/planner.py:224-240`
- 命中按 `weight × 命中数` 定档：≥3 high、2 medium、其余 low；说明文案取规则模板。【A】`src/weibo_report/planner.py:261` 附近 `_best`（以仓内现行行为为准）。
- 转发条只扫自有文字（标记后、首个 @/【前）。【A】`src/weibo_report/planner.py:205-222`

图片型条的特殊性：图里文字才是内容正文。若把 OCR 文本当普通 `post.text` 喂 `propose()`，会与自有文字混扫、且命中依据不可审计。建议（供实施票定）三原则：

1. OCR 文本单独成源：拟定结果的 `proposal_notes` 须带 `来源=OCR(引擎/最低置信/框数)` 与命中词在 OCR 原文中的位置线索，操作者点开能对照原图核。现 `Proposal.notes` 与 `matched` 字段可承载，不必加新列（落票时确认存储够用）。
2. OCR 文本匹配置信与 planner 置信分开记：图糊导致 OCR 读错字时，planner 的 high 是假 high。最终对外只呈现合成后的建议强度，且 OCR 低置信时封顶为 low（见 3.2）。
3. LLM 拟定路径同理：把 OCR 文本喂模型时须在 prompt 中声明「以下为 OCR 转写，可能有误」，且保留现行 quote 逐字校验——OCR 错字产生的假 quote 会被现有校验挡下回退关键词，这正是要的。【A】`src/weibo_report/planner.py:370` 起 `LlmPlanner.propose` 与 quote 校验逻辑。

### 3.2 失败/低置信：标「待人工看图」，永不自动判无（A）

现系统的「无可投诉」只有操作者亲手 dismissed 一条路：dismiss 要求理由非空、只许从 pending_review 进、并可恢复。【A】`src/weibo_report/core.py:941-964`。批量确认只挑已拟定条：`confidence=default` 的被排除、人工逐条确认。【A】`src/weibo_report/static/app.js:173-175`。

OCR 失败面须全部落进「待人工看图」（状态仍 `pending_review`，加标注、排除批量确认、给操作者看图入口），枚举：

| 失败面 | 标记 | 理由 |
|---|---|---|
| 下载失败/403/登录跳转/超 10MB | `待看图：取图失败（桶名）` | 不知道图里有什么，不能判无 |
| OCR 零框/空文本 | `待看图：OCR 无结果` | 空≠无违规（§2.3 Windows 小图就是交白卷） |
| 最低框置信 < 门槛（§4 定） | `待看图：OCR 低置信` | 错字会造假命中也会漏真命中 |
| OCR 文本无关键词命中 | `待看图：图内文字无命中` | 文本拟定为 none，图可能还有非文字内容（表情包、截图海报） |
| 图内文字命中但置信低 | 可拟定但封顶 low + 标注 | 命中词可能读错，须看图核 |

关键约束：以上五种都不自动走 dismissed、不自动填默认举报类型（现 `propose_or_default` 的 default 回退对图片型条禁用）。70 号的教训正是反面教材——它本应停在待审而非被「文本判定不举报」；虽然后来明确标可恢复，但新 OCR 管线不得再产生同类自动改判。

### 3.3 落盘路径与脱敏（A，与票面口径有出入，见 §5）

以代码为准（票面 `artifacts/evidence/` 与仓根 `artifacts/` 不同）：

| 用途 | 代码路径 | 依据 |
|---|---|---|
| SQLite / 配置 / 会话（敏感） | `data/`（`WEIBO_REPORT_DATA_DIR` 可覆盖，默认仓根 `data/`）：`report.sqlite3`、`llm.json`、`session/weibo-cookies.json`、`chromium-profile/`、`collector-profile/` | `src/weibo_report/app.py:249-283` |
| 操作者上传的证据图 | `data/artifacts/evidence/<uuid>.<ext>`（`artifact_dir = data_dir/artifacts`，端点再拼 `evidence/`） | `src/weibo_report/app.py:283`、`src/weibo_report/app.py:463-467` |
| 提交过程截图（回执留档） | 同 `artifact_dir` 下按任务生成，经 `/api/evidence/{task_id}` 回读（且校验必须在 artifact_dir 内） | `src/weibo_report/app.py:162-172`、`src/weibo_report/app.py:605-612` |

分工结论：

- 取证图（collector 下载的微博图）与上传证据图是同一种东西（都是要拿去填表单的图片文件），**允许复用同一 `data/artifacts/evidence/` 目录与同一套后缀/大小门**；但须分名防撞（建议 `evidence/` 下加来源前缀或子目录如 `collected/`，来源写进任务标注），因为 `material_hash` 把 evidence 路径算进材料指纹【A】`src/weibo_report/core.py:129-135`，复用同名文件覆盖会悄悄改变已确认材料。
- 复用作 evidence 文件：可以，但有硬条件——图片型举报原因的确认门要求 evidence 是「存在且后缀在名单内」的本地文件【A】`src/weibo_report/core.py:99-110`；`weibo_adapter._handle_evidence` 在 `images-uploader=1` 时直接 `set_input_files(evidence)` 上传该文件【A】`src/weibo_report/weibo_adapter.py:380-400`。即下载图原样落盘、任务 evidence 指向它，就能直接走通；但若该原因同时要链接（`is_evidence_url=1`），系统明确只支持单一 evidence 字段、会报错【A】`src/weibo_report/weibo_adapter.py:382-385`——这类条 OCR 图只能作审读材料，不能当提交证据，须在界面分开标。
- `data/` 与仓根 `artifacts/` 的既有分工：`data/*` 与 `artifacts/*` 都在 `.gitignore` 内（仓根 `artifacts/` 现放一次性探针脚本与测试临时产物）。【A】`.gitignore`（`data/*`、`artifacts/*` 两节）真证据只应进 `data/artifacts/`，勿往仓根 `artifacts/` 写。
- 脱敏：现有 `redact_sensitive` 只抹日志里的 cookie/authorization/password，不处理图内个人信息。【A】`src/weibo_report/core.py:118-126` OCR 文本入任务/日志前至少要做与现有关键词对齐的掩码评估（手机号/身份证词面已有隐私规则关键词可复用）；图本体不脱敏（脱敏后就不是证据），靠「不入库 git、不外发、不进日志」三条守。
- 保留期：**代码现无清理/过期逻辑**（端点只写入、回读无删除）。【A】建议实施票定：下载的非证据图（仅供审读、未被选作 evidence 或已被 replaced）在任务终态后按期清理；被选作 evidence 且已提交的保留随审计。数值本票不定（需与队列量一起算）。

---

## 4. 探针验证方法

### 4.1 样本：只用公开/自有图，禁止真实取证图外发

已用（本票，两引擎可复跑）：PIL 合成单行图 6 张（§2.3）——只验链路与差分，不验真实截图。

建议实施前探针补两组自有样本（均不含真实他人取证图）：

1. 自制聊天截图样张（本机账号互发、含已知违规词与正常词、带气泡/表情/描边），覆盖：清晰、半尺寸、轻糊、深色气泡白字、长图多行。
2. 公开许可的中文截图样本（自建或 CC0，勿抓微博图当样本库落仓）。

真实微博图档（mw690/large）的 OCR 精度须在立项探针时以「只读 HEAD + 本地 OCR、不保存样本」方式补测；本票未测（边界禁止下载）。

### 4.2 判定阈值建议（B+C，待真实样本复核）

- RapidOCR 逐框 score：合成全对样本为 0.83-0.92，故门槛建议「重点框（命中关键词所在框）score ≥0.80 才算可信命中；任一框 <0.60 或零框 -> 待看图」。0.80/0.60 是起点建议，须用 4.1 的自制样张标定后定死，不要直接抄。
- Windows.Media.Ocr 无置信度，只能用结果面分级：空结果 -> 待看图；非空只作交叉核对（与 RapidOCR 文本不一致 -> 待看图）。不拿它单独放行。
- planner 侧：OCR 来源的拟定置信封顶规则——命中框全 ≥0.80 才可出 medium 以上；命中框 <0.80 封顶 low；无命中不等于无违规（3.2）。
- 速度门槛：RapidOCR 单图预算按冷启动 4 s、热机 2.5 s 估（本机长行多行图会更久），队列批量须异步/分批，禁止在 collector 同步路径里逐图阻塞。（B，合成单行值；真实长图未测）

### 4.3 失败面枚举（探针须逐项复现并留标注）

取图类：403 防盗链、重定向登录、404 图已删、>10MB、格式为 webp/gif 等非真实名单格式。OCR 类：零框、小字号空转（WinRT 已实证）、低置信错字（形近字）、旋转/倒置、深底白字、多行阅读顺序乱序、表情/贴纸干扰框。审读类：OCR 无命中但图有非文字内容、命中词读错成另一词误判、转发条图内文字误当自有文字。每一项的期望产出都是「待人工看图」，无一例外落自动改判。

---

## 5. 票面口径与实测/代码不符清单

1. **证据路径**：票面说 `artifacts/evidence/`，代码实为 `data/artifacts/evidence/`（`artifact_dir = data_dir/artifacts` 后再拼 `evidence/`）。【A】`src/weibo_report/app.py:283`、`src/weibo_report/app.py:463` 写错会把真图写进仓根探针区。
2. **10MB 不是统一门**：只卡 `POST /api/evidence-file` 上传端点；确认门不查大小，>10MB 手填路径可确认、提交时才失败。【A】`src/weibo_report/app.py:38,461`；`src/weibo_report/core.py:99-110` 新下载管线必须在落盘处补大小门。
3. **真实格式名单**：票面「只认 .png/.jpg/.jpeg」对真实模式成立，但 fixture 模式本地仍认 `.webp`，且前端文件框 `accept` 硬编码含 webp，真实模式选 webp 会被后端按当前模式文案拒绝。【A】`src/weibo_report/core.py:86-90`；`src/weibo_report/app.py:294-300`；`src/weibo_report/static/app.js:50` 前端 accept 与真实名单不一致，未跟随 `service.image_suffixes`。
4. **「本机装没装」不能只看 where**：`where tesseract` 无只能证明二进制不在 PATH；RapidOCR/winrt 是装在 Python 3.14 全局环境、默认 `python`（3.15）里没有——票面的 `python -c import` 若用默认解释器会误判未装。【B】立项探针须先定项目解释器版本。
5. **Windows OCR 置信度**：不能假设逐词置信存在。实测 `OcrWord` 无 `confidence`，官方页亦无此成员；任何「按 WinRT 置信度分级」的设计都不成立。【B+C】
6. **体积分布与原图成功率**：票面期望「描述形态与体积/成功率估法」，本票边界禁止下载，故两项只能给估法、数值未测（见 §1.3）——实施探针须实测补齐，不要把 §1.2 的公开形态当已验证结论。

## 6. 未决与下一步（给实施票）

- 探针（立项时）：抽 `img currentSrc` 只读验证 + HEAD 分桶统计体积/成功率（§1.3）；自制聊天样张标定 RapidOCR 0.80/0.60 门槛（§4）。
- 实施最小集：collector `EXTRACT_JS` 增 `pics` + `CollectedPost.pics` 字段；下载落 `data/artifacts/evidence/`（来源前缀 + 10MB 门 + 格式门）；OCR 文本进拟定并写来源标注；五失败面落「待人工看图」并排除批量确认；顺带修前端 accept 与真实名单对齐。
- 依赖：定解释器后把 RapidOCR 依赖锁进 `requirements.lock`，并决定是否接受 opencv 体积；PaddleOCR 本体与外部视觉 API 均不默认引入。

## 附：证据索引

| 结论 | 依据 |
|---|---|
| collector 只抓 times/links/text、无图字段 | `src/weibo_report/collector.py:43-57,132` |
| 70 号未取证、可恢复 | `docs/specs/weibo-batch-report-route.md:307-313` |
| 真实只认 png/jpg/jpeg、fixture 含 webp | `src/weibo_report/core.py:86-90`；`src/weibo_report/app.py:294-300` |
| 10MB 只卡上传端点、确认门不查大小 | `src/weibo_report/app.py:38,461`；`src/weibo_report/core.py:99-110` |
| 证据落 `data/artifacts/evidence/` | `src/weibo_report/app.py:249-283,463-467` |
| dismissed 须人工理由、可恢复 | `src/weibo_report/core.py:941-964` |
| 批量确认排除 default | `src/weibo_report/static/app.js:173-175` |
| 本机 OCR 安装与合成精度 | 本报告 §2.1、§2.3（B） |
| RapidOCR/Tesseract/Microsoft 官方口径 | RapidAI RapidOCR 文档 v1.4.4 与 GitHub 仓；tesseract-ocr 官方 README/tessdoc；Microsoft Learn `Windows.Media.Ocr.OcrWord/OcrEngine`；DocsAPI 2026 基准（第三方，C） |
