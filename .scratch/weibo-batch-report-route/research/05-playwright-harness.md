# Playwright 单会话自动化与本地测试替身调研

- **对应 Issue**：ACGNnsj/toolkit #5「调研 Playwright 单会话自动化与测试替身方案」
- **调研日期 / 官方文档访问日期**：2026-11-26（Asia/Shanghai）
- **文档基线**：Playwright 官方稳定文档的 Release notes 首条为 **Version 1.65**；这不是对仓库实际安装版本或具体补丁号的断言。官方 1.65 同时说明不再测试 Node.js 20，列出的版本为 Node.js 22、24、26。实施前仍须以实际 `npx playwright --version`、锁文件和浏览器二进制复核兼容性。（[Release notes](https://playwright.dev/docs/release-notes)）
- **语言范围**：下文默认采用 `/docs/` 的 **Node.js / TypeScript** API。Python 的 snake_case 参数与 pytest 超时机制不能直接套用本文的 Playwright Test CLI 配置。
- **证据边界**：本次只读官方文档并做方案调研；**未执行真实微博提交、未探测微博选择器或接口、未运行本地原型**。因此，真实站点 DOM、回执格式、验证码触发条件、服务端幂等能力均属于后续核验项，不在本文假定为事实。

## 结论先行

1. 可见单会话应以 **独立 `userDataDir` + `launchPersistentContext` + 单进程/单 worker** 为主，`storageState` 作为显式认证快照的补充；两者都不是业务进度。
2. 默认验证环境应是 **本地固定页面 + `browserContext.route()` / `route.fulfill()` + 外部请求默认 abort**，覆盖表单、回执、动态 DOM、异常和人工验证暂停；不要把真实微博作为测试服务器。
3. trace、截图、storage state、HAR、persistent profile 都按敏感产物管理。Playwright 提供记录和像素遮挡能力，但没有据此承诺自动清理 DOM、网络正文、控制台或认证材料。
4. Playwright 官方支持整项重试、`--last-failed`、认证状态复用和同进程 `page.pause()` 恢复；**未见进程退出后从任意测试步骤、DOM 和 JS 堆现场原生续跑的通用承诺**。业务恢复必须另建持久化状态机。
5. 任何在 `submitting` 状态发生的中断都应恢复为 **unknown / 待核对**，而不是自动重新提交；除非后续能证明服务端支持可靠幂等或重复检测。

---

## 1. 可见浏览器与持久单会话

### 1.1 官方事实

- 浏览器默认 headless；`headless: false` 启动有界面浏览器，`slowMo` 按操作增加指定毫秒的减慢量。（[Debugging Tests](https://playwright.dev/docs/debug)，[BrowserType](https://playwright.dev/docs/api/class-browsertype)）
- `browserType.launchPersistentContext(userDataDir)` 使用指定目录的持久存储并返回唯一 context；关闭该 context 会关闭浏览器。`userDataDir` 保存 cookies、local storage 等浏览器会话数据，空字符串则创建临时目录。（[BrowserType：launchPersistentContext](https://playwright.dev/docs/api/class-browsertype#browser-type-launch-persistent-context)）
- 浏览器不允许多个实例共用同一个 User Data Directory。当前文档还特别警告：不要指向日常 Chrome 的主用户目录，应建立独立自动化 profile，否则可能页面不加载或浏览器退出。（同上）
- 认证状态可复用，以免每个测试重新登录。官方建议把 `playwright/.auth` 加入 `.gitignore`，并明确警告：状态文件可能含可冒充用户的敏感 cookies 和 headers，不应提交到私有或公开仓库；状态过期后需重新生成。（[Authentication：Core concepts](https://playwright.dev/docs/auth#core-concepts)）
- `browserContext.storageState()` 返回 cookies、local storage 等快照；`indexedDB: true` 才包含 IndexedDB，`credentials: true` 可包含虚拟 WebAuthn 凭据，而后者包含私钥和签名计数器。（[BrowserContext：storageState](https://playwright.dev/docs/api/class-browsercontext#browser-context-storage-state)）
- Playwright 没有持久化 session storage 的直接 API；官方示例需要自行用 `page.evaluate` 导出并在新 context 用 `addInitScript` 恢复。（[Authentication：Session storage](https://playwright.dev/docs/auth#session-storage)）

### 1.2 路线建议

| 层 | 用途 | 本路线边界 |
|---|---|---|
| 独立 `userDataDir` | 可见浏览器的主登录会话、人工登录后的自然复用 | 路径放在仓库外或明确排除的本地目录；同一时刻只允许一个所有者；关闭 context 后再启动下一个 |
| `storageState` | 显式备份/迁移认证状态，必要时含 IndexedDB | 视为等价于登录凭据；不要提交、打印或附到公开 issue；sessionStorage 需另行验证和处理 |
| 业务检查点（自建） | 记录每条任务做到哪一步、回执和异常 | 与浏览器状态完全分开；不存 cookie、密码、token 或完整敏感页面正文 |

- 主流程固定一个 **SessionOwner**：负责启动、登录有效性检查、页面创建、trace 生命周期和最终 `context.close()`。本地 Playwright Test 使用 `workers: 1`；不要并行共享 profile，也不要让多个子代理同时驱动它。
- profile 路径通过本地环境配置注入，例如 `WEIBO_PROFILE_DIR`；不要把真实路径、账号名或状态 JSON 写进报告。登录由人在 headed 浏览器中完成，先用只读页面元素确认“已登录”，不要以一次真实提交来测登录。
- `slowMo` 只用于观察，不用作页面就绪条件。就绪仍由 locator、web-first assertion、response 或 URL 条件表达。
- 实施时将 npm 包与浏览器版本固定到经批准的 **1.65 系列具体补丁**并记录实际版本；若沿用旧依赖，须逐项复核本文所用选项，尤其是 IndexedDB、WebAuthn 和新 trace 选项，不能从 stable 文档倒推旧安装已支持。

示意边界（建议稿，未执行）：

```ts
const context = await chromium.launchPersistentContext(profileDir, {
  headless: false,
  slowMo: 50,
  serviceWorkers: 'block',
});
try {
  // 先恢复/验证会话，再进入 mock 或受控业务流程。
} finally {
  await context.close(); // 同时关闭浏览器，释放此 profile 的占用。
}
```

---

## 2. 凭据、trace、截图与日志边界

### 2.1 官方事实

- Playwright Test 的 trace 支持 `screenshots`、`snapshots`、`sources`、`attachments` 等记录项；`screenshots`、`snapshots`、`sources` 默认开启，`snapshots: true` 等价于 `{ dom: true }`。（[TestOptions：trace](https://playwright.dev/docs/api/class-testoptions#test-options-trace)）
- Trace Viewer 能展示动作、前后 DOM 快照、源码、控制台、网络请求及请求/响应 headers 和 bodies、metadata、attachments。启用 `screenshots` 时会形成 screencast；启用 `snapshots` 时会捕获完整 DOM 快照。（[Trace viewer](https://playwright.dev/docs/trace-viewer)）
- 对 library 用法，官方提供 `context.tracing.start({ screenshots: true, snapshots: true })` 与 `stop({ path: 'trace.zip' })`；并指出该 API 记录浏览器操作和网络活动，但不记录 test assertions，Playwright Test 配置能提供更完整测试轨迹。（[Tracing](https://playwright.dev/docs/api/class-tracing#tracing-start)）
- `trace.playwright.dev` 是静态托管查看器，本地选择的文件完全在浏览器内加载，不向外部传输；但查看远程 trace URL 时，文件必须已经位于某个可访问存储中，并可能受 CORS 限制。（[Trace viewer：Using trace.playwright.dev](https://playwright.dev/docs/trace-viewer#using-traceplaywrightdev)）
- `page.screenshot({ path })` 可保存截图，`fullPage: true` 捕获整个可滚动页面，也可只截取一个 locator。（[Screenshots](https://playwright.dev/docs/screenshots)）截图 `mask` 的官方语义是用默认粉色方块覆盖匹配元素的 bounding box。（[Page：screenshot](https://playwright.dev/docs/api/class-page#page-screenshot)）
- HAR 会记录请求/响应 headers、cookies、content、timings 等；因此 HAR 也不是普通无害日志。（[Mock APIs：Mocking with HAR files](https://playwright.dev/docs/mock#mocking-with-har-files)）

### 2.2 路线建议

- 将 **persistent profile、storage state、trace.zip、HAR、截图、视频、console/network 导出**统一归为“受限本地产物”，放在仓库外的受控目录或已验证的 ignore 区域，设置最小访问权限和短保留期；公开 issue 只放人工审核且脱敏后的片段。
- 登录和人工验证 setup 默认不录 trace。业务段确需诊断时再开启；涉及真实账号时优先考虑 `sources: false`、不附敏感附件、减少无必要的网络正文记录。Playwright Test 无重试时可用 `retain-on-failure`；有重试的 CI 采用官方推荐的 `on-first-retry`，避免 `on` 对每个用例常驻带来的性能开销。（[Trace viewer：Tracing on CI](https://playwright.dev/docs/trace-viewer#tracing-on-ci)）
- 截图优先当前 viewport 或回执 locator，谨慎使用 `fullPage`，因为它可能把屏幕外账号信息也收进去。`mask` 只作为像素层补充；**不得据此推断 DOM 快照、网络记录、storage state 或 console 已脱敏**。
- 不记录 `storageState` 返回值、Cookie/Authorization、表单密码、请求 postData 或完整 profile。业务日志只写任务 ID、阶段、时间、fake/真实环境标识、回执 ID 和受控错误码；URL query 也可能含敏感信息，需按同一边界处理。
- 本地替身一律使用 `FAKE-*` 凭据和回执。即使 `trace.playwright.dev` 本地打开不外传，也不要把含真实数据的 trace 放到公开静态存储后用远程 URL 分享。

Library trace 的建议骨架（未执行）：

```ts
await context.tracing.start({
  screenshots: true,
  snapshots: { dom: true },
  sources: false,
});
try {
  // 执行业务或本地替身步骤。
} finally {
  await context.tracing.stop({ path: privateTracePath });
}
```

---

## 3. 中断恢复：Playwright 能恢复什么，不能恢复什么

### 3.1 官方事实

- `npx playwright test --last-failed` 只重跑上一轮失败测试；失败列表保存在 `<outputDir>/.last-run.json`，可用 `--last-failed-file` 改路径。（[Running and debugging tests：Run last failed tests](https://playwright.dev/docs/running-tests#run-last-failed-tests)）
- `--retries` 是失败测试的最大重试次数，官方没有把它描述为从失败动作或浏览器现场继续。（[Command line](https://playwright.dev/docs/test-cli)）
- `page.pause()` 要求 headed 模式；暂停时用户可以检查 selector 或执行人工步骤，Resume 后在**同一次脚本运行**中从暂停位置继续。（[Page：pause](https://playwright.dev/docs/api/class-page#page-pause)）
- `storageState` 的范围是浏览器存储；`.last-run.json` 的范围是失败测试列表。二者都不包含业务任务状态，也不保存可恢复的 DOM/JS 堆现场。（[BrowserContext：storageState](https://playwright.dev/docs/api/class-browsercontext#browser-context-storage-state)，[Running and debugging tests](https://playwright.dev/docs/running-tests)）

### 3.2 路线建议：恢复属于业务状态机

本次官方文档未找到“进程退出后从任意测试步骤原生断点续跑”的通用能力承诺。恢复时应 **重新打开持久 context、回到已知入口、读取当前页面和服务端状态，再从自建的最后一个安全检查点继续**，而不是复活旧 Page 对象。

每条任务至少保存以下非敏感字段：`itemId`、`attempt`、`state`、`fixtureVersion`、`receiptId?`、`errorCode?`、时间戳，以及受控 trace/截图引用。最小状态流：

```text
pending -> ready -> submitting -> submitted
                    |  -> rejected / failed（仅在结果明确时）
                    -> unknown（中断、超时或结果不明，必须核对）
ready -> human_required -> ready
```

- 在触发副作用前原子写入 `submitting`；收到并校验业务回执后才写 `submitted`。建议用临时文件 + rename 或等效原子方式更新每条任务的 JSON，避免崩溃留下半个 JSON。
- 进程在 `submitting` 后消失、响应超时、页面崩溃或回执无法解析时，恢复结果为 `unknown`。先通过只读查询/页面核对或人工确认；**不得仅因没有收到回执就再次提交**。
- 只有后续官方/站点证据证明存在可靠幂等键或重复检测时，才可把某类 `unknown` 改成自动重试；本调研没有验证微博具备该能力。
- Playwright 的 retry 和 `--last-failed` 可用于测试代码质量门禁，不能直接当批量举报任务的恢复策略。对副作用用例，默认不自动 retry；重跑前先处理 `unknown`。

---

## 4. 本地测试替身：默认不触碰真实微博

### 4.1 官方事实

- `page.route()` / `browserContext.route()` 可跟踪、修改和 mock HTTP/HTTPS；`route.fulfill({ json })` 直接返回模拟响应时，不会向真实 API 发请求。（[Mock APIs](https://playwright.dev/docs/mock)，[Network](https://playwright.dev/docs/network)）
- `route.fulfill()` 可设置 status、contentType、headers、body、json 或本地文件 path。（[Route：fulfill](https://playwright.dev/docs/api/class-route#route-fulfill)）
- `page.route()` 不能拦截已被 Service Worker 接管的请求，官方建议拦截时设置 `serviceWorkers: 'block'`；它也不能拦截 popup 的第一个请求，这种情况应使用 `browserContext.route()`。多个 page route 匹配时，最后注册者优先；启用 routing 会禁用 HTTP cache。（[Page：route](https://playwright.dev/docs/api/class-page#page-route)）
- 等待回执时，官方示例先创建 `page.waitForResponse()` promise，再点击，再 await 该 promise，避免错过快速响应。（[Network：Wait for Responses](https://playwright.dev/docs/network#wait-for-responses)）
- locator 动作会自动等待可见、稳定、启用、可接收事件等 actionability 条件；web-first assertions 会自动重试，默认断言超时为 5 秒。（[Auto-waiting](https://playwright.dev/docs/actionability)，[Timeouts](https://playwright.dev/docs/test-timeouts)）
- 多次可能导航时建议显式 `page.waitForURL()`。对 hydration，官方指出按钮可能已可见但监听器未安装、输入可能被后续页面代码重置，正确修复是应用在 hydration 完成前禁用交互控件。（[Navigations](https://playwright.dev/docs/navigations)）
- HAR replay 可作为另一种替身；URL 和 HTTP method 严格匹配，POST 还严格匹配 payload。默认 `routeFromHAR` 找不到条目时 abort，也可配置 fallback 到网络。（[Mock APIs](https://playwright.dev/docs/mock)，[Page：routeFromHAR](https://playwright.dev/docs/api/class-page#page-route-from-har)）

### 4.2 推荐的最小替身结构

**首选：本地静态 fixture 应用 + context 级路由守护。** 固定 HTML/CSS/JS 版本，在 `127.0.0.1` 提供举报表单；仅用 `route.fulfill` 模拟 `/api/report` 等接口。context 级统一分发可同时覆盖主页、popup 和新 tab，并以 `serviceWorkers: 'block'` 消除拦截盲点。

示意（建议稿，未执行；端口仅作示例）：

```ts
await context.route('**/*', async route => {
  const request = route.request();
  const url = new URL(request.url());

  // 默认拒绝一切非 loopback，包括真实微博及其子域。
  if (!['127.0.0.1', 'localhost'].includes(url.hostname))
    return route.abort();

  if (url.pathname === '/api/report' && request.method() === 'POST') {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ receiptId: 'FAKE-001', state: 'accepted' }),
    });
  }
  return route.continue(); // 只允许上面的本地 fixture 资源。
});
```

这一层是 **deny-by-default 网络边界**，不是仅靠测试作者记得“不要点提交”。真实站点适配器与 fake 适配器应共享少量页面动作契约，但使用不同 origin、数据和回执；测试报告必须显著标注 `fixture`，不能把 fake 回执当作微博证据。

### 4.3 表单、回执和页面变化怎么模拟

| 场景 | 本地替身行为 | 必须验证的结果 |
|---|---|---|
| 字段校验 | 本地返回 400/422 与字段错误 | 显示错误；不得生成成功回执或 `submitted` 状态 |
| 成功 | 200 + `FAKE-001`，页面插入回执节点 | HTTP 回执和可见 UI 回执分别断言；journal 才进入 `submitted` |
| 重复/冲突 | 409 或明确的 duplicate 回执 | 不盲目重试；进入预定义的核对分支 |
| 服务端错误/断连 | 500、`route.abort()` 或延迟后失败 | 请求发出后的不明结果进入 `unknown`，而非自动重放 |
| 动态 DOM | fixture 延迟插入、替换或移动回执节点 | role/test id locator + 自动重试断言通过，不依赖固定 sleep |
| 导航/hydration | fixture 延迟绑定监听器、完成后启用按钮，或跳转到结果 URL | 控件 ready 前不可提交；导航用 `waitForURL` 确认 |
| 登录失效 | fake 返回 401/跳转登录页 | 阻止提交，回到人工登录 setup |
| 人工验证 | fake 返回 challenge 并显示假验证码面板 | 进入 `human_required`；人工完成并 Resume 后才继续 |
| 恢复 | 在 fake `submitting` 后终止进程 | 重启后得到 `unknown`，不会自动再次调用 fake POST |
| 网络守护 | fixture 尝试访问一个非 allowlist URL | 请求被 abort，且没有任何真实微博网络请求 |

回执要分两层验收：**传输层 response**（状态、内容类型、回执正文）和 **用户可见结果**（回执 ID、错误文本、最终 URL）。HTTP 200 不自动等于业务成功；该语义必须由 fake 合同明确，真实站点则留待后续只读/受控验证。

官方推荐的 response 等待顺序可写成：

```ts
const responsePromise = page.waitForResponse(
  r => new URL(r.url()).pathname === '/api/report'
       && r.request().method() === 'POST',
);
await page.getByRole('button', { name: '提交' }).click(); // 仅本地 fake 页面
const response = await responsePromise;
// 分别断言 response、页面回执和业务 journal。
```

暂不把 HAR 设为默认方案：先用固定 fixture + `fulfill` 就足以覆盖上述场景，且更容易移除敏感数据。只有确需重放复杂真实流量时才引入**已脱敏、限定 URL、禁止 fallback 到真实网络**的 HAR；录制 HAR 与回放 HAR 必须分成两个受控阶段。

本次未获得 Playwright 对 **HMR 专属行为**的保证。因此，确定性回执测试应固定 fixture 版本并关闭 HMR/live reload；页面热更新另做独立的健壮性场景，不把 hydration 的官方说明冒充为 HMR 保证。

---

## 5. 人工验证暂停与超时

### 5.1 官方事实

- `page.pause()` 在 headed 浏览器中暂停，人工可操作页面；Resume 后继续原脚本。（[Page：pause](https://playwright.dev/docs/api/class-page#page-pause)）
- `--debug` 会组合 `--timeout=0 --max-failures=1 --headed --workers=1` 并启用 Inspector。（[Command line](https://playwright.dev/docs/test-cli)）
- Node.js Playwright Test 默认单测试超时 30 秒，自动重试断言默认 5 秒，可用配置或 `test.setTimeout()` 调整。（[Timeouts](https://playwright.dev/docs/test-timeouts)）
- CI 默认整个 test run 没有总时间上界；官方建议设置 `globalTimeout`，让 Playwright 自己停止并仍生成报告。（[Continuous Integration：Global timeout](https://playwright.dev/docs/ci#global-timeout)）

### 5.2 路线建议

- 把人工验证做成独立的 **interactive** 场景：单 worker、headed、检测 challenge 后写 `human_required`，再 `page.pause()`。人在假验证码面板或真实浏览器中完成后点击 Resume；脚本随后重新确认登录、challenge 已消失及表单状态，才允许进入下一步。
- 不自动识别或绕过验证码，不在暂停前假定 DOM 仍保持不变。人工操作可能导航、刷新或清空输入，Resume 后必须重新定位元素和断言。
- 普通本地测试保留有限超时；只有 interactive 项目使用显式的长超时或 `timeout: 0`。CI 跳过需要人工 Resume 的项目，并设置合理 `globalTimeout`，不能靠无限等待处理验证码。
- 人工验证阶段的截图/trace 仍可能含账号和验证信息，按第 2 节处理；fake 验证面板只使用虚拟数据。

---

## 6. 推荐实施边界与验收顺序

1. **先落离线边界**：本地 fixture、context 级 allowlist/abort、固定回执合同；证明外部请求为零。
2. **再覆盖状态机**：成功、校验失败、冲突、500、断连、动态 DOM、登录失效、人工暂停、崩溃恢复；特别验证 `submitting -> unknown` 不会自动重放。
3. **接入诊断产物**：失败时保留受控 trace/截图，检查日志和附件中没有 fake 之外的凭据。
4. **最后接可见持久会话**：独立 profile、单 SessionOwner、人工登录和只读会话检查；真实站点选择器与页面变化单独核验。
5. **真实提交是独立门**：本票不实现也不验证。后续若需要，必须另行明确人工批准、提交前预览、结果核对和 `unknown` 处理，不得由本地 fake 测试直接推导真实站点已可用。

### 证据限制

- 文档 stable 首条为 1.65 只能证明访问时的官方文档状态，不能证明仓库依赖已升级或每个 API 在旧版本可用。
- 未运行原型，因此示例是设计骨架而非已验证代码；没有性能、浏览器差异或本站兼容性实测结论。
- 未获取微博真实选择器、请求合同、回执语义、验证码细节或幂等保证；真实站点接入前必须重新取证。
- HMR 没有取得官方专属保证；报告只引用一般的导航、hydration、locator、actionability 和自动重试事实。

## 路线影响与地图索引

- **架构影响**：采用“单 SessionOwner + 独立持久 profile + fake/live 适配器分离 + context 级默认断网 + 业务 journal”的最小结构。
- **测试影响**：绝大多数表单、回执、动态 DOM、异常和人工暂停均在本地完成；Playwright retry 不用于副作用自动重放。
- **安全影响**：认证状态与诊断产物全部纳入敏感边界；`submitting` 中断进入 `unknown`，先核对再决定是否继续。
- **后续依赖**：实施前确认实际 Playwright/Node 版本；真实接入前另取选择器、回执、challenge 和幂等证据。

**地图索引一行结论**：Playwright 可见单会话宜采用独立持久 profile 与单 worker，默认以 context.route/fulfill 本地替身覆盖表单、回执、动态页面和人工暂停，敏感产物本地隔离，业务 journal 负责恢复且 submitting 中断一律转 unknown 待核对。
