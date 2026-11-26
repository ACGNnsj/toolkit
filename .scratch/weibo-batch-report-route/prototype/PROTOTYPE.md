# PROTOTYPE：单条举报任务闭环

## 结论

**保留**此原型作为单条确认、状态持久化、恢复和回执交互的参考实现；**否决**把当前 fixture 适配器直接产品化或接入真实微博。

设计问题的答案是：在本地固定 fixture 下，“URL 导入 → 去重 → 材料检查 → 逐条确认 → 程序单条提交 → 回执记录 → 重启恢复”可以闭环。success 与 no-receipt 均走完真实浏览器 UI；未知结果不会被重放。

## 实测环境与证据

- Python：**3.12.15**（MSC v.1944 64 bit）
- FastAPI：**0.165.0**
- uvicorn：**0.54.0**
- Python Playwright：**1.65.2**，使用 snake_case API
- 浏览器：本机已有 Playwright Chromium（`chromium-1228/chrome-win64/chrome.exe`），通过 `executable_path` 复用
- 最终命令：`.venv/Scripts/python.exe -m unittest discover -s tests -v`
- 最终结果：**Ran 16 tests in 15.644s — OK**；完整未删节输出见 `test-output.log`
- TDD 红绿证据：`red-core.log`（缺少 `core`）、`green-core.log`（11 项核心测试通过）、`red-browser.log`（缺少 `app`）

### 覆盖矩阵

| 验收点 | 实测 |
|---|---|
| canonicalize / 无法识别 | 稳定键 `weibo:MID`，保留原始 URL；无法识别不能确认或提交 |
| 重复与人工解锁 | 同批和跨 URL 形式去重；终态任务须新证据、明确批准、关联旧任务并重新确认 |
| 合法 / 非法状态迁移 | SQLite 条件更新拒绝非法迁移 |
| 提交前一次重试 | 核心假适配器与真实 `pre-submit-failure` fixture 均验证；第二次失败不再重试 |
| no-receipt | 点击后转 `unknown`；浏览器再次 POST 执行返回 HTTP 409，点击计数保持 1 |
| 重启恢复 | 遗留 `submitting` 转 `unknown`，错误为 `interrupted`，队列暂停 |
| 每日上限 / 间隔 | 注入时钟与睡眠；达到 100 条暂停；间隔测试不真实等待 |
| success 浏览器闭环 | UI 导入、填材料、确认执行，得到 `FAKE-001`；SQLite 与截图存在 |
| captcha / selector-drift | 真实 fixture 下均为 `failed` 并暂停，点击计数为 0 |
| 网络守护 | UI 与驱动 context 均阻断非 loopback；驱动记录到 `example.invalid` 被阻断 |
| 持久会话 | 驱动是可见 Chromium 持久上下文，测试断言独立 profile 目录已创建 |

## 文件职责

- `core.py`：canonicalize、SQLite、状态机、去重、人工解锁、单 worker、重试、恢复、日限。
- `app.py`：仅 loopback 的 FastAPI API、本地 fixture 路由、单 `SessionOwner`、可见持久 Playwright 上下文、网络守护与截图。
- `static/`：原生 UI 和五种本地 fixture；无前端框架。
- `tests/test_core.py`：11 项确定性的核心测试。
- `tests/test_browser.py`：5 项真实 Chromium UI 闭环。
- `test-output.log`：最终完整测试输出。
- `README.md`：安装、运行、场景和单条重复测试命令。

## 未覆盖 / 不能据此推断

1. 未访问真实微博；普通表单字段、回执结构、弹层、实际频率阈值仍未核实。
2. 未实现账号池、自动采集、真实验证码处理或生产部署。
3. 登录失效和异常提示有共享检测分支，但未建立独立 fixture 验收。
4. 重启恢复由持久化 `submitting` 记录验证；未对提交中的浏览器进程做强制 kill 测试，也未做 profile 跨进程复用的浏览器验收。
5. 未做并发压力、跨平台或生产浏览器兼容性测试；日限按 UTC 日期计数。
