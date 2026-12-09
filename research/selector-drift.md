# 选择器漂移维护与图片附件限制实测调研

票据：#35（wayfinder:research）。调研日期：2026-12-10。方法：只读源码盘选择器 + 夹具场景盘点 + 承接分支 research/platform-acceptance 的 #19 平台口径笔记。结论前置，证据带路径行号。

## 结论速览

选择器漂移已有真实战损记录（74 号表单 auto-expand、continue 按钮形态变化），但没有成文的**台账与冒烟探针**：选择器常量集中在两文件头部，却没有「哪个选择器对应哪块真实 DOM、何时漂过、漂了怎么判」的记录。下一轮建议：① 落本台账进规格文档（本报告即可作底稿）；② 加一条 fixture-only 冒烟探针脚本（跑夹具全场景断言表单可达，不碰真实站点）；③ 图片附件限制停留在「平台口径参照值」——真实表单上限未实测、**不做探测式提交**，仅把工具侧 10MB/png-jpg-jpeg 口径在文案标注为本地策略。

## 选择器台账

| 选择器 | 位置 | 用途 | 漂移史/备注 |
|---|---|---|---|
| li[node-type=classNode] | weibo_adapter.py:28 | 一级类型列表；也是「表单已渲染」判据 | 稳定；_assert_not_self_report 用其计数区分拒绝页与表单页（:448） |
| li[node-type=tagNode] | weibo_adapter.py:29 | 二级具体原因 | 稳定 |
| textarea[node-type=textEl] | weibo_adapter.py:30 | 说明输入框 | 稳定 |
| a.mod-btn[node-type=subBtn] | weibo_adapter.py:31 | 提交控件，须 action-type=submit 且可见才可点 | 见 _wait_submit_ready（:402） |
| input[node-type=userRealAuthVal] | weibo_adapter.py:32 | 实名值字段（无 id） | 稳定 |
| [node-type=continueReportBtn] button | weibo_adapter.py:33 | 第二阶段展开按钮 | **漂过**：违法信息类（class_id=15）选完自动展开、按钮不可见，误判会卡死——_expand_form 已改为先判第二阶段已呈现（TEXTAREA/SUBMIT 可见即过）再要求按钮（:304-341）；夹具 auto-expand 场景覆盖（weibo_replica.html:219） |
| CAPTCHA_SELECTORS（8 个） | weibo_adapter.py:34-43 | 验证码拦截检测 | 稳定 |
| #file / #originalUrlTextEl | weibo_adapter.py:390,397 | 证据图片上传 / 参考来源链接（二选一互斥） | 稳定 |
| #extra_data | weibo_adapter.py:480 | 隐藏状态 rid/r_uid 身份核对 | 稳定 |
| article + a[title]/a[href]/img.currentSrc | collector.py:43-50 EXTRACT_JS | 采集卡片抽取（时刻/链接/首图） | pics 只取首图去重（:189-202）；host 白名单 PROFILE/POST/LINK_HOSTS（:36-39） |
| 短块文案标记 | weibo_adapter.py:46,50 | 「无法投诉自己」→self_report、「该内容已被限制展示」→already_restricted | 短块限定 NOTICE_MAX_LENGTH=60 防正文引用误判（:53） |

## 夹具回放现状

weibo_replica.html 有 18 个 scenario（:59-253）：login-expired、captcha、selector-drift、self-report、already-restricted、quotes-refusal、restricted-long-block、slow-form、target-mismatch、no-continue、r-uid-mismatch、r-uid-blank、no-textarea、no-expand、auth-denied、auto-expand、no-receipt 等。漂移专项只有 selector-drift 一个笼统场景——下轮可把「类不存在/标签不存在/展开按钮消失」拆成独立场景，让漂移在 CI 里先红，而不是等真实提交时才发现。

## 漂移检测方案（建议）

1. **fixture 冒烟探针（下一轮做）**：一段只跑夹具的脚本，逐 scenario 断言「表单可达且关键选择器计数符合预期」，接进全量测试当普通用例即可（现有 test_weibo_adapter 已大面积覆盖，缺的是集中冒烟清单）。成本低、零真实站点风险。
2. **真实冒烟只用只读探针**：probe.py 已有（app.py:36 引用 chromium-profile 的只读检查），仅允许「打开表单看在不在、不填不点」；禁止为测漂移而真实提交探针单。
3. **台账更新纪律**：每次真实漂移修复，同步在本台账加一行（选择器/日期/新旧形态/对应提交），漂移史不靠 git log 考古。

## 图片附件限制：口径与未决缺口

承接 #19 笔记（分支 research/platform-acceptance:research/platform-acceptance.md:75-112）结论：

- 公开**发布**口径：GIF/JPG/PNG、单张 <20M，>30M 压缩（两说并存，取严 20M）；开放平台 upload 口径 <5M（另一通道，不可混用）。
- **投诉表单附件口径未公开**：格式/单图上限/张数/总大小均无官方说明，发布口径只能参照。
- 工具现口径：真实模式 png/jpg/jpeg ≤10MB（core.py:90,94；evidence_fetch.py:17、app.py:41 MAX_EVIDENCE_BYTES=10MB）；webp 仅 fixture 语境。10MB 是本地保守上限，文案须标注「本地策略，非平台阈值」。

**实测红线**：不得对真实站点做探测式附件提交（超大文件/异常格式试探）——既污染账号风控面，又无必要。要实测只能在获准登录、操作者逐条确认的正常提交中顺带记录（文件实际被接受/被拒），记入本台账；本轮不安排主动实测。

## 建议切片

下一轮最小切片：台账进规格文档 + fixture 冒烟清单用例（拆 selector-drift 为三场景）+ 10MB 口径文案标注。验收：夹具全场景绿、漂移时错误信息能区分「表单进了拒绝页」vs「选择器失效」vs「身份不一致」（现有 error_code 已基本做到）。真实附件实测明确不做，留作正常提交中的被动记录。