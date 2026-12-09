# 模型通道成本与限流排队调研

票据：#34（wayfinder:research）。调研日期：2026-12-10。方法：只读源码 + 规格 §10 系列实测记录 + data/llm.json 字段核对（未打印密钥）。结论前置，证据带路径行号。

## 结论速览

限流排队**不值得先建队列系统**：现行「单次重试 + 关键词回退 + 只补被限流回退」筛选已把 61 条全量重拟（11分21秒、10 条 429 回退、重试 26 次）跑通并可断点续补（规格 §10 系列）。真正的浪费不在限流而在**重复拟定**：collect 与 redraft 对无变化的正文会重复调模型，且当前模型无任何本地通道开关。下一轮建议顺序：① 回退标记的消费闭环（已上线，只补筛选）不动；② 加响应缓存（按正文哈希进程内缓存拟定结果）——零依赖、立竿见影；③ Ollama 本地通道仅作可选配置项评估，不内置。队列化排队（退避续跑）排最后，且只需在回退率持续偏高时才做。

## 现状表

| 面 | 现状 | 证据 |
|---|---|---|
| 传输 | urllib 直发 {base}/chat/completions，temperature=0、非流式；超时默认 30.0s（llm.json/env WEIBO_LLM_TIMEOUT，1-600s 校验）；响应上限 64KB；密钥打码、只从 llm.json 或 WEIBO_LLM_* 读 | llm.py:1-11、:17-18、:30-46、:82-95、:124-165 |
| 配置 | 当前 data/llm.json：model=minimaxai/minimax-m3.1-flash，含 api_key/base_url/model/timeout_seconds 四键 | llm.json 实测（本调研只读字段名与模型名） |
| 重试 | RETRY_STATUSES={429,500,502,503,504}、RETRY_ATTEMPTS=2（并发 1 次+重试 1 次）、间隔 RETRY_BACKOFF_SECONDS=2.0×attempt；401/不可达不重试；失败即关键词回退并记 FALLBACK_NOTE「已回退关键词规则」 | planner.py:321-324、:432-447、:493-497 |
| 校验 | 模型类型必须在规则表内、quote 必须逐字命中正文、explanation 截 140 字；不合规直接 ValueError→回退，不落「模型胡编」 | planner.py:453-492 |
| 审计 | stats{drafted,declined,fallback,retried} 随抓取/重拟结果回传 UI；proposal_notes 落库可查被回退条目 | planner.py:386,393-401；app.js:219-220 筛选 |
| 实测 | 61 条全量重拟 11分21秒：拟定 3、判无可投诉 48、429 回退关键词 10、重试 26 次；「只补被限流回退」筛选后续补跑清零回退（规格 §10 系列）；限流第 6 次即 429 | docs/specs/weibo-batch-report-route.md:311,323、artifacts/redraft-run.log |

## 成本与耗时估算方法

- 单条成本 ≈ 输入 token（正文截 1000 字 + 类型表，planner.py:404-418 prompt 构造）+ 输出 JSON（约 ≤200 token）。按现配置模型计价口径在渠道商侧，工具不做计价——建议只记用量次数（drafted/declined/fallback/retried 已有），费用估算留到出现真实账单痛点再说。
- 耗时瓶颈是串行单线程：collect_account 逐帖 await planner（core.py:1192 循环 + planner.__call__ 走 asyncio.to_thread），账号 61 帖 ≈ 11 分钟即约 11s/帖（429 退避与重试占大头）。提速杠杆按性价比：缓存 > 并发小幅提升（2-3 路）> 队列化退避续跑。

## 退避与排队取舍

- 现行退避足够：429 只重试 1 次（2s），失败立刻回退关键词且打标，操作者点「只补被限流回退」即可断点续跑——等于用人工节奏做了分批排队，零代码风险。
- 真队列化（自动退避窗口内续跑）要解决的问题是「无人值守跑整账号」——但工具安全模型是单条确认、有人值守，无人值守整批重拟的收益不明确；若做并发，须与重拟端点（app.py:510）串行语义一并改（core.py:1152 redraft 逐条 await），风险大于收益。
- 结论：排队不进下一轮前排。触发重评条件：回退率 >30% 且批量重拟成常态时，再做「退避窗口 + 自动续传」。

## 缓存与本地通道

- 响应缓存（建议下一轮做）：以 _normalize 后正文 SHA 为键、完整 Proposal 为值，进程内字典即可；collect 与 redraft 共用同一 LlmPlanner 实例时跨调用命中，重启即失效可接受。注意只缓存「成功拟定/判无投诉」结果，429 回退不进缓存（回退本身要可重跑）。
- 本地小模型（Ollama）：llm.chat 是标准 OpenAI 兼容端点（llm.py:124 endpoint 拼 /chat/completions），Ollama 的 OpenAI 兼容口可直接填 base_url，但需实测其 JSON 输出遵循度（prompt 强约束单 JSON，planner.py:339 _parse_reply 容错有限）。定位为「可选配置」：文档给填写法，不预置、不默认、不为它改校验逻辑。

## 建议切片

下一轮最小切片：LlmPlanner 进程内结果缓存（正文哈希键、回退不缓存）+ stats 增加 cache_hits 计数回传。验收：同文二次调用零网络往返（计数器断言）、429 回退条目重跑仍走模型、既有 llm 用例全绿。排队与本地通道本轮只留评估结论，不实施。