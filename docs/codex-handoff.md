# NovelHub 交接记录

本文件只保留“下次还会用到”的信息：环境、红线、历史根因索引、待用户处理事项、排错入口。

> **新增记录请追加到文末**，一节写清「现象 → 根因 → 改动文件 → 验证」即可。
> 不要粘贴长日志、逐条命令输出、历史测试次数或已被后续修复取代的中间状态
> （这些内容占了旧版 60KB，全是噪音）。
> **已经沉淀成结论的历史小节请继续压缩**：现象一句、根因要点、改动落点（文件/函数）、
> 一条仍然有效的提醒；细节去读代码，不要复述实测表格。

---

## 1. 环境与红线

**代码**：`D:\work\git\novelhub`（分支 `develop`）。只改本地代码；不改 `yuedu/`
（开源阅读源码，仅作规则格式参考）；不动线上容器，除非用户明确要求。

**线上**：NAS `nas.19961113.xyz:10022`（SSH config 里的 `master`，用户 `894654222`）。
密钥登录被服务器拒绝，需用密码 + paramiko。部署目录
`/volume1/docker/NovelHub/novelhub`，`docker-compose.yaml` 使用主机网络与预构建镜像
`lonezy/novelhub-{backend,crawler,scheduler,frontend}`。
**最近一次部署：2026-09-19 21:53**（四个镜像重建，代码 = `91b444f`；三个镜像自检
`grep -c task_concurrency_limit` = 3，`max_connections` = 200 已生效）。
**第 39、40 节都改了 backend 与 frontend（§40 = 正文搜索命中片段），重建这两个镜像即一并生效。**

**线上数据库**（注意不是默认端口，`psql` 要带 `-h 127.0.0.1 -p 15432`，密码见 `.env`）：

```bash
docker exec -i -e PGPASSWORD="$POSTGRES_PASSWORD" novelhub-postgres \
  psql -h 127.0.0.1 -p 15432 -U novelhub -d novelhub -P pager=off
# crawl_tasks(id, source, status, mode, error, result, progress, max_pages, ...)
```

**线上 Meilisearch**：`novelhub-search`，host 网络 `http://127.0.0.1:17700`（Key 同 `.env` 的
`MEILI_KEY`）。宿主机有 `curl`，可以直接
`curl -s -H "Authorization: Bearer $MEILI_KEY" http://127.0.0.1:17700/indexes`；
索引只有 `books`/`chapters`，`pagination.maxTotalHits` 是搜索页数上限：第 28/51 节时代是
10000（= 元数据能看到的条数上限），第 53 节起代码把它提到 200000 并改用索引期 gram + filter，
但**部署后要用 `curl .../indexes/books/settings/pagination` 确认它真的生效**（写入积压时
设置任务会排队，第 51 节）。

**日志**：`docker logs novelhub-crawler`（同步任务、Celery、章节/书籍错误都在这里）。
loguru 时间戳是容器本地时间（CST）；`docker logs --since` 用同一个时钟。

**代理**：`/app/storage/proxy_config.json` → `http://127.0.0.1:27890`
（NAS 上的 metacubexd / mihomo 混合端口）。crawler 是 host 网络，容器内 `127.0.0.1`
就是 NAS 本机，所以这个地址是对的；但 mihomo 会周期性重启，重启后连接池里的
keep-alive 连接会变成半开状态（已在 2026-09-10 修，见第 3 节）。

**前端镜像**：线上 `frontend` 容器跑的是 `npm run dev`，构建时把源码 COPY 进镜像，
所以改了前端必须 `docker compose build frontend` 再启动，只重启容器不会生效。

**红线**：不改 `yuedu/`；不把正文写进数据库（走 Storage 抽象）；不绕过验证码 /
WAF / 登录限制；不为单个站点写死逻辑；不在仓库和文档里留任何凭据。

**仓库卫生（2026-09-19 清理后）**：`*.pyc` / `__pycache__/`、`.pytest_cache/`、`.env`、
`.commandcode/` 已从版本库移除并写进 `.gitignore`（文件仍留在本地，运行时照常）。
**`.env` 曾经被跟踪过**，里面的 `POSTGRES_PASSWORD`/`JWT_SECRET`/`COOKIE_SECRET`/`MEILI_KEY`
已经进了 git 历史 —— 需要当作泄露处理（换掉这些值，见第 4 节）。

---

## 2. 当前状态（2026-09-19）

- 后端全量测试 **708 passed**：`cd backend && python -m pytest -q`
- Source Engine 闭环已完成并可用：导入书源 → 搜索 → 目录 → 正文 → Storage/DB/搜索 →
  网页阅读。当前工作重心是**同步稳定性与线上排错**，不是新增架构能力。
- **AI 功能已补齐并在线可用**（第 18/19/20/27 节）：后端配置/上下文/流式/划词/RAG +
  前端 AI 设置页与阅读器 AI 面板，同步失败会自动诊断（可关）。使用说明见
  [ai-assistant.md](ai-assistant.md)。
- 并发模型：**一个书源一个 worker**（`SYNC_WORKER_CONCURRENCY=0` 默认不限），书源之间
  不再排队；同一书源同时只跑一个任务。
- **每书源可配「同步间隔」**（第 21 节）：`sources.sync_interval_seconds`，
  设置 → 书源 → 编辑里填「秒/请求」，不填沿用书源 `concurrentRate`。给搬山人这类有拉取
  间隔限制的站点用。
- **阅读路径已提速**（第 22 节）：`/books/{id}/sources` 12s → 0.12s（同名书匹配下推到 SQL，
  同步路径同一个 helper 也一起受益）；章节图片/封面补 `Cache-Control` 与 **304**；
  阅读器与书详情页的次要请求不再挡在正文前面。详见
  [reading-performance.md](reading-performance.md)。
- **搜索已修正**（第 28/29 节）：模糊=每个字都要出现、多条件不再恒空、**同一字段上的多条件 AND
  改走引擎联合查询**（两个正文条件不再恒为 0，可翻页）；线上书本 33.5k / 章节 116.7k，
  `maxTotalHits=10000` 仍是硬顶。
- 仓库已是"本地代码 = 线上代码"的状态（2026-09-19 部署）；**此后新改动仍需
  `docker compose build <服务>` + `up -d`**，线上镜像不会自动跟随本地代码。
  **第 29/30/31 节的改动（搜索联合查询 + progress 500 + 5xx 误判/目录猜测 + 搜索上一页）
  尚未部署**，生效要重建 backend/crawler（前端那处还要重建 frontend）。
- crawler 侧近 24h 无崩溃、无回归（第 30 节）：失败任务全部核到站点侧（CF 挑战/520）或
  代理侧（节点抖动），没有「同步过的书被改判失败」。
- 待用户处理（代码修不了，属站点侧防护，见第 4 节）：SiS文學網 / 御宅屋 /
  第一版主（Cloudflare 挑战）、菠萝猫（GoEdge 验证码）、搬山人（限速，可配同步间隔缓解）
  需浏览器过验证后导入 Cookie；UAA 书源依赖完整 Legado JS 运行时，建议换源。

---

## 3. 历史根因索引

同类症状先在这里找答案，再决定要不要读代码。

| 现象 | 根因 | 修复位置 |
|---|---|---|
| 书页 0 章、整本同步失败 | `_is_book_url` 用非锚定 `bookUrlPattern`，章节 URL `/book/1/2.html` 命中 `book/\d+` 前缀被判成书页 | `yuedu/__init__.py::_is_book_url`（改为路径终结校验） |
| 并发章节串页 / 空正文 | 多个章节共用同一个规则引擎实例，互相覆盖 baseUrl、bookUrl、分页状态 | `fetch_chapter_content` 每章独立引擎 |
| 目录只同步一页就“完成” | `exploreUrl` 是没有 `{{page}}` 写死分类 URL，每页请求同一地址，去重后判定到底 | 目录分页模板自动学习（`_detect_page_template` 等） |
| 目录解析 0 本 | Legado 允许 `a[href*=/post/]` 这种没引号的属性选择器，soupsieve 直接抛错被静默兜底 | `rule_engine.normalize_css_selector()` |
| 标签是整条站点导航菜单 | 通用解析器把 `nav`/`header`/`footer` 里的分类链接当标签 | `_inside_navigation` / `_clean_tags` / `_clean_listing_kind` |
| 正常页面被判“反爬/验证码” | cool18 页面 JS 里一句 `alert('举报失败，请稍后再试')` 命中强标记 | 上下文判定 `has_contextual_block_marker()` |
| 章节 `Chapter returned empty content` | 三种原因被写成一个：源站已删除该书 / Cloudflare 520 / 真空白 | `_looks_like_removed_page`、章节路径也判断 5xx；永久失败不重试 |
| 任务永远卡在 `running` + `MissingGreenlet` | 书籍失败后 `rollback()` 让所有 ORM 实例 expired，错误处理又同步读 `task_obj.progress` | `crawl_runner`：错误分支只用内存快照 + 独立 session 落终态 |
| 一批 520 被当成“连续失败中止任务” | 瞬态失败被计入反爬计数器 | 瞬态单独计数 + 任务级自动重试（60s/120s，`SYNC_TASK_MAX_AUTO_RETRIES`） |
| 2 点 cookie 健康检查跑 8 小时并持续打源站 | 逐个 cookie 抓书架页 + 坏代理超时，无单项上限 | `COOKIE_CHECK_ITEM_TIMEOUT`（默认 60s）+ `rollback` 后不再读 ORM 属性 |
| 每章固定 10 分钟必失败，错误信息为空 | mihomo 重启后半开连接被 httpx 复用，挂到 60s 读超时 ×重试 | `_reset_http_client` 丢池化连接 + 通道冷却排序 |
| 容器里 1287 个僵尸 chrome | Playwright 的 Chromium 被挂到 PID 1，没人 `waitpid` | crawler 容器 `orphan-reaper` 线程 |
| 自动同步漏跑 / 后台无限量爬 | 每天模式是“分钟精确匹配”；自动任务 `max_pages=0` | 间隔模式 + 有界 `AUTO_SYNC_MAX_PAGES`（默认 3） |
| 每次同步都重抓同一页 | 进度里的 `next_page` 存的是“本次正在处理的页” | 设计如此：重开任务会重扫该页，靠章节 URL 去重 |
| 重试后报“书源未返回可同步的书籍”，但前一次已同步 68 本 | 重试尝试的目录全部返回 200 但解析为空，被判成书源没书 | 见第 7 节 |
| 配好 Cookie 仍报“验证码/人机验证”，浏览器里页面正常 | Cloudflare 正常页面也注入 `challenge-platform/scripts/jsd/main.js`，被判成拦截 | 见第 8 节 |
| Cookie 书源同步 0 本书（绅士漫画/wn09.shop） | ①`header` 的 `@js:` 规则没执行，声明 UA 被丢→站点返回手机版页面 ②`bookList` 的 XPath 风格规则解析出 0 元素 ③`discover_books` 又用 `/novel/123` 路径启发式把规则命中的书全部过滤 | 见第 8 节 |
| 全站同步里第 4 个书源排队几小时 | 全局只有 `SYNC_WORKER_CONCURRENCY`(3) 个槽位 | 见第 8 节 |
| 目录只出 1 章、章节是 `/cdn-cgi/l/email-protection` | `chapterList` 是“元素规则 + `@js:` 脚本”，引擎只认整条 JS，回退后被通用链接扫描捡到邮箱保护链接 | 见第 8 节 |
| 同一书源大部分书正常、个别书报 `maximum recursion depth exceeded` | `ruleBookInfo.name` 是 `{{book.name}}`，无 book 上下文时模板回退成整页 HTML，被当成 CSS 规则切分；解析器遇到不闭合括号时原地递归 | 见第 9 节 |
| 日志一直刷 `JsRuntime JS error: Cannot read properties of null (reading '0')` | jsoup shim 的 `java.getString` 只认 CSS，书源的 XPath 规则返回空串；且 shim 把“上一步结果”当成 `java.getString` 的求值内容（Legado 用的是当前列表项/页面） | 见第 10 节 |
| 日志出现 `java.getWebViewUA is not a function` / `Unexpected end of JSON input` | shim 缺 `getWebViewUA()`；`java.get(key)` 被当成 HTTP 请求（Legado 单参数是 `java.put` 的变量存储） | 见第 10 节 |
| 漫画书章节报 `Chapter returned empty content` | 章节规则失效后通用解析只找文字容器，图片型章节没有兜底 | 见第 10 节 |
| 正常页面被判“限流/反爬”，一本书就中止整个任务 | 弱标记（`限流` 等）在整页任意位置找确认词，书名《限流情缘一线牵》+ CF 脚本里的 `challenge` 即命中 | 见第 12 节 |
| 漫画章节图片全部打不开 / 图片请求 401 | 图片靠 `<img>` 加载、不带 Bearer；接口只认 Bearer | 见第 12 节 |
| 个别书报 `[Errno 36] File name too long` | 书名做目录名，超过文件系统 255 字节分量上限 | 见第 12 节 |
| 重同步某本书报 `reading_progress_chapter_id_fkey` 外键错误 | 删除失效章节时用户阅读进度仍指向它 | 见第 12 节 |
| 日志里 `Failed to sync book … (url): `（错误文本为空）→ 满 10 本中止整个任务 | httpx 超时异常 `str()` 是空串，旧代码只按文本判定瞬态，代理抖动被当成规则/Cookie 失败 | 见第 13 节 |
| 同一份任务日志里 `Task … got Future … attached to a different loop` | Celery 任务每次 `asyncio.get_event_loop()` 换循环，SQLAlchemy 连接池里的 asyncpg 连接绑在旧循环上 | 见第 13 节 |
| 漫画书每个章节固定只有 12 张图片 | 书源 `imgInfoList` 只含相册第 1 个索引页（12 条），旧代码拿它当页数上限 | 见第 13 节 |
| 相册第一张（封面）总是丢 | `//…/li[1]` 被当成 0-based Legado 索引（= 第二个 li）；Legado 对 `/` 开头规则走 XPath（1-based） | 见第 13 节 |
| 一批不相关的书/章节在同一瞬间失败：`ReadError` / `ClosedResourceError` / `pop from an empty deque`，最后报「同步连续失败超过 10 本…反爬」 | 重试路径 `aclose()` 了进程内共享的 httpx 客户端，正在用它的其它并发请求当场全挂 | 见第 14 节 |
| 日志刷 `Exception terminating connection <AdaptedConnection …>`（Event loop is closed）+ `got Future … attached to a different loop` + `get_plugin failed for '<source id>'` | `registry.get_plugin(<source id>)` 用**池化**引擎在一次性事件循环（helper 线程里的 `asyncio.run`）里查库，把绑在死循环上的 asyncpg 连接还进了共享连接池 | 见第 14 节 |
| 日志里 `Failed to fetch content image <url>: `（冒号后空白） | 图片下载失败时直接打印 httpx 异常，`str(exc)` 是空串 | 见第 14 节 |
| 風月文學網任务每次都报“验证码/人机验证”失败，浏览器里页面正常 | 正文里“我的手**已被限制**在厚实手套中”命中强标记 `已被限制`（整页裸子串） | 见第 15 节 |
| 禁忌书屋任务报“验证码/人机验证”，浏览器正常 | 正文“经过严格的**身份验证**”+ 同段“无**人机**”：`身份验证` 是上下文标记、`人机` 是确认词，而 `人机`⊂`无人机` | 见第 15 节 |
| 日志刷 `Failed to fetch content image …`（ClosedResourceError / ConnectError / 404） | 图片下载不重试 anyio 流错误、代理失败后只试直连、`404` 也重试 3 次 | 见第 15 节 |
| 日志刷 `Future exception was never retrieved` / `Task exception was never retrieved` | cookie 健康检查的 `asyncio.wait_for` 超时把进行中的 `page.goto` 取消掉，Playwright 自己的导航 future 没人读 | 见第 17 节 |
| 没配 Cookie 的书源被报「书源已配置 Cookie 但仍被站点拦截」 | `_captcha_hint` 读的 `_cookie` 混进了站点自己 `Set-Cookie` 的会话 cookie（御宅屋的 `fontsize`） | 见第 17 节 |
| AI 每次调用都慢 2 秒多 | `httpx.AsyncClient()` 每次重建 TLS 上下文，解析 certifi 证书包（本机 2.45s）；`LLMClient` 每次请求都新建客户端 | 见第 18 节（`ai_client.default_ssl_context()` 模块级缓存） |
| `claude` provider 永远 401/404 | 用 OpenAI 的 `/chat/completions` + `Bearer` 调 Anthropic | 见第 18 节（`/v1/messages` + `x-api-key`） |
| AI 回答总是从第 1 章说起 / 摘要只覆盖前 30 章 | 上下文固定取「书的前 N 章」，与阅读位置无关 | 见第 18 节（`AIService.build_context`） |
| 阅读器 AI 回答半天不出字 | nginx 默认 `proxy_buffering`，SSE 被整体缓冲 | 见第 18 节（响应头 + nginx `proxy_buffering off`） |
| 分类页「明明有书」却报 `returned no books`、任务以 `书源未返回可同步的书籍` 失败 | `bookList`/`chapterList` 里的 `\|\|`/`&&` 组合规则没按 Legado 切分，整条丢给 soupsieve 抛 `Invalid character '\|'` 后被吞 | 见第 26 节（`_get_elements_from_root`） |
| `exploreUrl` 是 `<js>` 但站点正常，仍报「发现规则是 Legado JS 脚本，当前环境无法执行」 | shim 缺 `java.connect`（书源 `try/catch` 把 TypeError 变成字符串，日志里看不到 JS 报错） | 见第 26 节（`java.connect`/`getBody`/`selectFirst`/`equals`） |
| 日志刷 `JsRuntime eval error: Object of type Tag is not JSON serializable` | 纯 JS 字段规则的输入是 bs4 `Tag`，`json.dumps` 在脚本运行前就抛错 | 见第 26 节（`json_safe()`） |
| 搜索结果被全部过滤、只剩首页链接；书页无 `<title>` 导致 `no usable metadata` | host-only 的 `bookUrlPattern`（只有 scheme+host）当过滤器用；`{{book.name}}` 没有 book 上下文 | 见第 26 节（`_book_url_pattern()`/`_extract_labelled_title()`） |
| AI 诊断说「书源未配置 Cookie」，但设置 → 书源明明显示「已保存 Cookie」 | 诊断证据只带任务报错 + 规则 JSON，**完全没带 cookies 表的状态**；书源 `header` 里本来就不会有 cookie 字段 | 见第 27 节（`collect_login_state()` + 提示词口径） |
| 搜索「铃铛」返回一堆只有「铃」或只有「铛」的结果 | Meilisearch 的 CJK 匹配是**逐字**的，`matchingStrategy: last` 只要求最后一个字命中；模糊模式把引擎结果原样返回 | 见第 28 节（`_condition_score` 模糊改为「每个字都要出现」） |
| 任务同步了几百本书，最后却被判 failed（详情里明明 `books_synced=244`） | 翻到下一目录页时 `discover_books` 抛错（站点转人机验证），`discover_and_sync_all` 循环没兜住 → 整个任务算失败，成果只在库里 | 见第 30 节（本 run 有成果时停止翻页并按正常结果收尾） |
| 高级搜索（多条件）怎么填都是 0 条 | 多条件路径每个条件只取 1000 条候选（`CANDIDATE_LIMIT`），`category=言情` 一类条件命中 1847 本，交集被截断后恒为空 | 见第 28 节（`_candidate_window()`：books 元数据 10000） |
| 两个**正文**条件的 AND 恒为 0、翻页也 0 | 每个正文条件各自只取前 300 名候选（按相关性），而「铃」「仙」各命中近万章，两个前 300 几乎不重叠 → 交集恒为空 | 见第 29 节（`_same_field_conjunction`：同属性 AND 改走引擎联合查询） |
| 首页每次加载报 `GET /api/progress` 500 | `ReadingProgressOut.chapter_id` 必填 `str`，而该列是 `ON DELETE SET NULL`（重同步会置空） | 见第 29 节（`schemas/progress.py` 改 `str \| None`） |
| 站点一切正常，整本书却报 `Upstream server returned a transient 5xx error page`（中文成人文学网 9/9 本全挂） | “5xx 错误页”判定用了 `cloudflare` + `error` 裸子串，而正常页面必带 `cloudflareinsights` beacon、Blogger 页面自带 `'iserror': false` | 见第 31 节（`_looks_like_upstream_error`） |
| 书页能识别、书名作者都对，目录却是 0 章 | 书源没写 `ruleBookInfo.tocUrl`，`_find_toc_url` 猜到的“目录页”其实是全站索引；书源自己的 `ruleToc` 在那页只解析出“章节=该索引页”的自引用条目 | 见第 31 节（`fetch_book` 在书页上重跑 ruleToc） |
| 高级搜索点「上一页」：页码变了，列表还是当前页 | 路由 watcher 每次都从 `ADVANCED_CACHE_KEY`（只存“最后访问的那一页”）重画，把刚切回的页覆盖掉了 | 见第 31 节（`BooksPage.vue`） |

---

## 4. 需要用户做的事（长期有效）

1. **Cookie / 验证码类站点**：SiS文學網（b.sis.la）、御宅屋（yswhub.cc）、
   第一版主（banzhu…net）是 Cloudflare 挑战页，菠萝猫（boluomao.com）是 GoEdge
   图形验证码，搬山人小说网（banshanren.com）连 Playwright 浏览器也会被挑战
   （2026-09-12 实测：alicesw / banshanren 的任务都因“连续 5 章被拦截”中止）。
   无头浏览器过不去，需在浏览器（出口 IP 与代理一致）通过验证后，
   把 Cookie 导入「设置 → 书源 → Cookie / 账号」。导入后不需要再等验证。

   （2026-09-16 补充：爱丽丝书屋 alicesw.com 有自己的 `访问验证` 页，连续同步约一天
   ——约 1300 章、已按 `CRAWL_DELAY_MS=1200` 限速——之后开始返回，属真实拦截；
   代码能正确识别为拦截页并中止任务，不会把它当正文存下来。）
2. **代理**：保持 `http://127.0.0.1:27890`；mihomo 节点本身不稳定时，同步会出现
   瞬态 520/超时，任务会自动重试 2 次，不需要手动重发。
3. **部署**：改完本地代码后重建对应服务（`docker compose build backend crawler` /
   前端再加 `frontend`）+ `up -d`。**2026-09-19 已部署到第 28 节为止的代码**，
   之后的新改动同样要重建才生效；线上镜像不会自动跟随本地代码。
4. **失效书籍**：源站已删除的书（如爱丽丝书屋 54334）重试也无法修好，只会在
   `crawl_tasks.error` 里给出明确原因；需要时在管理端删除该书。
5. **AI 配置**：已配好（线上在用 `deepseek-flash`，见第 19 节）。模型名会随厂商改版，
   报 400 时点 **设置 → AI → 拉取模型** 按服务端返回的名字选。RAG 需要单独配向量服务。
   详见 [ai-assistant.md](ai-assistant.md)。
6. **换掉 `.env` 里的密钥**：`.env` 曾被提交进 git（`POSTGRES_PASSWORD` / `JWT_SECRET` /
   `COOKIE_SECRET` / `MEILI_KEY`），现已停止跟踪并写进 `.gitignore`，但历史里还在。
   如果这个仓库推送过远端，请把这四个值都换一遍（换 `COOKIE_SECRET` 后旧 Cookie 需要
   重新导入：它也是加密 Cookie 的密钥）。

---

## 5. 线上排错速查

```bash
# 最近任务与错误
docker exec novelhub-postgres psql -h 127.0.0.1 -p 15432 -U novelhub -d novelhub -c \
  "select id, source, status, left(coalesce(error,''),120), progress from crawl_tasks order by created_at desc limit 10;"

# 只看错误行
docker logs novelhub-crawler --since 6h 2>&1 | grep -E "\| ERROR|Crawl task"
```

**影子回归**（在容器里用改动后的代码抓真实站点，不动线上代码）：把本地文件内容通过
stdin 送进 `docker exec -i novelhub-crawler python -`，脚本里 `sys.path.insert(0,"/app/backend")`
后直接调用 `get_plugin(...)` / `plugin.discover_books()` / `_get()`。注意会真实请求外网。

---

## 6. 修改与验证约定

1. 动手前先 `git status --short`，理解并保留用户已有改动。
2. 提交前运行 `cd backend && python -m pytest -q`；改前端再跑
   `cd frontend && npm run typecheck && npm run build`。
3. 修复尽量落在“为什么失败”的那一层，并补一个能复现的测试（先确认它在改动前会失败）。
4. 文档只写长期有用的结论：本文件（索引 + 追加小节）和
   [full-site-sync.md](full-site-sync.md)（用户视角的排错清单）。
5. 只改本地代码。线上要生效必须 `docker compose build <服务>` + `up -d`，
   并核对容器里的文件确实是这版（`docker exec ... grep <新函数名>`）。
6. 线上验证一律**只读**：改动文件可以放进容器 `/tmp` 用 importlib 加载跑真实数据，
   跑完删掉；`docker diff <容器>` 里不应出现任何 `app/**.py` 的修改。

---

## 7. 2026-09-12：重试后误报“书源未返回可同步的书籍”

**现象**：要撸小说的全站任务已同步 68 本、10 本因 520 失败，自动重试却以
`书源未返回可同步的书籍，请检查书源规则、Cookie 或站点验证状态。` 收尾，已同步计数被报成 0。

**根因**：① 重试时每个分类页都 HTTP 200 但解析出 0 本（代理抖动典型表现），
`discover_and_sync_all` 的空结果分支不区分「站点真没书」和「这次抓取失败」；② `progress`
计数是“本次尝试”的，重试不累计；③ `start_page > max_pages`（已跑完）也走同一分支。

**改动落点**：`services/sync.py`（超预算→`done`；库内已有书→抛“网络”瞬态错误触发重试；
全新源才保留该错误）；`services/crawl_runner.py`（`_carry_result_counters` 累计计数）；
`services/cookie_health.py`（`rollback()` 后不再读 ORM 属性，修 2 点任务整体的
`MissingGreenlet`）；`yuedu/__init__.py`（分类页 0 本时打带 URL 的 warning）。

## 8. 2026-09-12：Cookie 书源仍报验证码、同步 0 本；全站同步只跑 3 个书源

**现象**：御宅屋（已导入 Cookie）报 anti-bot 但浏览器里页面正常；绅士漫画全站解析出 0 本；
第 4 个书源排队约 4 小时；两本站的书都只同步出 1 章，URL 是 `/cdn-cgi/l/email-protection`。

**根因**（线上实测复现）：

1. **CF 误判**：Cloudflare 给**正常页面**也注入
   `/cdn-cgi/challenge-platform/scripts/jsd/main.js`，而 `challenge-platform` 是裸子串标记 →
   每个 CF 站点的每个页面都被判验证码页（实测浏览器拿到的是 140KB 正常页面）。
2. **`@js:` 的 `header` 被丢弃**：绅士漫画的 header 是
   `@js:JSON.stringify({"User-Agent":…Chrome/142…,"Referer":baseUrl,…})`，旧代码 `json.loads`
   必失败 → 用默认 Android UA 请求 → 站点返回**手机版文档**（无 `gallary_wrap`）→ 规则解析不到书。
3. **XPath 风格列表规则解析成 0 元素**：`bookList=//div[@class='gallary_wrap']/ul/li` 被
   `split("@")` 撕碎（属性里的 `@`）+ 交给 CSS 解析抛 `Invalid character '/'` 被吞；
   `discover_books` 又用 `/novel/123` 路径启发式把规则已命中的书全过滤掉。
4. **全局只有 3 个 worker 槽**（`SYNC_WORKER_CONCURRENCY=3`），长任务占满后第 4 个源一直 pending。
5. **`chapterList` 是「元素规则 + `@js:` 脚本」**，旧代码只认整条 JS → 回退链接扫描，
   把页脚邮箱保护链接当成章节。

**改动落点**：`yuedu/__init__.py`（`CF_CHALLENGE_MARKERS` 换成真实拦截页标记并共用同一份列表、
`@js:` header 用 `JsRuntime` 求值 + 无 Node 兜底 + 缓存、拦截文案区分「没配 Cookie / 配了仍被拦」、
只有书源声明了 `bookUrlPattern` 才做路径过滤、目录规则命中即权威、目录分类 4 路并发
`YUEDU_EXPLORE_CONCURRENCY`）；`rule_engine.py`（`_split_element_steps` 按 Legado 括号配对切 `@`、
`//div[@class='x']/ul/li`/`//li[1]` 等翻译成 CSS、支持「元素规则 + `@js:` 步骤」、
`_eval_xpath` 兜底不再抛异常）；`crawl_runner.py` + `core/config.py` + `scheduler/app/tasks.py`
（**一个书源一个 worker**：`SYNC_WORKER_CONCURRENCY=0` 不限、同源不并发）；`core/logging.py`
（stdlib 日志桥接进 loguru）。

**未做/已知**：依赖完整 Legado 运行时（`Reload(...)`/`java.importScript`）的源仍建议换源（UAA）。
一源一 worker 后可以一口气跑满所有源：每源约占 1 个任务连接 + `SYNC_BOOK_CONCURRENCY` 个书连接
（池是 10+20），源特别多时用 `SYNC_WORKER_CONCURRENCY=8` 之类的上限，或放宽线上 crawler 的
0.5 CPU / 1G 内存限制。

## 9. 2026-09-12：Cookie 书源里个别书报 maximum recursion depth exceeded

**现象**：绅士漫画全站能发现并入库书籍，但少数书（`photos-index-aid-342704`、`-337834`、
`-359759`）报 `Failed to sync book …: maximum recursion depth exceeded`，其余书正常。

**根因**（线上影子回归复现）：这些书的 `ruleBookInfo.name` 是 `{{book.name}}`，而按 URL 打开
书页时 `book` 上下文为空，`_try_eval_js` 的兜底「JS 求不出值就把输入原样返回」把**整页 HTML**
当成了模板值 → 这段 HTML 又被当规则交给 `_eval_css`：页面里 `|` 前存在未闭合 `[`/`(` 时
`_chomp_balanced` 返回 False 却位置不前进（Legado 此处直接 `throw`）→ 原地递归 / 死循环。
只有「`|` 前有不闭合括号」的页面会触发，所以同源只有个别书失败。

**改动落点**：`rule_engine.py`（`RuleUnbalancedError`：括号不平衡时抛错、不再递归；
`_eval_css`/`_eval_json` 捕获后按单片段求值——字段为空而不是整本书失败；`_lookup_variable`
解析 `{{book.name}}`/`{{chapter.title}}`，未知上下文返回空串；`_try_eval_js_value` 不再
“原样返回输入”）；`yuedu/__init__.py`（解析 `ruleBookInfo` 前 `engine.set_book({})`，
避免上一本书的上下文串味）。

## 10. 2026-09-12：部署后日志仍刷 JsRuntime JS error（jsoup shim 能力缺口）

**现象**：任务成功（`books_failed: 0`）但 20 分钟内刷 399 条
`JsRuntime JS error: Cannot read properties of null (reading '0')`，另有零星
`java.getWebViewUA is not a function`、`Unexpected end of JSON input`；绅士漫画正文只有
107 字符（其实是一条图片 URL）——字段被静默丢掉。

**根因**（都是 `jsoup_shim.js` 与 Legado 的语义缺口，线上逐条复现）：

1. `java.getString` 只认 CSS，而书源写 XPath（`//li/div[@class='info']/…/text()`）→ 空串 →
   后续 `.match(...)[0]` 抛 null 错（顺带丢掉 `49P/137P` 页数标签）。
2. 求值内容不对：Legado 是对**当前解析内容**（列表项元素 / 页面）求值，旧实现给的是上一步结果。
3. 属性选择器漏了 `=`：`[class='info']` 退化成“有 class 就算命中”，翻译后选错节点。
4. `java.get(key)` 被实现成 HTTP（Legado 单参数是 `java.put` 的变量存取，双参数才是 HTTP）→
   `JSON.parse('')` → `Unexpected end of JSON input`，图片列表永远为空。
5. 缺 `java.getWebViewUA()`（要撸小说的 `header` 会调它）。
6. 图片型章节没有兜底出口（找不到文字容器就直接报空正文）。

**改动落点**：`jsoup_shim.js`（`java.getString` 支持 XPath 子集与 `##regex##replacement`、
补 `nth-of-type`/`getWebViewUA()`、修属性选择器 `=` 全系列、`java.get(key)` 读变量存储）；
`js_runtime.py` + `rule_engine.py`（新增 `content`/`_js_content`：JS 里的 `src`/`__nhSetContent`
指向当前解析内容而不是上一步结果）；`yuedu/__init__.py`（`_parse_chapter_content_generic`
增加图片兜底，没有文字容器时把内容图输出成 markdown 图片）。

**顺带的需求（同步页排序）**：最近任务按「正在执行 → 失败 → 其余（时间倒序）」排，
后端 `CrawlTaskRepository.list_recent` 用 `CASE` 保证 limit 内先取到在跑/失败的任务，
前端 `SyncPage.vue` 再用同一个 rank 兜一次。

## 11. 2026-09-13：要撸小说连续 520；绅士漫画只保存一条图片 URL

**现象**：要撸小说同一本书从某一章开始连续 `Cloudflare/520`，任务仍逐章轰炸整本书；
绅士漫画部分书的正文是 `#全话阅读` + 一条裸图片 URL。

**根因**：① 源站确实返回 520（站点/代理侧，HTTP 与浏览器都是 CF 错误页），旧逻辑只把单章记 failed；
② 正文 JS 的图片域名正则写死旧域名 `wnimg1.ru`（站点已改 `wnimg2.cfd`）→ 空；CDN 的 `verify`
签名是按 URL 单独生成的，不能拿 `imgInfoList` 直接拼地址。

**改动落点**：`yuedu/__init__.py`（TOC 阶段的 `imgInfoList` 快照存实例上避免并发覆盖；
正文为空且有图片清单时沿 `a.btnnext`/`rel=next` 逐页取正文主图、每页保留自己的签名、
上限 `YUEDU_GALLERY_MAX_PAGES`；优先取正文图片容器以免把顶部广告当章节）；`services/sync.py`
（连续 5 章瞬态错误就跳过该书，`SYNC_MAX_CONSECUTIVE_CHAPTER_FAILURES`；纯 Markdown/HTML 图片
章节算有效内容，单条裸 URL 算无效并在重同步时回填）。

## 12. 2026-09-13：御宅屋被误判反爬；图片 401、长标题写不进、删章节撞外键

**现象**：御宅屋同步到 293 本后报 anti-bot 但浏览器正常；绅士漫画正文图片全 401；
个别书 `[Errno 36] File name too long`；另有 `reading_progress_chapter_id_fkey` 外键错误。

**根因**：① 弱标记（`限流` 等）在**整页**范围找确认词——侧栏书名《限流情缘一线牵》+ CF 脚本里的
`challenge`（相隔 792 字符）即命中，而 anti-bot 会直接 `raise`，一本书就能中止整个任务；
② 章节图片存的是 `/api/chapters/<id>/images/<file>`，浏览器 `<img>` 不带 Bearer，接口只认 Bearer；
③ 目录按「作者/书名」命名，单分量 255 字节上限，日中文长标题可达 345 字节；
④ 重同步删除旧章节时 `reading_progress.chapter_id` 外键仍指向它。

**改动落点**：`yuedu/__init__.py`（弱标记的确认词必须在前后 120 字符内、且标记不能自己确认
自己；分类页 0 本时把字节数/标题/正文开头写进告警）；`services/auth.py` + `routes/auth.py` +
`routes/chapters.py`（媒体 Cookie `novelhub_media`，`<img>` 也能鉴权）；`services/storage.py`
（`safe_segment` 按 UTF-8 边界截断 + `~sha1[:8]`）；`services/sync.py`（删章节前先解引用
progress/bookmarks）；迁移 `0031`（外键改 `ON DELETE SET NULL`）。

## 13. 2026-09-14：代理抖动被误判成反爬（4 个全站任务被中止）；漫画相册固定只剩 12 张

**现象**：09-13 的 4 个全站任务都以「同步连续失败超过 10 本…反爬」收尾，日志里
`Failed to sync book …: ` **冒号后什么都没有**；每个 beat 周期偶发
`got Future … attached to a different loop`；绅士漫画每章永远只有 12 张图且从第 2 张开始（缺封面）。

**根因**（线上实测复现）：

1. 容器内 httpx `ConnectTimeout` 的 `str()` 是**空串**（`ConnectError` 才有文本），而书级/章级瞬态
   判定只看错误**文本** → 代理抖动时连错 10 本就把整个任务判失败；`Request failed after retries`
   （429/5xx 重试耗尽）同样不含 5xx/timeout 字样，也被漏判。
2. Celery 6 个任务都用 `asyncio.get_event_loop().run_until_complete(...)`，每次换循环，而连接池把
   asyncpg 连接绑在旧循环上 → 第二个任务必报 “attached to a different loop”。
3. 相册模式把 `imgInfoList` 长度当页数上限（服务端只拿到第 1 个索引页的 12 条）；
   `MAX_CONTENT_IMAGES_PER_CHAPTER=50` 也会截断。
4. `//div[@class='gallary_wrap tb']/ul/li[1]` 以 `/` 开头，在 Legado 是 **1-based XPath**，
   旧代码把结尾 `[1]` 当 0-based Legado 索引 → 选到第二个 `li`，章节从 `00002` 开始。

**改动落点**：`services/sync.py`（`TRANSIENT_EXCEPTION_NAMES` 按异常 **MRO 类名**判瞬态；
`describe_error()` 空文本回退类名；`content_image_limit()` 默认 512）；
`scheduler/app/tasks.py`（`_run_async()`：每个 worker 进程复用一个事件循环）；
`yuedu/__init__.py`（相册沿「下一张」走到结束、`YUEDU_GALLERY_MAX_PAGES=512`、重试分支记录状态码）；
`rule_engine.py`（`/`、`//`、`./` 开头一律当 XPath、位置谓词 1-based）。

**仍有效**：相册正文是「一张图一次请求」，90 张 ≈ 90 次页面 + 90 次图片请求且受限速；
旧 12 张章节会在**下次同书同步**时自动重抓（`_is_truncated_gallery`）。

## 14. 2026-09-15：代理抖动一次打断所有并发同步；连接池被一次性事件循环污染

**现象**：同一瞬间多本不相关的书失败（`pop from an empty deque` 29 条 + `ClosedResourceError`/
`ReadError`），20 秒内 30 本失败、两个全站任务被判「连续失败超过 10 本…反爬」；
每天 2 点的 cookie 健康检查报 `Exception terminating connection … Event loop is closed` +
`get_plugin failed for '<source id>'`；另有 `Failed to fetch content image <url>: `（冒号后空白）。

**根因**（线上容器复现）：

1. `_get`/`_post` 的重试分支遇到传输错误就 `_reset_http_client(proxy)`，而它把**进程内共享**的
   httpx 客户端 `pop` 出来并立即 `aclose()`——一源一 worker + 书/章并发后有十几个请求共用它，
   代理一抖就把其他请求当场全挂（异常类型取决于请求处于哪一步：读 body 是 `ReadError`、
   流被关是 `ClosedResourceError`、空队列是 `IndexError: pop from an empty deque`）。
2. `registry.get_plugin(<source id>)` 没有运行中的 loop 就 `asyncio.run(...)`、有 loop 就开 helper
   线程 `asyncio.run(...)`，两者都是**一次性事件循环**却用了共享的**池化**引擎 → 连接归还后仍绑在
   已关闭的 loop 上，下个任务取到它就报不同的 loop / Event loop is closed。
3. 图片下载失败日志打印 httpx 异常，`str()` 为空。

**改动落点**：`core/database.py` + `crawler/registry.py`（`lookup_engine`/`LookupSessionLocal`：
一次性 loop 上的短查询用 `NullPool`，绝不进共享池）；`yuedu/__init__.py`（`_reset_http_client`
改为**退休**旧客户端：先摘掉、后台 `YUEDU_HTTP_RETIRE_SECONDS`(45s) 后再关，
`YUEDU_HTTP_MAX_RETIRED_CLIENTS` 限制积压）；`services/sync.py`（瞬态名单补 anyio 流错误与
`pop from an empty deque`）；图片失败日志补异常类名。

**仍有效**：本节的改动只保证「代理抖动不再误伤同进程里的其它并发同步、不再被误判成反爬」；
520/502 之类站点侧错误按设计重试。

## 15. 2026-09-16：正文里的词把正常页面判成验证码页；正文图片大面积取不到

**现象**：風月文學網每次都在同一本书上报 anti-bot（Playwright 实际渲染出 166KB 正常正文）；
禁忌书屋同样以 captcha 收尾；24h 内 2836 条 WARNING 大多是
`Failed to fetch content image <url>`（ConnectError / 404 / ClosedResourceError / ConnectTimeout）。

**根因**（用真实页面在线上容器复现）：

1. **强标记是整页裸子串**：`已被限制` 命中了《隸孃》正文「我的手**已被限制**在厚實手套中」。
2. **确认词太短**：cool18 正文「经过严格的**身份验证**和安检后」附近有「无**人机**在天空中盘旋」
   （`身份验证` 是上下文标记、`人机` 在确认词表里，而 `人机` ⊂ `无人机`）。
3. **图片下载只认 httpx 异常**：连接中途断开抛的是 anyio `ClosedResourceError` / 空 deque，
   落到 `except Exception` 直接放弃；代理失败后立刻改走直连，而这些 CDN 直连必然失败
   （实测走代理 3/5 成功、直连 0/5）；`404` 也重试 3 次退避（一张图一天被重试 478 次）。
4. 图片 CDN 失败会 `_mark_transport_failure(proxy)`，而线路健康度是按**书源域名**记的，
   于是 CDN 抖动把书源页面的线路打进 60s 冷却。

**改动落点**：`yuedu/__init__.py`（新增 `PROSE_GATE_MARKERS`：`已被限制`/`被限制访问`/
`请启用javascript` 移入「需 90 字符内有确认词」的上下文标记；`人机`→`人机验证`、去掉裸 `频繁`；
标记不能自己确认自己；`is_transient_transport_error()` 覆盖 anyio 流错误并在重试前换连接；
图片 404/410 立即放弃并缓存死链 30 分钟；CDN 失败不再污染书源线路健康度）。

## 16. 2026-09-16：小说和漫画混在一起（需求：小说一页、漫画一页）

**背景**：书库只有一个列表，23k 本书里混着 1849 本图集；数据里没有 novel/comic 字段，
只能从书源类型、标签/分类、正文形态间接判断。

**判定规则**（`services/book_kind.py`，不为单站点写死）：① 书源自报图片源
（Legado `bookSourceType == 2`）；② 标签/分类命中漫画关键词（漫画/漫畫/图集/圖集/画集/畫集/
写真/寫真/comic/manga/webtoon）；③ 章节正文只有图片标记、去掉标记几乎没有文字。
`動漫改編` 是風月文學網的**小说**标签，故意不在关键词里。自动判定只从 novel 升到 comic，
只有管理员「重新识别」勾了严格重算才会反向改写。

**改动落点**：`models/book.py`（`books.kind` + 索引）与迁移 `0032`；`services/book_kind.py`
（`classify_book`/`reclassify_books`）；`services/sync.py`（同步时定 kind，正文判定为图集则升级）；
`routes/books.py`（browse/home/favorites 支持 `kind=`、`POST /books/reclassify`）；
`routes/categories.py`（`?kind=`）；前端 `/novels`、`/comics` 路由 + 导航切换 + 管理端「重新识别」。

**仍有效**：旧书由迁移回填，判错的用「设置 → 索引 → 小说 / 漫画识别 → 重新识别」
或 `POST /api/books/reclassify?scan_content=true&source_id=<源>` 重算。

## 17. 2026-09-17：cookie 健康检查的超时掐断 Playwright 导航；御宅屋被误报「Cookie 已过期」

**现象**：24h 内 8 条 ERROR，其中 4 条是每天 2 点 cookie 健康检查（两条间隔 56s/63s ≈
`COOKIE_CHECK_ITEM_TIMEOUT` 60s）的 `Future exception was never retrieved` +
`TargetClosedError`，以及任务收尾的 `Task exception was never retrieved` +
`PipeTransport.run → InvalidStateError`；御宅屋任务报「书源已配置 Cookie 但仍被站点拦截」——
可这个源**根本没配过 Cookie**。

**根因**（线上容器复现）：① 健康检查用 `asyncio.wait_for(_check_one(...), 60)`，而浏览器路径最坏
`goto` 45s + 挑战等待 25s = 70s，超时必然落在导航中间，取消 `page.goto` 会把 Playwright 自己的
导航 future 丢下没人读 → GC 时 asyncio 打 ERROR；② `_captcha_hint` 读 `self._cookie`，
而该字段同时被 `_capture_cookie_jar`/`_capture_playwright_cookies` 写入站点自己 `Set-Cookie`
的会话 cookie（御宅屋渲染一页就下发 `fontsize=16px`）→「没配 Cookie」被说成「配了但过期」。

**改动落点**：`yuedu/__init__.py`（`_fetch_with_playwright` 拆成 `_launch_chromium` +
`_render_page`：渲染跑在 `ensure_future` 里并用 `asyncio.shield` 等待，调用方超时/取消时**不取消
导航**，改为关浏览器让它收尾再 `await` 取回异常；新增 `_configured_cookie`，`_captcha_hint`
改用它判断「有没有配 Cookie」）。

**仍有效**：御宅屋当时那 5 章被判拦截是**真实拦截**（连续同步两天的站点限速），不是误判。

## 18. 2026-09-17：AI 功能补齐（配置、上下文、流式、划词、RAG）

**背景**：项目一直「预留了 ai 接口」但从未可用：配置只有环境变量（改模型要重建容器）、
`RAGService` 硬编码 OpenAI 地址、`claude` provider 走 OpenAI 协议（永远 401/404）、
上下文永远取「书的前 N 章」、`tokens_used`/`chapters_covered` 恒为 0、
AI 请求不走项目代理、`json.loads` 遇到围栏就丢整个回答、
`httpx.AsyncClient()` 每次重建 TLS 上下文（本机 2.45s/次）、SSE 被 nginx 缓冲。

**改动落点**：新增 `services/ai_config.py`（DB 级配置 + 10 个 provider 预设，Key 用 `enc:`
AES-GCM 加密、回前端只给掩码）、`services/ai_client.py`（OpenAI 兼容 + Anthropic 两套协议、
退避重试、流式、embedding、`AIError` 把 401/404/429 翻译成可执行提示、走 `proxy_config`、
TLS 上下文模块级缓存）；重写 `services/ai.py`（按**阅读位置**取上下文、RAG 命中优先、摘要
map-reduce、人物/时间线等距抽样 + 容忍围栏）、`services/rag.py`（向量化走同一 provider/代理/
Key 体系，先查库再决定是否向量化）；`routes/ai.py`/`routes/rag.py`/`routes/admin.py`
（chat 带 `chapter_number`/`mode`/`history`、`X-Accel-Buffering: no`、`GET/PUT /admin/ai`、
`POST /admin/ai/test`）；前端 `AIChat.vue` 重写、新增 `AISelectionToolbar.vue`（划词 5 种操作）、
`AdminPage.vue` 的 AI 标签页、`api/stream.ts` 手写 SSE 帧解析；`nginx/*.conf` 加
`proxy_buffering off` + 3600s 超时。

**仍有效**：RAG 建索引是**同步请求**（大书一两分钟，没做后台任务化）；对话历史不落库；
RAG 没按正文 hash 做增量失效（内容变了要 `force=true` 重建）；向量检索是进程内 numpy 余弦，
单本上限 2000 片段。

## 19. 2026-09-17：AI 测试连接报 400「模型名不被支持」（DeepSeek 模型名已变）

**现象**：填好 DeepSeek Key 后点「测试连接」报
`HTTP 400 … The supported API model names are deepseek-flash, deepseek-v4-pro,
but you passed DeepSeek-V4.1-Flash.`

**根因**：不是 Key/代理/网络，是**模型名写错**：第 18 节的预设默认 `deepseek-chat`，
而该端点只接受 `deepseek-flash`/`deepseek-v4-pro`。代码侧两个问题：预设的默认模型名会随厂商
改版过期；报错虽然带出服务端原文，但要用户自己从 JSON 里挑名字，也没有「你到底提供哪些模型」的入口。

**改动落点**：`ai_client.py`（`extract_supported_models()`、`models_endpoint()` +
`list_models()` → `GET {base}/models`、`_error_hint` 在 400 时直接给结论、`diagnose()` 收敛
「测对话 + 找可用模型名 + 测向量」）；`routes/admin.py` + `routes/ai.py`（`POST /admin/ai/models`；
`test` 失败时返回 `available_models`/`current_model`）；`ai_config.py`（DeepSeek 默认改
`deepseek-flash`）；前端「拉取模型」按钮 + 可用模型一键填入。

**处置**：模型名变了就点 **设置 → AI → 拉取模型**，按服务端返回的列表选，别手填。

## 20. 2026-09-17：同步报错时让 AI 分析（诊断 + 补丁提案走审批，AI 绝不直接改配置）

**需求**：同步报错时让 AI 帮忙 —— 确认的范围是**只诊断 + 生成补丁提案走人工审批**，
触发方式是手动按钮 + 任务失败自动跑一次（可关）。

**设计约束（改这块前先读）**：

1. 红线「AI/RAG 只做消费端，不参与爬取/解析/下载」「不为单站点写死逻辑」「不绕过验证码/WAF/
   登录限制」⇒ **任何 AI 产出的配置改动都必须经管理员批准**，且不允许出现绕过验证码/伪造身份的建议。
2. 线上失败绝大多数是**站点侧**（CF 挑战、520/502、代理抖动、限速、源站删书，见第 11/13/14/15/17 节），
   对它「改配置」不但没用还会**静默把好源改坏** ⇒ 服务端硬校验：分类不是配置类问题时
   **强制丢弃**模型给的规则修改建议。

**改动落点**：新增 `models/sync_diagnosis.py` + 迁移 `0033`、`services/ai_diagnosis.py`
（采集证据 + `sanitize_diagnosis()` 校验并丢弃非配置类建议 + `describe_changes()` 附真实当前值、
`build_patch()`）、`services/source_patch.py`（`config` 深度合并 + 只允许白名单列 + 非法补丁直接拒）；
`routes/ai.py`（`GET/POST /ai/diagnose/{task_id}`、`.../propose`，均管理员）；
`services/crawl_runner.py`（`_spawn_auto_diagnosis` 后台跑，绝不阻塞队列、永不抛异常）；
前端 `SyncPage.vue` 诊断面板 + `AdminPage.vue` 审批 diff。

**仍有效**：自动诊断每次失败任务调用一次模型（默认开，吵或费 token 就在设置里关）；
AI **不会**自动改书源、不自动导 Cookie、不处理验证码；「自动执行白名单（重试/降速/临时禁源）」
没做。证据里**不带 Cookie 的值**（第 27 节只给名字）。

## 21. 2026-09-18：线上同步报错排查 + 每书源「同步间隔」（拉取间隔）

**需求**：① 排查线上同步报错；② 搬山人这类站点有拉取间隔限制，要求**每个书源可配一个同步间隔**
并在启动任务时读取。确认语义：间隔 = **每次上游请求之间**；不配 = 沿用现状（书源 `concurrentRate`
优先，否则 `CRAWL_DELAY_MS=1.2s/请求`）。

**排查结论**（只读线上）：166 个任务的失败全是**站点侧** —— 要撸小说连续 520（CF 回源错误）、
搬山人「连续 5 章被反爬」（书源自带 `concurrentRate=1000` 远快于站点真实限制）、御宅屋 403、
禁忌书屋/風月 Cookie 或人机验证。顺带发现一个真 bug：`crawl_tasks.created_at` 是 DB 本地时间
`now()`，而 `started_at/finished_at` 写的是 UTC → 同步页显示「结束早于开始」，时长全是负的。

**改动落点**：新增 `core/clock.py`（`naive_now()` = 本地时间；`crawl_runner`/`routes/crawl.py`/
`routes/invites.py`/`routes/auth.py` 共 14 处改用它）；`sources.sync_interval_seconds`
（`NULL`=未配置、`0`=不限速、`N>0`=每 N 秒 1 次）+ 迁移 `0034`；新增
`services/source_interval.py`（`clamp_sync_interval()`/`apply_source_interval()`，
**只对实现了 `set_request_interval_seconds` 的插件生效**，避免进程级单例插件的限速漏到下一个源）；
`yuedu/__init__.py`（限速优先级 `SYNC_IGNORE_RATE_LIMIT` > 手配间隔 > `concurrentRate` >
`CRAWL_DELAY_MS`；请求槽仍是类级、按 base_url 共享）；`services/sync.py`
（`_source_plugin()` 统一 5 处建插件 → **任务启动时读源表**；手配间隔时章节并发降为 1）；
`source_patch.py` + `schemas/source.py` + 前端书源表单/列表徽章。

**仍有效**：
- 线上真要解决搬山人，得在 **设置 → 书源 → 编辑 → 同步间隔** 填 `60`（或按实测调整）。
  代价很直接：1 本书 50 章 ≈ 50 分钟，27 本全站 ≈ 20 小时以上，只配真正需要的源。
- **时区已统一（第 32 节已修完，本行原先写着"还有残留"）**：约定是
  `core/clock.py::naive_now()` = naive 本地墙钟。`deleted_accounts.deleted_at` 是 schema 里
  **唯一** `DateTime(timezone=True)` 列，`account.py` 必须继续用 aware UTC；JWT `exp`、
  备份文件名与 manifest 时间戳也按各自规范保留 UTC。

## 22. 2026-09-18：点开书籍/章节要等很久（`/books/{id}/sources` 12 秒 + 图片零缓存）

**现象**：点开书籍/漫画、点进章节都要等很久。

**实测**（NAS 上对着 nginx 计时）：`GET /books/{id}` 0.028s、`/chapters` 0.13s、
`/chapters/{id}` 0.026s、图片 0.037s，而 **`GET /books/{id}/sources` 10-11s**；
前端两处串行 `await` 正好把它放在正文前面（`ReaderPage.onMounted` 与
`BookDetailPage.onMounted` 的 `loading=false` 在最后）。

**根因**：① `list_book_sources` 与 `SyncService._find_same_title_books` 都是**把整库查出来再在
Python 里比标题**（`select(Book)` + tags `lazy="joined"` + categories/custom_tags selectin），
等于对 24k 本书全量 eager load；后者还在**每本全站书同步结束时**被调用，同步也被它拖慢。
② `FileResponse` 只处理 `Range`、**不处理 `If-None-Match`**，也没有 `Cache-Control` →
每次重看一页都重下整张图（线上图片 47,300 张 / 31.5 GB）。③ 正确性陷阱：Python 的 `\s` 匹配
`\xa0`，Postgres 的 `[[:space:]]` 不匹配，全库正好 4 条书名含 NBSP，直接下推 SQL 会让它们静默消失。

**改动落点**：新增 `services/book_title.py`（归一化模式的唯一定义：`normalize_title()` Python 版 +
`normalized_title_sql()` 走**绑定参数**的 `regexp_replace`）；`routes/books.py` +
`services/sync.py`（标题匹配推进 SQL，Python 比较保留为最终确认）；新增
`api/file_response.py`（`cached_file_response()`：补 `Cache-Control` + 实现 `If-None-Match`/
`If-Modified-Since` → 304，含 `W/`、逗号列表、`*`）；`routes/chapters.py`（图片
`private, max-age=604800, immutable`、封面 `max-age=300`）；前端把 `loadAlternates`/书签/进度等
次要请求挪到后台跑。详见 [reading-performance.md](reading-performance.md)。

**仍有效**：>5MB 的大图（571 张）没解决，一章 20 张图在中等带宽下就是几十秒（上传带宽限制），
要做「按需缩放 + 缓存」需要 Pillow 和清晰度取舍；`/books/home` 0.86s 与目录一次返回 2484 章
（675 KB）本次未动。

## 23. 2026-09-18：crawler 刷 601 条空章节报错；小说/漫画搜索混出；搜索翻页要等几十秒

**现象**：① crawler 日志 72h 内 `Failed to sync chapter … Chapter returned empty content` **601 条**，
全部来自御宅屋；② 小说页/漫画页搜索两类结果混出；③ 搜索翻页要几十秒。

**根因**：

1. **假章节**：御宅屋的 `ruleBookInfo.tocUrl`（`/indexlist/<id>/`）的 `<ul id="jsList1">` 由 JS 填充
   （真实浏览器渲染后**也是空的**，说明这些书源站本来就没章节）。`ruleToc` 解析出 0 条后代码
   **退回扫描书籍详情页**，而详情页上唯一的 `/read/*.html` 是「相关推荐」，于是一本书被造出 8 个
   假章节（每章都是一本书的详情页），正文必然为空：约 75 本 × 8 ≈ 601 条，还会累积到
   `SYNC_MAX_CONSECUTIVE_FAILURES` 而中止整个全站任务。
2. **搜索混出**：`books.kind`（第 16 节）只落在 Postgres，Meilisearch 文档没有 `kind` 字段、
   也不在 `FILTERABLE_ATTRIBUTES` 里，`/search/advanced` 也没有 kind 参数 → `/novels`、`/comics`
   共用同一次全库查询。
3. **翻页慢**：`_search_field` 没设 `attributesToRetrieve`，一次候选抓取把**每个候选章节的完整正文**
   （单章上限 10 万字）一起拉回来（旧 `CANDIDATE_LIMIT=5000`；实测 5000 条取 content = 37.8s / 313MB），
   而每点一次下一页都重跑这个查询再在 Python 里排序。

**改动落点**：`crawler/base.py` + `yuedu/__init__.py`（新增 `EmptyTocError`：`ruleBookInfo.tocUrl`
指向的独立目录页没解析出章节时抛它，不再退回扫书页；`_find_toc_url` 猜出来的 URL 仍保留旧回退）；
`services/sync.py`（`EmptyTocError` 记为**跳过**，既不中止任务也不刷章节错误）；
`services/search.py`（`BOOK_RETRIEVE_ATTRS`/`CHAPTER_RETRIEVE_ATTRS` **不含 `content`**、
`CONTENT_CANDIDATE_LIMIT=300`、`kind` 进过滤属性与 `_kind_filter()`、`index_book()` 保证带 `kind`、
`sync_book_kinds()` 回填）；`routes/search.py`（`kind` 参数 + `POST /search/index/kinds`）、
6 处 `index_book`/`index_chapter` 补 `kind`、`main.py` 启动后台回填；
前端 `BooksPage.vue`（搜索带 kind、缓存键含 kind、已取回的页存 sessionStorage）。

**仍有效**：御宅屋那批「源站无章节」的书会出现在任务明细里标为「已过滤 / 目录」，
不要期望它们同步成功；`SearchPage.vue`（独立 `/search` 页）没有 kind 上下文，仍是全库搜索。
候选窗口/页数上限的现状见第 28 节。

## 24. 2026-09-18：为什么别人几百页还快 —— 单条件搜索的深分页

> **本节的结论已被第 28 节取代**：当时把「模糊模式交给引擎」，但引擎的中文匹配是**逐字**的，
> `铃铛` 会把 `铃木`/`铃雨` 一起返回。第 28 节改成「引擎只提供候选，打分与门槛留在 Python」，
> 精确/模糊都走「扫一次 + 缓存 + 深分页」。下面只留仍然成立的部分。

**仍然成立的实测结论**（决定了为什么打分必须在 Python 里做）：这个索引上的中文，
Meilisearch 给不出可用的「整串/短语」语义 ——

| 查询 | 引擎结果 |
|---|---|
| `白骨精` + 默认 `matchingStrategy: "last"` | 404 条，`穿成白骨肿么破` 的命中位置是第 7 个字「破」（charabia 切成 白/骨/精，last 只要求最后一个片段） |
| `白骨精` + `matchingStrategy: "all"` / 短语 | 时好时坏（`"剑来"` 0 条，而真含「剑来」的有 100+ 条） |
| `id` 作为 filterable 属性 + `filter: id IN [...]` | 可用（本页补水靠它） |
| 扫描窗口 `id` + 被搜字段（books/chapters 各 10000） | 0.02s / 0.69s |

**结果**：单条件搜索 = 扫一次候选 → Python 打分 → 缓存排名 → 只按 id 补水当前页；
`page`/`hitsPerPage` 那套「引擎原生深分页」在第 28 节被删掉了，因为引擎的 `totalHits`
对中文本身就是错的（`铃铛` = 19，实测只有 1 条）。

## 25. 2026-09-18：一章几十万字只读到一部分，后面的内容取不到

**现象**：一章 30 万字，阅读器只显示一部分，后面的取不到；刷新后又回到开头。

**排查**（只读线上，用真实浏览器跑线上阅读器）：后端分块接口本身是对的（317,503 字分成
200,023 + 117,504 两块、拼接一致）；桌面滚到底部能追加第二块；**手机翻页模式**在读到末尾时确实
加载了第二块，但紧接着页面整体重载、正文退回 199,991 字且**没有任何新请求**（offset=0 来自
IndexedDB 缓存），之后 494 页要重翻。

**根因**：① 只有隐形的滚动触发点（距底部 900px 才 `loadNextContentChunk()`），一次只加载一块，
且页脚在正文只有一半时就显示「结束」；② 追加只在内存里，重载/重新挂载就丢（offset=0 命中
IndexedDB，看起来像“内容自己缩水”）；③ 分块缓存键只有 offset（`chunk:{id}:{offset}:{limit}`），
章节重同步变长后旧的 `next_offset: null` 会让阅读器**永久**认为已到底。

**改动落点**：`schemas/chapter.py` + `routes/chapters.py`（章节列表带 `hash`；新增
`GET /chapters/{id}/content/meta` 只回 `hash`+总长；分块响应也带 `hash`）；
`stores/books.ts`（缓存键改成 `chunk:{id}:{version}:{offset}:{limit}`，`version` 是内容摘要）；
`ReaderPage.vue`（先取 meta → 再取第一块 → 首屏后后台自动续传剩余块；「已加载 X / Y 字」+
「继续加载剩余 N 字」按钮；页脚在还有未加载内容时不再显示「结束」）；
`public/sw.js`（导航请求网络优先、`/assets/*` 缓存优先、**不拦截 `/api/*`**）。

**仍有效**：见 [reading-performance.md](reading-performance.md)「超长章节（一章几十万字）怎么读」。

## 26. 2026-09-18：crawler 两个任务失败的真根因（`||` 组合列表规则、shim 缺 java.connect）

**现象**：xbookcn（中文成人文学网-短篇）报 `书源未返回可同步的书籍`，21 个分类页全是
`Explore kind … returned no books`（页面有书、解析 0 本）；Icu（hq555.icu）报
「发现规则是 Legado JS 脚本，当前环境无法执行」，而该站当时 200/81KB、无验证码。

**根因**（都在线上容器里用真实页面复现）：

1. **列表规则里的 `&&`/`||`/`%%` 从未切分**：Legado 的 `AnalyzeByJSoup.getElements` 先按
   `splitRule("&&","||","%%")` 再逐段选择（`||` 取首个有结果、`&&` 拼接、`%%` 交错）。
   旧代码把整条丢给 soupsieve：`h3 a||.post-title a` → `Invalid character '|'`，异常被 `except`
   吞掉返回**空** → 组合规则一律 0 元素。
2. **shim 缺 `java.connect`**：Icu 的 `exploreUrl` 第一句就是 `java.connect(url).getBody()`，
   而 shim 只有 `org.jsoup.Jsoup.connect` → TypeError 被书源自己的 `try/catch` 接住并 `return "" + e`
   （所以日志里**没有** JS 报错）。同一脚本还用到 `Element.selectFirst` / `Element.equals`。
3. **纯 JS 字段规则的输入是 bs4 `Tag`**：`_eval_js_impl` 的 `json.dumps(input_value)` 直接抛
   `Object of type Tag is not JSON serializable`（日志刷了 24 条）→ 脚本没跑就失败（Icu 的
   `ruleSearch.kind` 就是这样丢的）。
4. **host-only 的 `bookUrlPattern` 把结果全过滤**：Icu 声明 `https://host:1678`（只有 scheme+host），
   「匹配必须走到路径结尾」永远不成立 → 24 条搜索结果全丢，只剩兜底扫到的首页链接。
5. **书页没有 `<title>`**：Icu 书页只有 `书名：风流穿越` 的正文和封面 `<img alt>`，
   而 `ruleBookInfo.name = "{{book.name}}"`（按 URL 打开时没有 book 对象）→ 书名空 →
   `sync_book` 判 `Book page returned no usable metadata`（章节其实能解析出 20 条）。

**改动落点**：`rule_engine.py`（`_get_elements_from_root`：先 `split_rule` 再逐段链式选择）；
`jsoup_shim.js`（补 `java.connect`（带源 `header`）/`__nhResponse.getBody()`/`selectFirst`/`equals`）；
`js_runtime.py`（`json_safe()`：非 JSON 可序列化的输入转字符串，元素 → 外层 HTML）；
`yuedu/__init__.py`（`_book_url_pattern()`：只有 scheme+host 的模式视为“无模式”，
`_is_book_url`/`_is_chapter_url`/`discover_books`/`_normalize_search_items` 统一改用它；
`_extract_labelled_title()` 从 og/ld+json/`书名：` 兜底取名）。

**验证**：9 项新测试在改动前全失败；线上影子回归 —— xbookcn 精选/现代情色 0 → **20/20 本**、
Icu 发现 **55 个分类 / 24 本**、书名 **风流穿越** + 20 章 + 5112 字正文，绅士漫画（399 本）与
御宅屋（50 章）无回归。

**仍有效**：依赖完整 Android 运行时的书源（UAA 的 `Reload(...)`/`java.importScript`）仍跑不了，
错误文案不变（见 [full-site-sync.md](full-site-sync.md)）；`%%` 交错语义已实现但线上暂无用例。

## 27. 2026-09-18：AI 说「书源未配置 Cookie」，可书源页明明写着「已保存 Cookie」

**现象**：用户在导入书源时**同时填了 Cookie**（设置 → 书源那条源显示「已保存 Cookie」），
但对该源失败任务点「AI 分析这次报错」，结论却是「书源未配置 Cookie，header 中只有 UA」，
`next_steps` 还让用户「去浏览器导出 Cookie 再导入」。

**排查（只读线上数据库）**：`cookies` 表里那条源**有一条**记录（`created_at 21:39:29`），
任务 `started_at 21:39:41`、诊断存于 `21:40:20` —— 任务跑的时候 Cookie 就在库里。
`sync_diagnoses` 里那条诊断的 `reasoning` 原文是模型**猜的**。导入流程本身没问题
（`import_yuedu_sources` 会把 `payload.cookie` 加密写进 `cookies` 表），问题在
`ai_diagnosis.collect_evidence()` 交给模型的证据里**只有任务报错 + 逐书明细 + 书源规则 JSON**，
完全没有 cookies 表状态；而 Legado 书源 JSON 的 `header` 里本来就不会出现 cookie 字段。
**是系统性问题**：线上 16 个书源**全部**有 Cookie 记录，这段代码与书源无关，任何源都可能被误判
（9 条已存诊断里 1 条明确写了「未配置 Cookie」）。

**改动落点**：`services/ai_diagnosis.py`（新增 `collect_login_state()` 读 `cookies` +
`source_credentials` → 「有没有/几条/名字/保存时间/过期时间/有没有自动登录凭据」、
`cookie_names()` **只取名字、绝不带值**、`_cookie_plaintext()` 区分旧版明文与密文解不开、
`render_login_state()`；证据挂到 `evidence.source["cookies"]` 并给任务补时间戳；
`render_evidence()` 增加 `## 登录状态（Cookie）`；`SYSTEM_DIAGNOSE` 增加口径：
「有没有 Cookie 只看这一节，`header` 里看不到不代表没配；已保存 ≠ 仍有效，被拦时说可能已过期」）。

**验证**：线上（只读、不调 AI）对真实那条任务重新收集证据 → `configured=True, count=1,
names=[_gid, cf_clearance, _gat_gtag_UA_99929_1, _ga_JKNXPWV2R8, _ga]`，渲染出「**已保存 Cookie**」，
且 `ss_userid=`/`cf_clearance=` 这些**值一个都没进证据**。

**已知缺口（未改）**：非管理员用「全局」scope 导入走审批流，而保存 Cookie 的代码在那段 `return`
之后 → **这一步填的 Cookie 会被丢掉**。Cookie 没有 owner 列，把个人会话 Cookie 写进待审批的
全局书源属权限问题，不适合顺手改：请在**审批通过之后**再导入一次 Cookie，或改用个人 scope。

**注意**：已经存在的那条错误诊断**不会自愈**（一个任务只自动分析一次），
要在同步页对该任务点「重新分析」。

## 28. 2026-09-18：搜索结果和搜索词没关系 / 多条件搜索全是 0 条

**现象**：① 搜「铃铛」会混进只带「铃」或只带「铛」的书；② 高级搜索（多条件）怎么填都是 0 条。

**排查（只读线上索引）**：

1. **引擎的中文匹配是逐字的**。把前端的查询参数原样发给 Meilisearch
   （`attributesToSearchOn: ["title"]`）：`铃铛` 返回 19 条，**只有 1 条**真含「铃铛」
   （《【小铃铛】》命中长度 2），其余只含「铃」（铃木/铃雨）或繁体「鈴」（被引擎归一成「铃」）；
   `白骨精` 返回 404 条、第一名是《穿成白骨肿么破》（命中位置是第 7 个字「破」）；
   `剑来` + `matchingStrategy: "all"` 直接 **0 条**（真含「剑来」的有 100+ 条）。
   即 charabia 把中文切成单字、默认 `matchingStrategy: "last"` 只要求最后一个片段命中，
   换 strategy 解决不了。上一版据此把「模糊」交给了引擎（第 24 节），代价就是这次的噪声。
2. **多条件 0 条是候选窗口截断**，不是 AND 逻辑错：每个条件只取 `CANDIDATE_LIMIT=1000` 条候选
   再在 Python 里打分，而 `category_names = 言情` 一个条件就命中 **1847** 本；
   《晴晴的乖巧日记》确实同时满足「书名含 晴晴的」与「分类=言情」，但排在 1000 名之外 →
   交集恒为空（`title + author` 这类命中少的组合反而正常，所以看着“时好时坏”）。

**改动落点**（`services/search.py`，其余文件不动）：

- `_condition_score(..., "fuzzy")`：**每个字都必须出现**（可乱序、可断开）才算命中，
  再按「整串命中 > 最长连续片段（`_longest_run`）> 引擎排序分」排；精确模式不变（连续子串）。
- `_single_condition_search()`：精确与模糊**都走**「扫一次候选 → Python 打分 → 缓存排名 →
  按 id 补水」，删掉 `_engine_page()`（引擎的 `totalHits` 对中文本来就是错的）。
- `_candidate_window(index_name, attr)`：多条件的候选窗口按索引区分 —— **books 元数据 10000**
  （实测 0.10-0.17s，覆盖全部命中）、chapters 仍 1000、`content` 仍 300（候选要带正文）。

**验证**（线上影子回归，只读真实索引）：

| 查询 | 改动前 | 改动后 |
|---|---|---|
| `title` 模糊 `铃铛` | 19 条（1 条真的） | **1 条**《【小铃铛】》，每条都含「铃铛」 |
| `title` 模糊 `白骨精` | 406 条（第一名《穿成白骨肿么破》） | **0 条**（实测 407 条候选里没有任何标题同时含 白/骨/精，0 是实话） |
| `title` 模糊 `剑来` | 113 条噪声（`"all"` 时 0 条） | **8 条**，全是《剑归来》系列 |
| `title=晴晴的 AND category=言情` | **0 条** | **1 条**《晴晴的乖巧日记》 |
| 其余多条件组合（title+category / author+category / category+tags / …） | 前三组 0 条 | 全部有结果 |

**「检索到底搜了多少库」的准确口径（2026-09-19 实测）**：

| 层 | 覆盖范围 |
|---|---|
| 过滤（kind / R18 / 可见性 / 标签 / 书源） | **全库**（引擎 filter 作用于全部文档） |
| 匹配（谁算命中） | **全库**（33,573 本书 / 116,678 章逐条算分） |
| 取回候选 + Python 打分 + 排序 + 翻页 | **有窗口**：books 元数据 10000、chapters 元数据 1000、`content` 300 |
| 引擎硬顶 `pagination.maxTotalHits` | **10000**（实测 `limit=30000` 仍只回 10000 条，books 窗口已顶到天花板） |

- 真实命中数（PG `LIKE` 只读）：书名含「的」= **12,466** > 窗口 → 该查询少看到约 2,466 本；
  含「白」620、含「剑」135、含「铃铛」1 → 都远小于窗口，**完整**。
  即：正常查询现在是全库的，只有「命中数 > 10000」的查询（基本只有单字/极常用字）会截断。
- 正文（`content`）是唯一明显受限的：只取 300 章候选 —— 实测提到 10000 要 **118 MB / 105 s**。

**未做/已知**：

- 「模糊」= **所有字都要出现**，所以字符写错的查询（`白骨精` vs `白骨睛`）会返回 0，
  而不是像以前那样返回一堆含单个字的噪声；想放宽就用更少的字。
- 单条件深分页仍受扫描窗口限制：元数据 10000 条（= 250 页 ×40，与 Meilisearch 的 `maxTotalHits`
  一致）、`content` 300 条（= 8 页）。chapters 索引在 10000 条宽度上要几十秒到几分钟，不能为页数
  把搜索拖死。
- `content` 搜索**本来就慢**（精确模式一直如此，线上实测一次 10-22 s），现在模糊也走同一条路；
  正文检索建议用更具体的短语。
- 想做到「书库元数据 = 全库」还要同时：把 `maxTotalHits` 提到覆盖全库（分页设置，不重建索引）、
  books 窗口同步提高、`PAGE_CACHE_MAX_ENTRIES` 调小（一组 33.6k 排名 ≈5MB，×16 ≈80MB/worker，
  现在约 24MB）。更干净的方案（第 24 节起一直记为「未做」）：**索引期**给书名/作者生成 n-gram
  字段并设成 filterable，让引擎直接用 `filter` 做子串匹配；正文不适合（每章几万个 n-gram）。

## 29. 2026-09-19：两个正文条件的 AND 恒为 0；`GET /api/progress` 500

**现象**：① 高级搜索两个正文条件（正文「铃」AND 正文「仙」）结果 0 条，翻页也是 0；
② 首页每次加载（`GET /api/progress?user_id=`）500，线上日志 3 条 `ResponseValidationError`。

**根因**：

1. **同一个字段上的多条件 AND 永远不可能有结果**。第 28 节把多条件的每个条件各自取一个候选窗口
   再在 Python 里求交集，窗口按索引区分（books 10000 / chapters 1000 / `content` 300）。
   但「正文铃」命中 **9 619** 章、「正文仙」命中 **10 000+** 章，两个条件各自的**前 300 名**
   （按相关性）几乎不重叠 → 交集恒为空。多条件搜索不是逻辑错，是**取候选的方式**错。
2. **`ReadingProgressOut.chapter_id` 声明成必填 `str`**，而 `reading_progress.chapter_id` 是
   `ON DELETE SET NULL`（迁移 0031，重同步删旧章节时置空）→ 只要该用户有一行被清空指针的进度，
   整个列表接口就 500。首页「继续阅读」因此一直拿不到数据（`catch {}` 静默）。

**改动落点**（`services/search.py`、`schemas/progress.py`）：

- `_same_field_conjunction()`：多条件 AND 且所有条件落在**同一个属性**上时，改走一条引擎联合查询。
  这是 Meilisearch 唯一能原生表达的 AND：`_conjunction_query()` 把各条件值空格连接，
  `matchingStrategy: "all"` 只返回**每个词都出现**的文档。实测「铃 仙」= **1 299 章**（0.01-0.4 s），
  而旧路径是 0。
- `_conjunction_rank()`：联合查询**只取 `id`**（取正文属性要 12 s/1000 章），结果按引擎相关性
  排名并进 `_page_cache`；`_conjunction_search()` 按 offset/limit 切片，用
  `_hydrate_around()`（把查询词带回去，`attributesToCrop` 裁出命中附近的片段）补水本页，
  再用 `_conjunction_values()` 把这一页的正文取回来做**逐条复核**（引擎的中文匹配是逐字的，
  `匹配策略 all` 仍可能把「铃」「铛」当成两个词）。复核要求**每个条件都命中**，否则丢弃。
- 命中数：`engine_total` 与排名一起缓存（`_conjunction_totals`），所以翻页时总数不会从
  1 299 跳成 1 000；窗口取 `CONJUNCTION_CANDIDATE_LIMIT = 1000`（25 页 ×40）。
- 引擎不支持 `matchingStrategy`（<1.3）时回退到不带该参数的查询，不会把搜索变成硬失败。
- `progress.py`：`chapter_id: str | None = None`。

**验证**（线上影子回归，只读）：改动后 `正文铃 AND 正文仙` → `total=1000`（窗口上限）、
每页 34-40 条、第 1/2 页**零重叠**、抽查 40 条**没有一条**是假命中、每条约 3 s
（首次冷排名 13-27 s，之后走缓存）；单条件正文搜索不变（`铃` 263 条，翻页正常）。
后端 **698 passed**（含 6 个联合查询测试 + 2 个 progress NULL 测试）。

**仍有效/未做**：

- 联合查询窗口 1 000 = 25 页；命中 1 299 时只显示到 1 000（宁可比引擎少，也不给翻不到的页）。
- `content` 检索本身慢（首次冷排名十几秒），同一组条件翻页走缓存（TTL 120 s）。
- 复核只做前 200 条（`CONJUNCTION_VERIFY_MAX_HITS`），更深的页用引擎排名。

## 30. 2026-09-19：crawler「之前能同步的书现在判失败」——一条真 bug + 站点侧故障

**现象**：用户反馈部分书以前能同步，现在任务结束时被判失败（**Icu 同步了几百本之后才出现
JS 问题**）。

**排查（只读线上）**：近 24h crawler 只有 6 条 ERROR、0 次重启（`RestartCount=0`），
其余 285 条是 WARNING。核对到具体书目后分成两类：

| 失败任务 | 报错 | 实测（2026-09-19） |
|---|---|---|
| **Icu（hq555）** | `该书源的发现规则是 Legado JS 脚本…当前环境无法执行` | **真 bug，见下**；站点现在正常（`fetch_explore` 实测 **1392 条**），书源 JS 本身没问题 |
| 中文成人文学网-短篇（27 本全失败） | `Cloudflare 520/5xx` | 走代理 **403 + `Just a moment...`**（CF 挑战页），直连不通；该源 `books` 表里 **0 条**，从没同步成功过 |
| UAA / 禁漫天堂 | 发现规则是 Legado JS | 这两个是真需要完整 Legado 运行时（第 26 节的口径） |
| 爱丽丝书屋 | 连续 5 章被拦 | 站点真实限速/验证 |
| cool18 | 反爬/captcha | 浏览器路径也要过验证 |
| 要撸 / hq555 部分书 | ConnectError / ConnectTimeout | 代理节点抖动 |

**根因（Icu，`crawl_tasks.result` 是铁证）**：任务 `6efe719b` 的结果是
`{"books_found": 258, "books_synced": 244, "books_failed": 13}` —— **9 小时里同步了 244 本、
245 本书在库里（`00:10` → `09:24` 逐个入库）**，然后跑到**下一页目录**时
`fetch_explore` 返回 0 个分类（站点开始要求人机验证），`fetch_explore` 抛 RuntimeError，
`discover_and_sync_all` 的循环**没有兜住它** → 整个任务被判 failed，9 小时的成果在任务列表里
显示成「失败」。错误文案还说是「当前环境无法执行」，而同一个 JS 刚刚成功跑了 244 次。

**改动落点**（`services/sync.py::discover_and_sync_all`）：

- 发现页调用包进 try/except：**本 run 已经同步过书（或已发现书）时，停止翻页并把累计结果作为
  正常结果返回**（`done=True`），日志记 warning；第一页就崩、但该源库里已有书时同样返回结果
  （站点抖动，不该判失败）；**全新源 + 第一页就崩**仍然照旧抛错（保留自动重试与 AI 诊断）。
  `SyncPaused` 原样上抛，暂停/取消语义不变。
- 顺带把「有一个空目录 + 有 js 书源」那句文案改准：先查库里有没有书（有 → 网络/限速/验证的
  瞬态提示），再区分「JS 规则本身跑不了」与「JS 跑了但站点没给分类（要人机验证/限流/改版）」。

**验证**：新增 4 个测试（后页崩不掉成绩、第一页崩但库里有书不判失败、全新源仍失败、
JS 空结果不再说「环境无法执行」），后端 **702 passed**；线上只读跑了一遍 Icu 的
`fetch_explore` → 1392 条正常。**未在线上重跑整任务**（会真实抓几千次，没有必要）。

**仍有效/未做**：

- 站点要人机验证这件事代码解决不了：Icu 的 JS 自己会 `cookie.removeCookie` +
  `java.startBrowserAwait(baseUrl, '人机验证')`，按第 4 节的处置在浏览器过验证后导 Cookie。
- 其余失败任务（CF 520、代理抖动、限速）仍是站点/环境侧，见第 4 节。

**顺带发现（未改）**：h528（風月文學網）17247 本书的章节正文里混进了整页导航/广告
（正文规则没命中时回退到整页文本），章节标题被写成「书名 | 分站 | 分類 | 最新文章」。
这是**内容质量**问题（不是失败），要修得看该书的 `ruleToc`/`ruleContent` 回退顺序。

## 31. 2026-09-19：搜索「上一页」不生效；中文成人文学网整本报 5xx（其实是误判）

**现象**（用户反馈）：① 搜索有多页结果时，点「下一页」正常，点「上一页」页码会变但列表
还是当前页；② 全站同步里 `中文成人文学网-短篇(简体)`（xbookcn）**全程**报 5xx/520 代理失败，
`要撸小说`（yaoluku）偶尔报；③ 代理本身可用（浏览器能上网）。

**排查（只读线上 + 容器内影子回归）**：

1. **搜索翻页**：`BooksPage.vue` 的高级搜索把「最后一页」存进 `sessionStorage` 的
   `ADVANCED_CACHE_KEY`，而 `watch(() => route.query, loadCurrentView)` 每次 offset 变化都会
   从这份快照重画。点「上一页」时 `runAdvancedSearch(0)` 走**缓存命中**分支（只写按 offset
   分页的 `novelhub:books-search-pages`，不回写快照）→ `router.replace` 触发 watcher →
   快照里仍是第 2 页 → 列表被覆盖回第 2 页。页码来自 URL，所以看起来“页码动了、内容没动”。
2. **xbookcn 的 5xx 是误判**（决定性证据）：在 crawler 容器里用真实源码请求
   `https://blog.xbookcn.net/2022/02/blog-post.html`，`_get` 返回的是 **138,425 字节的正常
   Blogger 文章**（`<title>猎美陷阱-短篇成人情色小说</title>`），但
   `_looks_like_upstream_error()` 返回 **True** —— 命中的是 `("cloudflare" in html and
   "error" in html)`：正常页面里有 `static.cloudflareinsights.com/beacon.min.js`，
   Blogger 自己的配置里又写着 `'iserror': false`。于是 9 本书全部被判“上游 5xx”，
   连着 10 本非瞬态失败，任务以「Cloudflare 520/5xx…已中止」收尾。**代理和站点都没问题。**
3. **修完误判后还有第二层**：xbookcn 的 `ruleBookInfo.tocUrl` 是空的，依 Legado 语义目录就
   在书页上；而 `_find_toc_url` 从书页链接里猜到了 `/search/label/目录索引`（链接文字含
   “目录”）。书源自己的 `ruleToc`（`@js:[{name: book.name||"正文", url: baseUrl}]`）在那页上
   只能返回“章节 = 该索引页”这一条自引用记录，随后又被 `title == book_title` 丢掉 → **0 章**。
4. **yaolu 的 520 是真的**：`curl -x http://127.0.0.1:27890` 对 `www.yaoluku.com` 现在也稳定
   返回 Cloudflare `error code: 520`（`cf-ray …-KIX`，走的是 mihomo 的 `日本JP-HY2`）；一小时后
   同一路径恢复正常。属站点/边缘侧瞬态。但旧代码把 520 交给无头浏览器渲染（每个请求多花约
   50 s，渲染出来还是同一张错误页），浏览器再失败时报的是 `anti-bot/captcha`，被 `sync.py`
   当成**非瞬态**失败计数，这正是“一批 520 把任务判成被反爬中止”的来源。

**改动落点**：

- `plugins/yuedu/__init__.py::_looks_like_upstream_error`：只认 Cloudflare 自己的措辞/标记
  （`web server is returning an unknown error`、`error code: 52x`、`cf-error-details/-overview/
  -code`），其余要求“5xx 码 + error 字样同现”且页面 < 30 KB（`UPSTREAM_ERROR_PAGE_MAX_CHARS`）。
- `_is_transient_upstream_status()`：`429` 与全部 5xx 统一按**可重试的上游故障**处理；`_get`/
  `_post` 里 `403` 才走 `_with_403_fallback` + 无头浏览器（520 不再渲染），失败后抛
  `Request failed after retries: … (HTTP 52x)` —— 命中 `TRANSIENT_BOOK_MARKERS` 的
  `request failed after retries`，于是 520-527 不再计入“连续失败中止任务”。
- `fetch_book`：猜出来的目录页（`toc_url_from_rules == False`）如果**没解析出章节**、或解析出的
  条目**全都指向它自己**，就在书页上重跑书源自己的 `ruleToc`（Legado 的默认语义）；
  书源自己声明的 `tocUrl` 不受影响，猜错时仍保留通用扫描兜底。
- `frontend/src/pages/BooksPage.vue`：新增 `advancedCacheKey()/rememberAdvancedPage()`，
  缓存命中分支也回写 `ADVANCED_CACHE_KEY`；`loadCurrentView` 恢复高级搜索时优先取
  **URL 里 offset 对应的那一页**，取不到才回退到快照。

**验证**：新增 6 个后端测试（改动前 5 个失败）；`pytest` **708 passed**；
`npm run typecheck && npm run build` 通过。线上只读影子回归（`/tmp` 加载改动文件，跑完删除，
`docker diff` 无 `app/**.py` 改动）：xbookcn `fetch_book` → 书名「猎美陷阱」/作者「坑神」/
**1 章**，`fetch_chapter_content` → **44,213 字**正常正文。

**仍有效/未做**：

- 真 520（yaolu）代码修不了：站点回源失败期间任何客户端都一样，靠 `SYNC_TASK_MAX_AUTO_RETRIES`
  的 60s/120s 自动重试，或把该源的「同步间隔」调大以减少触发概率。
- `UPSTREAM_ERROR_PAGE_MAX_CHARS = 30000` 是“正常文章不可能这么小”的工程判断：
  真被超大的自建 5xx 页面挡住时，HTTP 状态码那一层仍会重试。

## 32. 2026-09-19：拆分 `YueduPlugin` 上帝类 + 统一时区 + 收敛瞬态异常体系

**背景（不是线上故障，是维护性）**：`plugins/yuedu/__init__.py` 涨到 **5,972 行**，其中
`YueduPlugin` **一个类 142 个方法** —— HTTP 客户端池、线路健康度、Playwright、TOC 猜测、
通用解析、标记判定、图片相册、书架、登录全塞在一起。第 7～31 节每一个 bug 都藏在这一个文件里。

**改动落点（三件，互相独立）**：

1. **按职责拆成 18 个模块**，`__init__.py` 从 5,972 行降到 ~434 行，只留 7 个方法
   （`__init__`/`configure`/`_normalize_source_config`/`display_name`/`source_group`/
   `set_request_interval_seconds`/`update_book` = 插件协议面 + 共享类级缓存）。
   拆法是 **mixin**：`class YueduPlugin(UrlsMixin, ParsingMixin, ExploreMixin, BookMixin,
   ChapterMixin, ImagesMixin, BookshelfMixin, AuthMixin, RenderMixin, PageKindMixin,
   TransportMixin)`。方法体一行未改，全部按 AST 按名搬迁，因此**对外行为不变**。

   | 模块 | 行数 | 职责 |
   |---|---|---|
   | `transport.py` | 1057 | 客户端池 + 退休机制、线路健康度、限流、`header` 规则、DoH、`_get`/`_post` |
   | `parsing.py` | 862 | 通用 HTML → 书名/作者/封面/标签 + 文本清洗 |
   | `explore.py` | 807 | `exploreUrl`、分类、目录分页模板学习、关键词搜索 |
   | `book.py` | 557 | `fetch_book`、TOC 解析与猜测 |
   | `render.py` | 389 | Playwright 渲染、浏览器信号量、挑战等待 |
   | `urls.py` | 364 | 书页/章节页判定、`{{page}}` 模板、`,{...}` URL 选项 |
   | `chapter.py` | 358 | 正文与图片章节、相册翻页 |
   | `bookshelf.py` | 294 | 书架解析（Cookie 体检用） |
   | `markers.py` | 236 | 页面判定词表（验证码/5xx/已删除）+ 窗口确认 |
   | `selectors.py` | 224 | 通用选择器/导航/目录词表 |
   | `page_kind.py` | 189 | `_is_blocked_page`/`_looks_like_upstream_error` 等判定 |
   | `images.py` | 149 | 正文图片下载 + 死链缓存 |
   | `auth.py` / `errors.py` / `common.py` | 36/23/17 | Cookie 与登录；错误分类再导出；规范 logger |

   **`logger` 名字没变**（`common.py` 用字面量 `"app.crawler.plugins.yuedu"`，不是
   `__name__`），所以日志里的 grep 前缀照旧。`from app.crawler.plugins.yuedu import
   is_transient_transport_error / has_contextual_block_marker` 仍可用（`__init__` 再导出）。

2. **时区统一**（第 21 节标注的"还有残留"已清完，那行已改）。约定 = `core/clock.py` 的
   naive 本地墙钟。修了 `cookie_health.py`、`alicesw/login.py`、`ai_diagnosis.py`、
   `repositories/cookie.py`、`token_service.py`、`routes/source_changes.py`。
   **两处是隐性崩溃**：`expired_at` 是 naive 列却与 aware UTC 比较 →
   `TypeError: can't compare offset-naive and offset-aware datetimes`，只在 Cookie 填了
   过期时间时触发，会让整个 2 点体检崩掉。
   `repositories/cookie.py::list_active()` 另有真 bug：`Cookie.expired_at is None` 是 Python
   身份比较（恒 `False`），`False | BinaryExpression` 直接抛 `TypeError` —— 该方法**从未执行成功过**，
   已成 `.is_(None)`。`account.py` 是 schema 里唯一 aware 列，**保留 aware UTC**。

3. **瞬态错误只有一份清单**：原先插件一份（`plugins/yuedu/errors.py`）、`services/sync.py`
   一份，**已经漂移** —— `EndOfStream`/`WouldBlock` 在插件里可重试、在任务级却是永久失败，
   于是这种故障会计入「连续失败」并可能中止整个任务（正是第 13/14/15 节那类误判）。
   现统一到 `core/transient.py`，两侧共用同一个 `is_transient_transport_error()`。
   分类**故意仍按 MRO 类名**（不 `isinstance`）：异常来自 httpx/anyio/playwright/httpcore，
   按类名才与库无关，也才能在 `str(exc)` 为空时仍认出来。
   **`RequestError` 被显式排除**：`httpx.HTTPStatusError ⊂ httpx.RequestError`，列上它会让
   **每个** HTTP 状态错误（含 404）都变成"网络抖动"可重试；状态码该由状态码判定。

**验证**：`cd backend && python -m pytest -q` → **746 passed**（基线 708 + 时区 12 + 分类 26），
49.9s，0 failed。逐阶段验证：Stage A/B 后 720、C 后 720、D/E 后 720、WS2 后 746。
`test_source_interval.py` 的 3 个失败是**本次重构的合法副作用**（limiter 换模块后
`monkeypatch.setattr(yuedu_module, "asyncio", fake)` 打空，测试退化成真睡 60s，整轮从 50s 涨到 172s），
已改成按 `YueduPlugin._sleep_rate_limit.__module__` **动态解析拥有者模块**，以后再搬家不会再脆断。
**未部署**；线上仍是 2026-09-19 之前那版。

**仍有效/未做**：

- 拆分是**纯搬迁**：`__init__.py` 每个方法体一字未改，`git diff` 为 +102 / −5640（无行尾噪音）。
  要改行为就改对应模块，别再往 `__init__.py` 里加方法。
- `rule_engine.py`（1775 行）与 `jsoup_shim.js`（1237 行）**本次未拆**，仍是最大的两个文件；
  10 个测试里仍有以 `__init__` 模块全局为 patch 目标的写法，动 import 结构前先 grep
  `monkeypatch.setattr` / `patch(`。
- `repositories/cookie.py::list_active()` 目前在 `app/` 和 `tests/` 都**没有调用方**。
- `services/backup.py`、`services/jwt.py`、`core/events.py` 的 UTC 用法是**刻意保留**的
  （外部文件规范 / RFC 7519 / 不落库的内存排序），见第 32 节的判定口径。

## 33. 2026-09-19：按 Legado 规范查漏补缺（规则引擎 + JS 侧）

**背景**：以 `yuedu/` 里 Legado 的权威实现为规范，对规则引擎与 JS shim 做了一次系统对照，
产出 [legado-rule-spec-diff.md](legado-rule-spec-diff.md)（97 条逐条差异 + API 面覆盖表），
然后按「无争议的先修」推进。**细节都在那两份文档里，本节只留结论与索引。**

**修掉的真 bug**（都是"规则被切碎或取空"，两条直击 `bookList`/`chapterList`）：

| 编号 | 现象 | 根因 | 提交 |
|---|---|---|---|
| A-3 | `a\|\|b[x]\|\|c` 这类规则**丢掉中间片段**（`['a','','c']`） | `_split_tail` 把"片段起点"和"搜索游标"混成一个 `pos`，跳过括号组时起点也被推走；Legado 是两个变量 | `2df97cf` |
| A-5 | `chapterList=".list li##\s+\|\s+"` 返回 0 元素 | 未在切分前剥 `##` 后缀（Legado `AnalyzeRule.kt:707-709` 就是 `ruleStrS[0].trim()`），而 `SEPARATORS` 含裸 `\|` | `dac5e64` |
| A-4 | XPath 回退规则 `A\|\|B` 取不到值 | 整条含 `\|\|` 的规则被喂给 lxml → `XPathEvalError` → CSS 兜底也抛错 → None | `da0f94b` |
| M-1 | JSON 书源的 `{$.字段}` 跨字段引用解析为空 | 只实现了"当 JSONPath 直读"这一层，缺"先替换内嵌规则、失败再回退"这一层 | `7e17f78` |
| chapter 泄漏 | 无章节上下文的求值会**读到上一章的 title/url** | Node 子进程常驻 + `__nhSetVars` 是合并语义；与第 9 节「上下文串味」同类 | `a4be164` |

**补的能力**（纯新增，`java.*` 缺失的 API）：摘要/HMAC/`htmlFormat`（`8437b31`）、
byte/charset/URL 辅助（`203c98f`）、对称加密 `createSymmetricCrypto`+AES/DES/3DES 19 个（`d8ef160`）、
`toNumChapter` 及中文数字工具（`bfabd75`）、`timeFormat`/`timeFormatUTC`（`6dc568a`）、
JS 上下文 `source.*` 身份键（`13542b2`）、`java.*` 请求的 Referer 默认值（`a75158e`）。

**验证**：全量 `pytest` **802 passed**（起点 746）。每条修复/新增都有**变异验证**——
撤掉改动后判伪测试必须失败；其中 4 条还钉住了 Legado 的"怪但真实"行为
（`aesEncodeToString` 实际在解密、`toNumChapter` 丢弃匹配外文本、`span@text` 去重、
`sh` 单位是毫秒），防止被后人"顺手改好"。

**硬约束审计**（`b52e816..HEAD`）：未改 `yuedu/`；未改 `models/`、`alembic/`（数据库语义不变）；
未改 routes/schemas 的签名与响应模型（`source_changes.py` 只改了时间戳取值）；未提交凭据。

**刻意未做（都写明了理由，别反复重问）**：

- **5 条行为差异**（D-13 `@class` 多值属性、M-9 `@ownText` 与 `@textNodes` 雷同、
  M-10 去重范围过宽、M-8 `@html` 内层/外层、M-7 `@text` 换行）——
  属"哪种更好"的取舍，**等用户裁决**；建议见 legado-rule-spec-diff.md 第 1 节。
- **请求侧 `header` 注入**：✅ **已实现**（`47f66ca`）。落法是注入**原始规则**、
  由 shim 在自己的 JS 环境里求值（`__nhParseHeaders`）—— 同时避开"从
  `_build_js_context` 里再跑一次 JS 会无限递归"与"求值路径 async / 上下文构建 sync"
  两个死结，且没有时序缺口。支持纯 JSON、`@js:`、`<js>…</js>` 三种形式。
  连同 Referer 默认值（`a75158e`），书源声明的请求头现在在 `java.*` 路径上真正生效。
- **请求侧 Cookie 注入 / JS 侧限速**：见 [js-http-request-side.md](js-http-request-side.md) 第 3 级。
  限速的代价是"每次 JS 请求在 Node 内阻塞"，需先实测对并发同步的影响。
- **三处变量存储收敛**：`java.get/put`（`__nhCache`）、`source.get/put`/`Get`/`Put`（`__nhVars`）、
  规则 `@put`（引擎 `_variables`）互不相通，而 Legado 只有一个 ruleData 存储 ——
  所以「规则里 `@put`、脚本里 `java.get` 取」这条链是断的。独立规模，见同文档 §6.3。
- **`t2s`/`s2t`**：依赖第三方 JVM 词典（`com.github.liuyueyi.quick.transfer`），不实现。
- **RSA**（`createAsymmetricCrypto`/`createSign`）：hutool 的密钥解析回退链源码不在仓库，
  parity 无法核实；且 `decrypt` 默认用**公钥**语义反直觉。

**新发现的运行时限制**（与 Android 无关，别当 bug 查）：**单 DES 在 Node 17+ 不可用**
（OpenSSL 3 legacy provider，`des-ecb`/`des-cbc` 不在 `crypto.getCiphers()` 里）。
实现选择报出带原因的清晰错误而非静默返回 null。3DES 不受影响。
另：**GBK/GB2312/Big5 等 charset 在 Node 侧无内建支持**（需 iconv），同样报清晰错误。

## 34. 2026-09-19：第 33 节改动的影子回归（线上容器，只读）

**做法**：把改后的 `rule_engine.py` 与 `jsoup_shim.js` base64 送进 `novelhub-crawler` 的
`/tmp`，用 `importlib` 以相同模块名加载并重绑包属性（注意：**先导入包再加载新模块**，
否则 `js_runtime` 的导入会回到尚未执行完的模块里造成部分导入循环；且
`from package import rule_engine` 拿到的是**导入时绑定的旧模块对象**，探针要用
`sys.modules[...]`）。对**同一个真实书源**跑两遍（部署版 / 改后版）再对比。
跑完删除 `/tmp` 产物；`docker diff | grep 'app/.*\.py$'` **前后均为空**（源码零改动）。

**目标源**：`yuedu_2ca378a79b50`（風月文學網 h528，17,248 本书，规模最大且稳定可同步）。

**修复项在容器里确实生效**（旧 → 新）：

| 探针 | 旧 | 新 |
|---|---|---|
| A-3 `split_rule('a\|\|b[x="\|\|"]\|\|c')` | `['a', '', 'c']` | `['a', 'b[x="\|\|"]', 'c']` |
| A-4 `//div[@id='missing']\|\|//div[@id='b']` | `None` | `BBB` |
| A-5 `.list li##\s+\|\s+` | `[]` | `[<li>a</li>, <li>b</li>]` |
| M-1 `_eval_json({...}, '{$.a.b}')` | `None` | `42` |
| shim `java.digestHex('abc','SHA-256')` | `''`（日志报 `is not a function`） | `ba7816bf…15ad`（FIPS 180-4 向量） |

**真实流水线无回归**（旧 vs 新，逐项相同）：`discover_books(page=1)` **715 本**、
首本 `http://www.h528.com/post/29190.html`、书名 `義嫂11-20`、作者 `水臨楓 (4/15)`、
`chapter_count` **1**、首章正文 **5583 字**、正文开头一致。

**顺带在真实数据上复现了第 30 节记的 h528 内容质量问题**（两版一致，与本次改动无关）：
该书的章节标题是 `義嫂11-20\n分站\n分類\n最新文章` —— 书名+分站+分类+最新文章
这一整片站点导航被当成了章节标题。属内容质量（不是失败），修它要看该书的
`ruleToc`/`ruleContent` 回退顺序。

**注意**：影子回归只覆盖了这一个书源、并且只验证了"改动生效 + 无回归"；
它**没有**验证 header/Cookie 注入在真实站点上的效果（那需要看请求头与站点响应），
也没有覆盖反爬站点。这两点仍需在部署后对着 crawler 日志观察。

## 35. 2026-09-19：`java.createAsymmetricCrypto`（C-23 非对称加密，RSA 族）

**起点**：第 33 节的清单里，C-23 非对称那条被记为「**有不可核实缺口**」——
理由是「`KeyUtil.generatePrivateKey` 的密钥解析回退链在 hutool 里，源码不在本仓库」，
并且顺手把 `createSign` 也判成了「做不到」。

**这个前提是错的，而且错得很关键。** hutool 是公开依赖，`gradle/libs.versions.toml:40`
已经把版本钉死为 `hutool = "5.8.22"`，按 tag 取原文即可
（用 `https://cdn.jsdelivr.net/gh/dromara/hutool@v5.8.22/<path>`；
`raw.githubusercontent.com` 在本机 fetch 不到，jsdelivr 可以）。逐条核对之后：

* **不存在什么「回退链」**：`KeyUtil.generatePrivateKey(alg, byte[])` 就是
  `new PKCS8EncodedKeySpec(key)` 直接交给 `KeyFactory`，**不做 PEM 解析、不做 Base64 解码**。
* `createSign` 也**可做**：`Sign.java` 的方法面是 `sign`/`signHex`/`verify` 加 Legado
  自己的四个 `setXxxKey`；算法名是 JCE 的 `<摘要>with<RSA|ECDSA|DSA>`，Node 的
  `crypto.createSign(<digest>)` 会按密钥类型自动选方案。

**教训**：把「依赖的源码不在本仓库」当成「不可核实」，等于凭空给自己造了一个缺口。
依赖的版本号一旦钉死，它的源码就是可核实的规范 —— 先去翻 `libs.versions.toml`。

**本轮查出的、照直觉写就会错的四处**（细节见 `legado-rule-spec-diff.md` 第 1 节
「C-23 非对称加密」小节）：

1. **OpenSSL 的 PKCS#1 解密是隐式拒绝**：非法补码时返回一段伪随机数据而**不报错**，
   Java 在这里抛 `BadPaddingException`。实测 Wycheproof 的 invalid 向量经
   `privateDecrypt(RSA_PKCS1_PADDING)` 返回 126 字节垃圾。带 `try/catch` 回退的书源
   会**静默拿到垃圾内容**。→ 改用 `RSA_NO_PADDING` 取回原始块，在 JS 里按
   `RSAPadding.unpadV15` 自行校验（PS ≥ 8、`k - 11` 上限，block type 1/2 由持钥方决定）。
2. **`decrypt(data)` 默认用公钥**：Kotlin 是 `usePublicKey: Boolean? = true` 加
   `when(usePublicKey){ true -> PublicKey; else -> PrivateKey }`，`@JvmOverloads` 又生成了
   单参重载 —— **省略参数**走公钥，**显式传 `null`** 才走私钥。按 `arguments.length` 复刻。
3. **构造是急切的**：`BaseAsymmetric.init` 在两把 key 都为 `null` 时立刻生成一对
   1024 位密钥。所以「只 `setPrivateKey` 然后 `decrypt(data)`」用的是那把随机公钥。
4. **`OAEPWith…AndMGF1Padding` 在 Legado 里根本构造不出来**：`getAlgorithmAfterWith`
   只保留最后一个 `"with"` 之后的内容 → `"SHA-1AndMGF1Padding"` →
   `KeyPairGenerator.getInstance` 直接抛错。所以只有不含 `with` 的 `RSA/ECB/OAEPPadding`
   可用（默认 SHA-1/MGF1-SHA1），**这也顺带消掉了「MGF1 用哪个 hash」这个原本只能靠
   假设的分歧**。

**「只支持 RSA」是对齐不是缩水**：Legado 全仓库 grep `bcprov`/`bouncycastle` 命中 0，
`GlobalBouncyCastleProvider` 在类缺失时 `provider` 保持 `null`，且 Legado 从未调用
`setUseBouncyCastle`；所以 `Cipher.getInstance("EC"/"ECIES"/"SM2")` 在 Legado 里同样在
**构造阶段**抛 `NoSuchAlgorithmException`。

**验证**（`0a4089a`，13 条新测试，821 → 834 passed）：

* Wycheproof `rsa_pkcs1_2048_test.json` **全量** 33 组 67 条（42 valid / 25 invalid，
  覆盖 `InvalidPkcs1Padding`、`Sslv23Padding`、`InvalidCiphertextFormat`、CVE-2021-3580）
  逐条比对，**67/67 一致**：valid 解出原文，invalid 全部抛错。
* NoPadding 与**全部手工构造的补码块**都用**纯 Python `pow()`** 生成（完全不经过
  OpenSSL），所以那些断言考的是本实现自己的补码校验逻辑。
* OAEP 密文由 pyca/cryptography 生成。
* 13 处变异逐一施加，**13/13 被杀**。其中「去掉 `getAlgorithmAfterWith` 的截断」那一次
  一开始**活了下来** —— 因为 OAEP 那条断言只查消息里有没有 `AndMGF1Padding`，
  而被变异之后的「不支持的补码方式」错误消息恰好也含这个子串。改成必须出现
  `解析为 "SHA-1AndMGF1Padding"` 才被杀。**这正是变异测试的价值**：
  断言写松了，只有变异能发现。

**下一步**：`createSign`（已确认可做，顺带能覆盖 EC/DSA），以及第 33 节清单里剩下的
D（三处变量存储收敛）。本轮**未部署、未推送**。

## 36. 2026-09-19：`java.createSign`（C-23 签名）—— C-23 收口

接着第 35 节把签名的另一半也做了（`ad166b1`），依据同样是 hutool 5.8.22 原文：

* `SecureUtil.createSignature` 把算法名**原样**交给 `Signature.getInstance`，
  所以 JCE 的 `<摘要>with<RSA|ECDSA|DSA>` 就是规范，而且**大小写不敏感**。
* `SignAlgorithm` 的 17 个常量里，那三个 PSS 用的是 `SHA256WithRSA/PSS` 这种写法
  （大写 `W` 加斜杠），枚举自己的注释写着 `// 需要BC库加入支持`。**Legado 未打包
  BouncyCastle，所以这三个名字在 Legado 里也抛 `NoSuchAlgorithmException`** ——
  本实现同样在构造时报错，是对齐而非缩水。这一点很值得记住：
  "我们不支持" 和 "Legado 也不支持" 是两件事，能查清就必须查清。
* `Sign.init` 先建 `Signature` 再 `super.init()`，后者无密钥时生成密钥对；
  DSA 在 L=1024 时 N 被标准固定为 160（不是猜的），EC 取 256 位曲线
  （Legado 无密钥时生成的密钥对没人能验，选哪条 256 位曲线不可观测）。

**实现**：RSA / ECDSA / DSA × MD5..SHA-512（含 SHA-512/224、SHA-3、RIPEMD160），
`sign` / `signHex` / `verify`，密钥仍是 PKCS#8 / SPKI DER，并与
`createAsymmetricCrypto` **共用密钥解析与类型校验**（所以 EC 钥匙丢给
`SHA256withRSA` 会像 Legado 一样被拒）。明确不支持且构造时报错：`NONEwithRSA`、
`MD2withRSA`、三个 PSS 名与 JDK 别名 `SHA256withRSAandMGF1`、`Ed25519`。

**一处已知差异**：`verify` 对长度错误的签名返回 `false`，Java 的 SunJCE 会抛
`SignatureException`。`verify` 不是 `JsHelp.md` 文档化的书源接口，取"验不过"
更安全，已注明。

**验证**（834 → 839 passed）：RSASSA-PKCS1-v1_5 是**确定性**的，所以签名结果与
pyca/cryptography **逐字节相等**（SHA-256 / SHA-1 / MD5）；ECDSA / DSA 随机，
验的是"pyca 的签名能验过、换消息的验不过、自签自验能过"；
Wycheproof `rsa_signature_2048_sha256_test.json` 的**已发布**向量与
`InvalidSignature` 向量分别验过/验不过。

变异测试 **11/11 被杀**，但其中「去掉 PSS 专用分支」**第一次活了下来**：
断言只查消息里有没有 `RSAandMGF1`，而通用错误消息会**回显算法名**，原串
`SHA256withRSAandMGF1` 里就含这个子串。改成只有该分支才产出的措辞
（`PSS 签名`）之后才被杀。

**这是本轮第二次被变异测试抓到"断言因为错误的原因通过"**（第一次是第 35 节
的 OAEP 那条）。规律很清楚：**凡是断言"错误消息里包含某个词"，只要那个词
会出现在回显的输入里，断言就是假的。** 断言必须挑只有目标分支才会产出的措辞。

**C-23 至此收口**：对称加密族、非对称加密、签名三块都补完并各自有独立来源的
向量验证。剩下的是第 33 节清单里的 D（三处变量存储收敛）。**未部署、未推送。**

## 37. 2026-09-19：变量存储收敛（第 33 节清单的最后一项 D）

`1b590b0`。这条从一开始就被记为"风险最高"，原因是它同时动 Python 的 `_variables`
和 JS 的两个存储，改错的表现是**静默丢变量**。做完之后的结论是：**要动手之前先弄清
Legado 到底有几个存储 —— 答案是三个，不是"一个"**。

**关键事实**：`AnalyzeRule.kt:776` 的 `bindings["java"] = this` 意味着 `java` 就是
`AnalyzeRule` 实例，所以 `java.put`/`java.get` 与 `@put`/`@get` **是同一组函数**：

```
@put:{k:v} -> putRule -> put(k, getString(v))   // :181,:399-403
java.put   -> put(key, value)                   // :740-749
@get:k     -> get(key)                          // :699
java.get   -> get(key)                          // :754-769
```

`put` 只写 chapter/book/ruleData/source 中第一个非空层，`get` 逐层回落、**链尾是
`source.get`**。而 `cache.*` 是 `CacheManager`、`source.put` 是 `BaseSource.put`
（`CacheManager` 的另一个前缀 `v_<sourceKey>_<key>`）—— 三者互不相通。

所以"三处变量存储收敛"的正确含义**不是把三个并成一个**，而是分成 Legado 真正有的
那三个：规则变量（四条路径共用）、`cache`、`source`。改前的实际状态是
`java.put` 与 `cache.*` 挤在同一个对象里（互相看得见），而 `@put` 与 `java.get`
分在两个对象里（永远看不见）—— 两个方向都错。

**两处判断上的坑，记下来**：

1. **B-5 那条「建议用例」是错的**。它写 `@get:{baseUrl}` 应读出页面 URL，但那是
   NovelHub 自有行为：Legado 从不 `put("baseUrl", …)`（全仓库只有 `ReadRssActivity.kt:487`
   的 `put("url", …)`，与书源无关），所以 `get("baseUrl")` 在没人 `@put` 过它时就是 `""`。
   照那条用例写测试，等于把 NovelHub 的偏差固化成"规范"。
2. **删除必须能跨语言同步**。`putVariable(key, null)` 在 Legado 是删除，所以 Python 侧
   的合并回写不能只做 upsert：JS 存储里**少了**的键要按删除处理。但这里有个安全边界 ——
   只有在真的收到那份上报时才这样做，否则进程崩掉/超时留下的空存储会被读成"脚本删光了
   所有变量"，一次失败就清空全书变量。为此加了 `last_rule_vars_seen`，并专门写了一条
   测试钉住它。

**跨进程上报**：bootstrap 在结果/错误块**之前**附带一份规则变量（`__CODEX_VARS_*`）——
放在前面是因为 `_read_result` 遇到 `__CODEX_RESULT_END__` / `__CODEX_ERROR_END__` 就
停止读取。抛异常的脚本同样要上报，因为它的 `java.put` 已经执行过了。

**验证**（839 → 846 passed）：7 条新测试；15 处变异逐一施加，**15/15 被杀**。

**没做的两件事**（都记在 spec-diff 的 D 节）：跨请求持久化（需要给 Book 加列，越界）、
`_variables` 里上下文与规则变量仍未分开（只有书源显式 `@put` 一个上下文同名键时才看得出来）。

**第 33 节清单至此全部处理完**：A-3/A-4/A-5/M-1、C-22/C-23 全部 API、M-7..M-10/D-13
的裁决、请求侧 B/C、B-5、D。**未部署、未推送。**

## 38. 2026-09-19：线上「同步后台报错」——不是规则引擎，是连接池预算 > `max_connections`

`f0615b6`（代码）+ NAS compose 两行（未提交，见下）。

**用户报告**：部署到线上后，同步后台出现报错。

**现象**（只读取证）：

```
novelhub-postgres  20:42:18.951 ~ 20:42:21.944  12 × FATAL: sorry, too many clients already
crawler            sqlalchemy.exc.TimeoutError: QueuePool limit of size 10 overflow 20
                   reached, connection timed out, timeout 30.00   (20:43:02, 20:45:31)
backend            asyncpg.exceptions.TooManyConnectionsError
                   → /api/books/... 与 /api/books/.../cover 返回 500
```

窗口只有 3 分钟，之后**自行恢复**（复查时最近 3 分钟 backend 5xx = 0、crawler 池错误 = 0）。

**先排除本次部署**（遇到"刚部署就报错"最该先做的一步）：

| 证据 | 结果 |
|---|---|
| `git log b52e816..HEAD -- backend/app/services/crawl_runner.py backend/app/core/database.py backend/app/core/config.py` | **空**（这三处本次会话没碰过） |
| 部署前 / 部署后的失败任务数 | **135 : 1**，且那 1 个是 `b.sis.la` 反爬验证码页 |
| 报错里提到 JS 的两类（`Unsupported URL: @js:`、`反爬规则依赖 Legado JS`） | 发生时间 08-17 ~ 09-19 00:09，**全部早于部署 20 小时以上** |
| `max_connections=50` 是不是部署时改的 | 不是。postgres 容器 **2026-09-10 17:26 创建后从未重建**，配置自 9/10 起未变 |

**真根因**：`run_crawl_task_async` 一进来就 `async with SessionLocal() as db:`（`crawl_runner.py:239`）并**持有到整站同步结束** —— 也就是说**每个并发任务独占一条连接**。而 `_free_slots()` 在不限并发（`SYNC_WORKER_CONCURRENCY=0`，默认值）时**返回固定 32**，它自己的池却只有 `pool_size=10 + max_overflow=20 = 30`：

```python
def _free_slots() -> int:
    if limit <= 0:
        return 32          # ← 32 > 30：第 31 个任务必然等 30s 池超时后失败
    return max(1, limit - len(active))
```

更根本的是整个栈的连接预算。**每个 Python 进程各有自己的池（10+20=30）**，而 backend 跑 `uvicorn --workers 2`、crawler 容器里同时有 `queue_worker` 和 `celery worker`（主进程 + ForkPoolWorker）、scheduler 还有若干进程：

```
backend      2 × 30 = 60      ← 光 backend 一个服务就超过 max_connections=50
crawler      queue_worker 30 + celery 主/子 60
scheduler    若干进程
                        理论 ≈ 150+；实测空闲时 50 条里也已占 30 条（25 条是应用连接）
```

**触发点**：20:32 重启 → crawler 启动时 `_reset_stale_running_tasks()` 把上次被 kill 时仍处于 `running` 的 `discover_all` 任务全部改回 `pending`，**20:32:56 一次性起了 7 个**；用户在 20:37 / 20:39 / 20:44 又起了几个 → **11 个全站同步并发**；再加上前端约 0.5s 一轮地轮询 `/api/crawl/tasks/{id}` → 20:42:18 打满 50。

**修法**（`f0615b6`，`backend/app/core/{config,database}.py` + `backend/app/services/crawl_runner.py`）：

1. `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` 让池大小可配（默认仍是 10/20，向后兼容），于是"栈共享一个小数据库"的部署可以按服务缩小池。
2. `db_pool_capacity()` 报告"一个池实际能同时服务多少连接"；`task_concurrency_limit()` 把并发上限（操作员的 `SYNC_WORKER_CONCURRENCY` **和**"一源一 worker"默认）**都夹到该预算内**，并留 4 条给队列循环与 `_write_task_row` —— 后者恰恰在"所有任务同时失败"时才需要连接。
3. `_worker_loop` 里 `limit <= 0` 的分支和那个固定的 32 一起删掉：`limit` 现在恒为正，循环条件简化为 `len(active) < limit`，`_free_slots()` 只负责"填满空位且不超预算"。

**验证**（846 → 851 passed）：5 条新测试；7 处变异逐一施加，**7/7 被杀** —— 包括"改回固定 32"、"操作员上限不再夹"、"槽位数等于整个池（不留预留）"、"worker 循环忽略预算"、"引擎不再读池配置"。

**线上 compose 两行**（`/volume1/docker/NovelHub/novelhub/docker-compose.yaml`，已备份为 `docker-compose.yaml.bak-20260919-211037`）：

```diff
-      -c work_mem=32MB
+      -c work_mem=16MB
-      -c max_connections=50
+      -c max_connections=200
```

`work_mem` 一起降是因为它按**每个排序/哈希节点**收费：连接数翻 4 倍而不动它，12G 的 postgres 容器最坏情况内存也会翻 4 倍。改 `command:` 必须**重建 postgres 容器**才生效（数据在 `./data/postgres` bind mount 上，重建不丢数据），所以这条和镜像重建放在同一个窗口做。只改文件不重建 = 不生效（`SHOW max_connections` 仍是 50）。

**顺带确认的第 1 节结论**：NAS 用预构建镜像 —— compose 里 backend/crawler/scheduler **只有 `image:` 没有 `build:`**，代码是 COPY 进镜像的（只有 `./storage` 与 `/imports` 是 bind mount），所以 `docker compose restart` 不会让代码生效，必须重建镜像。注意部署目录 `/volume1/docker/NovelHub/novelhub/backend` 里的源码停留在 8/10（`plugins/yuedu/` 还是拆分前那 4 个文件），**不是**构建镜像用的那份。

**部署机制（复核）**：绿联 Docker 可视化上的「重新部署」**不是 restart**，而是 compose v5.1.3 的 `up -d`：容器 label 里有 `com.docker.compose.*` 与 `replace`，四个镜像的 `RepoDigests` 非空（说明是从 Docker Hub 拉的），NAS 上 buildx 缓存最新记录停在 5～6 周前（NAS 不 build）。所以这次改 `command:` 后的一次点击会**连 postgres 一起重建**，`max_connections=200` 随之生效。

**一个已经踩到的坑**：线上镜像 build 于 `20:11–20:13`，而 `1b590b0`（变量存储收敛）提交于 `20:05:47` —— 镜像里却没有它（`__nhRuleVars=0`、`last_rule_vars=0`）。原因只能是构建时那个 checkout 落后于本地：提交还没 push，构建机 pull 不到。**构建前必须先 push、再在构建机上 pull**，并在 push 镜像前自检：

```bash
docker run --rm --entrypoint sh lonezy/novelhub-crawler:latest \
  -c "grep -c task_concurrency_limit /app/backend/app/services/crawl_runner.py"   # 必须 >= 1
```

**后续（已完成）**：2026-09-19 21:53 镜像重建并重新部署，postgres 同时重建，`SHOW max_connections` = 200。提交已推送。
---

## 39. 同步页三个现象 + 队列静默停摆 12 小时（2026-09-20）

**现象**（用户报）：①点同步后任务不显示；②点暂停任务直接从页面消失；③历史任务显示 100 条但无法清理删除。

**根因 1（①②，列表被饿死）**：`CrawlTaskRepository.list_recent` 用 `STATUS_RANK={running:0, failed:1}`
再按 `created_at desc` 排，前端要 `limit=100`。线上 `failed=137`，实测 TOP100 **全是 failed**：
新建的 `pending` 和刚暂停的 `paused` 都是 rank 2，被挤到 100 行之外。任务没丢，只是"排不上"；
`loadTasks()` 找不到活跃任务还会 `crawlStore.clear()`，选中面板一起空掉。

**根因 2（③，功能缺失）**：`/crawl/tasks` **从来没有 delete / clear 接口**，前端也没有按钮；
`crawl_logs` 还没有外键，删任务会留孤儿日志。

**根因 3（真正严重：worker 12 小时不消费）**：`_worker_loop` 把启动过的任务全放进 `active`，
只有协程返回才释放槽位、`running_sources`（同源互斥）和会话。暂停/取消只在 sync 的
checkpoint（`before_step` / `checkpoint_cb`）里被发现；源站被反爬/代理拖住时协程长期到不了
checkpoint，**槽位就被用户早已暂停的任务永久占住**。线上证据：15 paused / 24 cancelled /
**0 running**，9 个 `09:36:02` 新建的任务一直 pending，且这 9 个源与 paused 的源完全重合
（`pending_shadowed=9`），于是永远排不上。

判定"循环根本没跑到调度"的方法（可复用）：`_next_pending_tasks` 的 `WHERE status='pending'`
没有索引 → 必然 seq scan，所以 **`pg_stat_user_tables.seq_scan` 冻结 = 该查询没执行**。
实测 `crawl_tasks.seq_scan` 60 秒零增长，同期 `idx_scan` 每分钟恰好 +30（= 前端每 2 秒轮询
`GET /crawl/tasks/{id}` 走主键那一次）。能跳过 `_next_pending_tasks` 的代码路径只有
`len(active) >= limit`（= 26）—— 即 26 个协程全部卡死。worker 进程本身健康：
PID 7 在 `do_epoll_wait`、CPU 不增长、池 12/30 没满，所以不是连接池问题。

**改动**：
- `backend/app/services/crawl_runner.py` 新增监督器：`_ActiveTask` 保存每个在跑任务的监督状态；
  `_read_active_task_states()` 一次查询批量读 `status/progress`；纯函数 `_abandoned_tasks()`
  判定谁该放弃（行状态离开 running/pending 超过 `SYNC_TASK_STOP_GRACE_SECONDS`，或 running 但
  progress 心跳 `SYNC_TASK_STALL_SECONDS` 未变）；`_supervise_active()` 取消协程（stalled 的先用
  `status='running'` 守卫写成 failed）；`_release_abandoned()` 回收"连取消都不理"的僵尸槽位
  （`released=True` 让它的 finally 不再去抢新任务的源）。`_worker_loop` 每次监督共用同一个 `now`，
  且监督清空 `active` 后要 `continue`（`asyncio.wait([])` 会抛 ValueError）。
- `backend/app/core/config.py`：`SYNC_TASK_STOP_GRACE_SECONDS=120`、
  `SYNC_TASK_SUPERVISE_INTERVAL_SECONDS=15`、`SYNC_TASK_STALL_SECONDS=3600`（0 = 关看门狗）+ `_seconds_setting()`。
- `backend/app/repositories/crawl_task.py`：`STATUS_RANK = {running:0, pending:1, paused:2}`，
  **failed 不再参与排名**（落进 CASE 的 ELSE，永远排在活跃任务之后）。
- `backend/app/api/routes/crawl.py`：`DELETE /crawl/tasks/{id}`（先删 `crawl_logs` 再删任务，
  pending/running 要求先取消）、`POST /crawl/tasks/clear-history`（只删四种终态；非管理员只删自己的，
  与列表同规则）。
- 前端：`SyncPage.vue`（排序与服务端一致、行内删除、清理历史按钮）、`stores/crawl.ts`
  （`POLLABLE=[pending,running]`，paused 不再每 2 秒轮询 —— 那正是这 12 小时里唯一的数据库活动）、
  `stores/i18n.ts`（zh/en 各 6 个新键）。

**验证**：851 → 862 passed；11 处变异逐一施加 **11/11 被杀**（改回 failed 排名、暂停不回收、
看门狗不触发、pending 也当过期、`0.0` 当未设置、僵尸保留源、循环不监督、设置不读环境、
删除不删日志、running 可删、清理历史连 pending 一起删）；`npm run typecheck` 与 `npm run build` 通过。

**待用户处理**：重建 **四个**镜像（本次含 frontend，上次只重建了三个），重新部署即可 ——
crawler 重启会自然清掉当前僵尸槽位，那 9 个 pending 任务会立刻开跑（源站仍在反爬，失败是源站问题）。
postgres 不用再动。

## 40. 正文搜索命中片段：手机上"看不到命中词"（2026-09-20）

**现象**（用户报）：正文搜索的结果，手机端和电脑端显示的内容不一致，手机端更少，而且**显示出来的
内容里不一定有命中词**。

**根因 1（后端，命中词压根不在片段里）**：单条件正文搜索走 `_single_condition_search` →
`_hydrate()`，而 `_hydrate` 用**空 query** 取正文（`search("")`）。Meilisearch 只围绕 query 词做
crop，空 query 下返回的就是**章节开头**，所以命中词通常根本不在片段中。线上实测（正文「老鸡婆」，
4 条命中）：3 条 `snippet.find(词) == -1`，片段开头是书名/作者/发布日期/pixiv 字数，即章节头部。

**根因 2（前端，两行截断是"按像素"不是"按字符"）**：两端都用 `line-clamp-2`，但一行能放多少字
取决于视口：桌面一行约 70+ 字，手机（360px、`text-xs`）一行约 26 字，两行 ≈ 52 字。片段若以命中词
为中心（旧 `_snippet(radius=80)`，或引擎 conjunction 的居中 crop，实测命中词落在 118 字窗口的第 73 字），
桌面两行看得到、手机两行看不到 —— 这就是"手机端更少、且看不到命中条件"。

**改动**：
- `backend/app/services/search.py`：`SNIPPET_LEAD_CHARS=12` / `SNIPPET_TAIL_CHARS=160`，`_snippet()`
  从"以命中词为中心"改为"以命中词为起点"（前留 12 字 + `...`，后留 160 字）；12 + `...` 保证命中词
  落在**手机第一行**内（360px 一行约 26 字），尾巴才是截断吃掉的部分。
- 正文片段改在 `_scan_condition()` 里生成 —— 那是唯一同时握着这批命中原文的地方（扫描窗口 300 行），
  页码缓存行变成 `(score, id, snippet)`；只有 `attr == "content"` 才带片段，元数据行仍是 `""`，
  缓存体积不变（正文 300 行 ≈ 60KB）。**不要再把正文片段交给 `_hydrate()` 的空 query crop。**
- 多条件 AND（引擎 conjunction）用 `_hydrate_around()` 的居中 crop，改为再锚定一次
  （`_serialize_scored_hit(..., values=...)`）。`_hydrate` 的空 query 语义保持不变（不会因 query
  过滤而丢文档，`_hydrate_around` 做不到这点）。
- 前端新增 `frontend/src/utils/snippet.ts`（`splitSnippet`）与 `components/SnippetText.vue`，
  SearchPage / BooksPage 共五处片段用它把命中词包成 `<mark>`。

**验证**：866 passed（原 862 + 4 新增）；6 处变异全部被 KILL（扫描不建片段、恢复对称窗口、lead 调大、
serialize 丢片段、conjunction 不锚定、元数据行带片段）。线上 A/B（把修好的 `search.py` load 进
backend 容器跑真实索引）：单条件正文的 ids 与 total **完全一致**，`snippet.find(词)` 由 -1 / 73
变成 15（= 12 + `...`）或更小。headless Chrome 在 360px 渲染真实片段另确认两点：`<span>/<mark>`
作为 `line-clamp-2` 的子元素**不会被块级化**；修复前手机首行是书名/作者，修复后首行就是高亮的命中词。

**排错入口**：`snippet` 字段可由正文扫描窗口缓存，所以改了 `_snippet` 的窗口参数后页码缓存键不含它
（`PAGE_CACHE_TTL_SECONDS=120`，两分钟内新参数不会立刻生效，属正常）。

## 41. Cookie 更新不改时间戳 /「自动 AI 分析」关不掉（2026-09-20）

**现象**（用户报）：
1. 失败的 AI 分析说 Cookie 是"很久以前"保存的，但用户确信自己更新过 Cookie。
2. AI 页面的「同步失败后自动 AI 分析」开关关不掉，刷新后又自己打开。

**根因 1（Cookie 的值换了，时间戳没换）**：`cookies` 表只有 `created_at`（首次入库），
`PUT /cookies/{id}` 只重写 `cookie_data`。AI 诊断把 `created_at` 渲染成「Cookie 保存时间」，
于是当天刚粘贴的 Cookie 被算成「间隔约 40 天」，模型据此判定 Cookie 已过期、让用户再导出一次。
线上实测（`sync_diagnoses` 对照 nginx 访问日志）：
- 爱丽丝书屋 `e3d1369d…`（`yuedu_31a56dc1e2a9`）：创建 2026-08-11 20:52:52；诊断 2026-09-20 17:24:01
  写「Cookie 保存于 2026-08-11、本次任务在 2026-09-20，间隔约 40 天」；而同一行在 **2026-09-20
  12:21:58** 刚被 PUT 更新过（200）。值是最新的，被算成 40 天前。
- 搬山人小说网 `4c7525f6…`（`yuedu_fc5c098852e0`）：创建 2026-08-13 16:35:00；诊断 2026-09-20 11:53:30
  写「Cookie 是 2026-08-13 写入的、距今已一个多月」；而该行在 2026-09-16 14:32:20 与 **2026-09-18
  12:52:43** 都被 PUT 更新过，距诊断只有两天。
所以**新 Cookie 确实替换了旧值**（用户问的就是这个）；坏的是"保存时间"这个字段。

**根因 2（开关被 Pydantic 静默丢掉）**：`AIConfigUpdate` 没声明 `auto_diagnose`。Pydantic 默认丢弃
未声明字段，`model_dump(exclude_unset=True)` 里就没有它，`set_ai_config` 永远写不到；线上
`app_settings` 里**根本没有 `ai_auto_diagnose` 这一行**。前端 `loadAIConfig` 用
`res.auto_diagnose !== false` 兜底成 true，所以开关每次都弹回打开；接口还返回 200、UI 显示「已保存」。
存储层 `FIELD_TO_KEY` 早就备好了 `auto_diagnose → ai_auto_diagnose`（`set_ai_config` 也认这个 bool），
断的只有请求模型这一环。

**改动**：
- `models/cookie.py` 加 `updated_at`（`server_default=func.now(), onupdate=func.now()`）。用 `onupdate`
  而不是只在路由里赋值：写 `cookie_data` 的入口有四个（`routes/cookies.py`、凭据自动登录
  `routes/credentials.py`、`cookie_health._try_refresh`、手动登录），ORM UPDATE 会自动带上时间戳。
- 新迁移 `0035_cookie_updated_at`：加列 → **用 `created_at` 回填** → 补 `DEFAULT now()`。回填绝不能用
  `now()`，否则所有老 Cookie 会一起变成"刚更新"，比原来的错更危险。`test_migrations` 的 head 断言同步改。
- `services/ai_diagnosis.py`：证据同时给「最近写入」与「首次保存」，口径里写明**判断新旧只看最近写入**；
  选行也从 `created_at` 改成 `updated_at or created_at`（就地更新的行不该被"先入库"顺序挑中）。
- `routes/admin.py`：`AIConfigUpdate` 补 `auto_diagnose: bool | None = None`。
- `routes/cookies.py`：更新落一条 info 日志（原来更新路径**完全没有日志**，排障只能翻 nginx）。
- 前端：书源面板的 Cookie 行显示「最近更新」；展开书源时把已存的 `expired_at` 回填进 `datetime-local`
  —— 原来面板对着一个已有 Cookie 却显示空日期，点「更新 Cookie」会把用户没碰过的 `expired_at`
  静默清成 null（既有 14 行数据的 `expired_at` 本来就都是空，属潜在坑）。

**验证**：866 → 873 passed（+7）。把 5 个源码文件 `git stash` 掉跑新测试 **6/6 失败**（另一个是
"新值确实替换旧值"的守卫测试，两边都过），`git stash pop` 后全绿；`npm run typecheck`、`npm run build`
通过。`alembic upgrade 0034_source_sync_interval:0035_cookie_updated_at --sql` 产出：
`ALTER TABLE cookies ADD COLUMN updated_at TIMESTAMP WITHOUT TIME ZONE` →
`UPDATE cookies SET updated_at = created_at` → `ALTER TABLE cookies ALTER COLUMN updated_at SET DEFAULT now()`。

**待用户处理**：重建 `lonezy/novelhub-backend` 与 `lonezy/novelhub-frontend` **两个**镜像并重新部署。
backend 的启动命令自带 `alembic upgrade head`，迁移会自动执行。部署后老 Cookie 的「最近写入」等于
它的首次保存时间（故意如此），再更新一次就会看到时间跳到当下。

## 42. 部署第 41 节后登录 502 九分钟：迁移在等 cookies 的表锁（2026-09-20）

**现象**（用户报）：重建 backend + frontend 镜像并重新部署后，登录 502，约 9 分钟后自己好了。

**直接原因**：后端的启动命令是 `alembic upgrade head && uvicorn ...`（`&&` 串联）。迁移卡在等表锁上，
**uvicorn 就一直没启动**，nginx 没有上游 → 任何请求（含登录）都是 502。与登录逻辑无关。

**现场证据**（pg_locks / pg_stat_activity，`cookies` 上共 19 条锁）：

| 进程 | 在做什么 | cookies 上的锁 | granted |
|---|---|---|---|
| 66654、66771、68782 | `idle in transaction`（读过 cookies 后事务一直没结束） | AccessShareLock | ✅ 已持有 |
| 68820（alembic） | `ALTER TABLE cookies ADD COLUMN updated_at` | AccessExclusiveLock | ❌ 排队 |
| 67718、67399 等 15 个 | `SELECT cookies …` | AccessShareLock | ❌ 被 ALTER 挡住 |

时间线：21:09:06 三个长事务拿到读锁 → 21:09:47 ALTER 开始排队 → 21:18:16 持锁事务结束、ALTER 立刻
完成、uvicorn 拉起、healthy。

**根因 owner（不是第 41 节的改动有错）**：`ALTER TABLE` 必须拿 `ACCESS EXCLUSIVE`，这是 Postgres 的
规定；真正的毛病是 **`services/sync.py` 把「读 Cookie」和「爬完整本书」放在同一个事务里**。5 处
`select(Cookie)` 都写在 `self.db`（爬取会话）上，Postgres 会把那次读拿到的 `ACCESS SHARE` 一直持有到
事务结束，于是 `cookies` 被锁几分钟。`ALTER TABLE` 只是把这件事暴露出来——**任何将来动 `cookies`
（或其它热表）的迁移都会再触发一次同样的 502**。

**改动**：`services/sync.py` 新增模块级 `load_source_cookie(source_id)`，用**自己的短会话**
（`async with SessionLocal() as db`）读 Cookie 并立即关闭；5 处调用点全部换用它。Cookie 从不被 sync
写入，所以唯一变化就是锁的生命周期。`routes/crawl.py::retry_task` 里还有一处同类写法（见下）。

**验证**：866/873 → **874 passed**。改动后未加 fixture 时 **23 个 sync 测试立刻失败**
（`ConnectionRefusedError`：新路径不再走 mock 的 `db`，而是去连真实 `SessionLocal`）——
这 23 个失败本身就是「5 处调用点确实全部走新路径」的证据。`test_sync_service.py` 加 autouse fixture
`_no_stored_cookie` 默认「该源没有 Cookie」，需要 Cookie 的两个用例显式 patch；新增
`test_stored_cookie_is_read_on_its_own_session` 断言独立会话被打开**并且被关闭**（锁就是在关闭时释放的）。

**待用户处理**：重建 `lonezy/novelhub-backend` **和 `lonezy/novelhub-crawler`** 两个镜像——
crawler 镜像内嵌了 `backend/` 这份代码（`COPY backend/ ./backend/`），它是真正压着锁的那一方，
只重建 backend 不解决问题。

**已发现但未改（同类，等确认）**：`backend/app/api/routes/crawl.py::retry_task` 第 291-294 行
在自己的请求会话（长事务）上读 Cookie，而那个 `plugin` 变量**后面根本没被使用**——`svc.sync_bookshelf()`
会自建 plugin 并自己设置 Cookie。也就是说这 4 行的唯一可观察效果就是压住 `cookies` 的读锁，直接删掉即可。

## 43. 「容器一直报 Configured proxy … ReadTimeout」：代理没坏，是 Icu 源站首字节撞上读超时（2026-09-20）

**现象**（用户报）：metacube(xd) 代理本身正常可用，但 crawler 日志持续出现
`Configured proxy http://…:27890 request failed (ReadTimeout); retrying direct`，且日志里的地址从
`192.168.1.17:27890` 变成 `127.0.0.1:27890` 后依旧。

**先证伪「代理/网络不可达」**（全部在 NAS 上实测，非推断）：

| 检查 | 结果 |
|---|---|
| 容器网络模式 | 全部 `network_mode: host`；27890 是 metacubexd 里 mihomo 的 `MIXED_PORT`，`*:27890` 在听 |
| 容器内裸 `CONNECT` 握手 | `HTTP/1.1 200 Connection established` 耗时 **0.00s**（127.0.0.1 与 192.168.1.17 都是） |
| mihomo 自身日志 | 每个连接一行 `match Match using 节点选择[日本JP-HY2]`，无错误、瞬时 |
| 同一代理同一节点并发测 6 个源站 | h528 0.35s、cool18 1.16s、yswhub 1.62s、alicesw 0.64s、yaoluku 0.32s **全部 200** |
| 同批直连 | **6/6 全挂**（ConnectTimeout / ConnectError）——这些站本来就只能走代理 |

**根因**：唯一失败的是 `Icu`（源 id `yuedu_963f7dd31df3`，`ztopaq7zrz.hq555.icu:1678`）。实测它
**首字节（TTFB）22.92s / 25.32s / 28.68s**（三次都是 HTTP 200、73901 字节），而爬虫的读超时是
`YUEDU_HTTP_READ_TIMEOUT` 默认 **25s**（容器内没有任何 `YUEDU_*` 覆盖）。也就是说这台源站**正好骑在
超时线上**：过线就 ReadTimeout → 打 warning → 转直连 → 直连必然 ConnectError → 该书同步失败。
代理只是被动转发那个 25s 的首字节，**它没坏**。

量化（容器 22:08 重启后约 40 分钟）：`Sync complete` 1152 次 / `Failed to sync` 12 次，**其中 11 次是
hq555**；代理告警 36 条 = ReadTimeout 24 + ReadError 4 + ConnectTimeout 4 + ConnectError 3。

**顺带查出的真 bug（owner: `_get`/`_post` 的候选循环）**：`_mark_transport_failure` 把代理拉黑
`YUEDU_TRANSPORT_COOLDOWN_SECONDS`（默认 60s）后，`_ordered_transports` 会把**直连排到第一位**；此时
直连一失败，循环里的 `if proxy is None: raise` 就**直接抛出**，后面的代理候选根本没被试。对「代理慢但
能成、直连必挂」的源，一次超时 = 整个冷却窗内该源全部失败。日志证据：22:47:58 三本书失败报
`ConnectTimeout`，而同一时段**没有任何代理告警**——正是「直连优先 → 直接放弃」这条路径。

**改动（按用户指定顺序 C → B → A）**：

- **C（可观测性）**：`transport.py` 四处 fallback 告警补上 URL 与「下一跳是谁」。
  原来只说「代理失败了」，不说目标地址——这正是这次要翻 mihomo 日志、逐站实测才能定位的原因。
- **B（正确性）**：两个候选循环改为按 `enumerate` 判断 `is_last`，**只有最后一个候选失败才 raise**；
  失败方是直连时也照实说（`Direct connection request failed for …; retrying proxy …`），
  不再用「Configured proxy」误标。HTTP 状态那一支同样改为 `is_last or status not in (…)`。
- **A（部署旋钮，已上线）**：NAS `.env` 加 `YUEDU_HTTP_READ_TIMEOUT=45` +
  `YUEDU_HTTP_RETIRE_SECONDS=65`。**这两个必须成对**：`_retire_grace_seconds()` 默认 45 是照着
  「读超时 25s」写的，读超时提到 45 而不管 retire，就会在请求还在飞的时候关掉退役连接池。

**验证**：`877 passed`（874 + 3 个新用例）。三个新用例在改动前的旧文件上**全部失败**
（`git stash` 掉 transport.py 复跑：除 4 处告警不报 URL 外，`test_get_still_tries_the_proxy_when_direct_is_ranked_first`
与 `test_get_raises_only_after_the_last_candidate_fails` 报 `ConnectError`——直连的错误直接抛出、代理没被试）。
新用例：`test_proxy_failure_warning_names_the_url`、`..._direct_is_ranked_first`、`..._last_candidate_fails`。

**A 的线上验证**：recreate 后 `novelhub-backend` / `novelhub-crawler` 的 `printenv` 均为 `45` `65`，
backend `{"status":"ok"}`、nginx `GET /` 200。重启前 `pg_stat_activity` 曾瞬时出现 24 个
`idle in transaction`（活跃同步并发数），重启后稳定回到 1——即第 42 节那个「读锁压住迁移」的机制是
**并发同步数**决定的，不是连接泄漏。

**待用户处理**：重建 `lonezy/novelhub-backend` **和 `lonezy/novelhub-crawler`** 两个镜像并重新部署，
C 和 B 才会生效（NAS 不 build，镜像是从 Docker Hub 拉的）。A 已在线上生效，且**单独就能让 Icu 那
462 本书过线**。

**同型未改（等确认）**：`images.py:130` 与 `book.py:534` 也是 `if proxy is None: break`——直连优先时
同样会跳过代理，只是这两处是「尽力而为」的封面/正文图（失败只返回 None），且它们已经有带 URL 的收尾
告警，所以影响小得多。
## 44. 搜索结果加封面、加「书籍」跳转、分页可直接跳页（2026-09-24）

**现象**（用户报）：① 搜索结果里是书籍时不显示书籍图片；② 正文搜索点进去直接是正文，没有入口回这本书的书籍页；
③ 结果出来以后只能一页一页点「下一页」，不能直接跳页。

**根因（都在前端 + 一个后端字段缺口，不在索引）**：

1. **结果里没有封面字段**。`/api/search/advanced` 的命中对象只带标题/作者/简介/片段，前端无从画图；
   `PostSearch` 路由里 `_filter_visible_hits` 虽然已经在查 `books` 表，但只 select 了 `id/owner_id/is_public`。
2. **章节命中的点击目标是阅读器**（`/books/{book_id}/chapters/{id}`），阅读器没有回到书籍页的入口，
   书籍命中里「按正文匹配」的那一档（带 `matched_chapter`）同样直接进正文。
3. **三个结果列表只有上一页/下一页**：`BooksPage.vue` 的本地搜索、高级搜索、书库浏览各有一段
   分页控件，`SearchPage.vue`（/search）那更彻底——**完全没有分页**，只取 30 条，`total` 再大也翻不到。

**改动**：

- 后端 `api/routes/search.py`：`_load_book_meta` 一次查询同时取回 `cover/display_cover` 与可见性字段，
  原来的可见性判定改从同一份 map 读；新增 `_cover_path` / `_with_cover` 给**每条命中**补 `cover` + `cover_url`
  （章节命中用 `book_id` 找书，所以章节结果也有书封）。封面规则与 `books._book_cover_value` 一致：
  用户自选封面 > 书源封面；远程 URL 原样返回，本地文件走 `/api/books/{id}/cover`；**没有封面就不给字段**，
  前端据此显示占位块而不是指向必然 404 的 `<img>`。查询失败只记一条 warning 并返回无封面结果——
  封面是装饰，不能把搜索变成 500。
- 前端 `BooksPage.vue`（本地搜索、高级搜索、书库浏览）与 `SearchPage.vue`（/search）：
  结果行左侧加 56×74 封面缩略图（`@error` 时退回书名占位）、加「书籍」按钮跳到 `/books/{id}`、
  分页加「跳至 __ 页」输入框 + 「跳转」（页码越界自动夹到 1..总页数）。
  `SearchPage.vue` 同时补上分页：`offset` 状态 + 30/页，条件变更回到第 1 页。
- `stores/i18n.ts`：新增 `search_goto_page` / `search_goto` / `search_open_book`（zh + en）。

**验证**：`backend` 全量 `902 passed`（其中 `tests/test_search_cover.py` 8 条：本地封面走 `/api/books/{id}/cover`、
自选封面优先、章节用所属书的封面、无封面不给字段、不可见书照旧被过滤、封面查询挂掉仍返回命中、
非管理员的 `total` 是真总数、GET 路由同样）；`vue-tsc --noEmit` 通过；`vite build` 通过。

**未做（下一步）**：线上那次「同步停住很久」的定位。本机到 NAS 的 SSH（10022）被拒（TCP 能通但
SSH banner 阶段连接被拒，Node 客户端显示 ECONNREFUSED），Web 侧 18088 可用但 `/api/crawl/tasks` 需要
登录态。用户选择自己修 SSH 通道（或给一个浏览器里的 `novelhub_token`），拿到任一条通道后再读线上任务表。

**部署提醒**：本次改了 backend 与 frontend，**重建 `lonezy/novelhub-backend` 与 `lonezy/novelhub-frontend`**；
crawler 与 postgres 不用动。

**复审后的修正（同一批改动，独立审阅发现 5 个真问题）**：

1. **非管理员的 `total` 被压成 `len(hits)`**（`routes/search.py`，第 44 节之前就有的老逻辑）→ `total` 永远
   不超过一页，于是**普通用户的「下一页」永远禁用、页码永远 1/1，新加的跳页框也不出现**。前端
   `v-if="total > pageSize"` 正是靠它。已改成对所有人都返回真实总数：可见性过滤照旧生效（列表里没有
   被隐藏的书），而"总共多少条"本来就不泄漏**是哪几本**，比"这一页装下了几条"更接近真话。
   `/api/search` 的 GET 路由同步放开。
2. **跳页框与列表不同步**（`BooksPage.vue`）：框里只跟随**路由 offset**（本地/高级搜索用），书库浏览用的是
   `page.offset`，于是浏览翻页时框里数字不动、再点「跳转」会跳到另一个页。改成同时跟随
   `[currentPageNumber, browsePageNumber]`，按当前视图取哪一个。
3. **`SearchPage.vue` 的 `changePage` 在"夹到当前页"时提前 return**，没有回写页码 —— 输入 9 而只有 2 页时
   框里会一直留着 9；空输入（`Number("") === 0`）也被静默吞掉。已改成先回写再判断，空输入显式还原。
4. **`/search` 的分页条在 `v-if="results.length"` 里面**：越界/窗口外的空页只显示"没有找到结果"，
   没有任何回到上一页的入口。已把分页条移到该分支之外，并加一条「这一页没有结果（结果窗口只覆盖前若干条
   匹配）」提示。
5. **`/search` 页漏了封面**（第 44 节初稿写成"两端都加了"是不准确的）：接口已经给每条命中带
   `cover`/`cover_url`，但 `SearchPage.vue` 的 `SearchHit` 与行模板都没接。已补上 56×74 缩略图 +
   `@error` 占位兜底。

复审同时确认没有的问题：类型检查/事件参数无误、偏移量都被夹在 `[0, (pages-1)*size]`、旧行内容没有被删
（只是被包了一层，`@click` 移到内层 div、书籍按钮是兄弟节点）、条件变更回第 1 页正确、sessionStorage
分页缓存不会混用改版前后的页大小。

## 45. 正文搜索只有 300 条 —— content 候选窗口是死上限（2026-09-24）

**现象**（用户报）：正文搜索翻到大约第 8 页就没有了，"搜索结果只有 300 条"。

**根因**：`services/search.py` 的 `CONTENT_CANDIDATE_LIMIT = 300` 是**硬上限**，不是本页的取数上限。
正文打分必须拿到章节正文，所以候选窗口只能取 300 章（1000 章 = 96 MB / 18-25 s）；
而窗口就是被排序、被缓存、被翻页的那份排名 —— `_single_condition_search` 里 `ranked[offset:offset+limit]`，
`total = len(ranked)`。于是第 9 页（offset 320）永远取到空列表，`total` 最多 300，看起来就是"只有 300 条"。
注意 `total` 本身还偏小：窗口里 300 个**引擎候选**，经 Python 精确子串过滤后可能只剩一百多条，
所以真含关键词的章节数远多于页面显示的数字。

**改动（`services/search.py`，其余文件不动）**：

- 新增 `_content_window_for(offset)`：窗口按 `max(CONTENT_CANDIDATE_LIMIT, offset + 1)` 向上取整到 300 的倍数，
  上限 `CONTENT_WINDOW_MAX = 2000`。第 1~8 页仍是一次 300 候选扫描；第 9 页 600、第 13 页 900……
  每次翻页只多付一档，且窗口随缓存键一起变（`PAGE_CACHE_TTL_SECONDS` 内重复翻页免费）。
- `_scan_condition` 加 `chunk_size`：窗口比一档宽时**按 1000 行分块**取（Meilisearch 不会一次给出
  2000 章正文；分块的第二重作用是短页即结束，避免空页把循环卡住）。metadata 传 `chunk_size=window`，
  所以它依旧是「一次 10000 宽请求」，第 28 节的既有行为没变。
- 超过 2000 的页从最后一档里出（可能变短或为空）——这是刻意的：想真正「全库任意深」应该做
  索引期 n-gram + filter 子串匹配（第 28 节的「未做」项），而不是继续放大窗口。

**验证**：全量 `902 passed`（新增 4 条：窗口随页码增长的边界、只有正文走分块、
跨页扫描不漏不重、正文与 metadata 的窗口/分块差异）。

**部署提醒**：与第 44 节同批，重建 `lonezy/novelhub-backend`（+ frontend）即可。

## 46. 合集帖「一章=一本」只读到开头；首页导航 / 分类 / 书库入口调整（2026-09-25）

**现象**（用户报）：「【忘尘山:高冷仙子皆为炉鼎】1-23」这类书只有一个章节，点进去只有第 1-2 章，
3~23 章看不到 —— "并不会继续加载剩余的页面"。同一批诉求还有：顶部导航只留「书库」、分类要换行、
「按书源浏览」挪到书源搜索页、整个书库要有「查看全部」。

**根因（只有第一条是 bug）**：禁忌书屋（cool18）这类论坛书源的 `ruleToc` 是「一个帖子 = 一本单章书」，
`chapterUrl` 就是 `@js:baseUrl`；合集帖的**帖子正文里**用 `<a>` 列出其余分帖（3、4-6 … 22-23）。
`fetch_book` 只看到 TOC 规则返回的那一个自身条目，11 个分帖从未被抓取 —— 内容不是被截断，
而是从来没下过（线上核对：`chapters` 只有 1 行，`000001.md` 只含第 1-2 章正文）。
书源自带的 `bookSourceComment` 明写「不自动合并同系列多帖」，所以这不是源站 bug，是 NovelHub
缺一层「帖子正文里的分帖链接 = 本书的后续章节」的识别。

**改动**：

- `yuedu/parsing.py`：新增 `_content_body_elements()`（用**书源自己的 `ruleContent.content` 选择器**
  定位正文元素）、`_series_index_parts()`（正文内的同站链接 → 分帖）与 `_title_key` /
  `_common_key_prefix` / `_key_prefix_tail` 三个纯函数。判据四条**同时**成立：在正文元素内、同主机、
  不是书页自身 URL；候选 ≥2 条；链接标题的公共前缀 ≥4 字且是本书标题的前缀；每条去掉公共前缀后的
  尾部很短（≤12 字）且含数字（`（3）`/`（4-6）`）。分帖按**声明的分节号**排序（帖子把最新的列在最前）。
- `yuedu/book.py`：`fetch_book` 只在「TOC 只解析出书页自身这一个章节」的那一支里调用检测，
  命中就把分帖接成本书第 2..N 章（书页自身保持第 1 章，它载着开篇）。
- `yuedu/selectors.py`：新增 `SERIES_INDEX_*` 词表（导航锚文本、尾标记长度上限、前缀下限、条数上限）。
- 前端：`NavBar.vue` 顶部只留「书架 / 书库」；`BooksPage.vue` 分类栏改 `flex-wrap`（不再横向滚动）、
  新增「全部书籍」入口（`?all=1`，分页列出整个书库）、「最新入库」标题右侧补「查看全部」；
  「按书源浏览」从书架页与书库首页移到 **书库 → 书源搜索** 标签页下（原先两处各有一份，已收敛为一处）。
- `stores/i18n.ts`：新增 `books_all_books`；删掉不再使用的 `nav_novels`/`nav_comics`；补
  `reader_bookmark_add`/`reader_bookmark_remove` —— 书签按钮的 `:title` 一直在用这两个键，
  但两个语言表里都没有，悬停显示的是键名本身（第 6 项「历史遗留」排查时发现）。

**验证**：新增 4 条测试（合集帖展开并按分节号排序、正文外的「相关推荐」不展开、正文里的无关链接
不展开、「返回主帖 / 下一页」这类导航锚点不展开）；全量 `914 passed`；把线上真实 HTML
（`tid=14536503`）与线上书源 JSON 喂给 `fetch_book` 复跑 → 12 章（1-2 / 3 / 4-6 / 7 / 8-10 / 11-12 /
13 / 14-16 / 17 / 18-19 / 20-21 / 22-23），普通单帖仍是 1 章。

**要用户做的事**：镜像重建后，对这类合集帖点一次「重新同步」。章节按 URL 去重，已下载的第 1 章
不会重下，只补 2..N 章；单帖书（该源 12091 本）不受影响。

**仍有效**：书源自己声明「不自动合并」时不看这句话 —— 上面四条判据不依赖站点，任何论坛书源
只要正文里有同名前缀的分帖链接都会展开；正文里没有这类链接的单帖书完全不受影响。

## 47. 历史遗留清理：API 令牌链路、自动同步的真实机制、死代码退休（2026-09-25）

**现象**：第 46 节的「历史遗留问题」清单（每条都读过代码核实）。这一节记录两项**功能性**
缺陷的修复、一批**已确认无人引用**的代码退休，以及复查后判定**不是问题**的项。

**根因 1（功能坏）——API 令牌整条链路是死的**：设置页「API 令牌」面板写着
「用于第三方工具访问 NovelHub」，但 ① `api/routes/tokens.py` 用了 `ApiToken` 却没导入
（`NameError` → `POST /api/tokens` 永远 500，令牌根本建不出来）；② `services/auth.py` 里唯一
读 `X-API-Token` 的 `get_current_user_or_token` **零调用者**，所以能建出来的令牌没有任何接口认。

**改动（令牌）**：

- `api/routes/tokens.py`：补 `ApiToken` 导入。
- **只读**书库接口改挂 `get_current_user_or_token`：`GET /api/books`、`GET /api/books/{id}`、
  `GET /api/books/{id}/chapters`、`GET /api/chapters/{id}`、`.../content`、`.../content/meta`、
  `GET /api/search`、`POST /api/search/advanced`。**不**扩散到写入、用户私有数据（书签/进度/
  书架/Cookie）与 admin 路由 —— 令牌存在第三方客户端配置里，泄漏时不能改任何数据。
- `services/auth.py`：把这条边界写进 docstring（下一个人会先读这里）。
- 新增 `tests/test_api_token_auth.py`：创建令牌、有效令牌解析到本人、未知/已吊销令牌 401、
  只带 bearer 的分支行为不变、**令牌路由清单被精确钉死**（`test_the_token_surface_is_exactly_
  the_read_only_library`），外加「只有 books/chapters/search 三个模块 import 了这个依赖」的
  源码级保险和「admin 路由不接受令牌」的守卫。

**根因 2（文档骗人）——自动同步的排期与文档不符**：`docs/full-site-sync.md` 写「Beat 每天 03:00
跑 `daily_sync_all`」，但 `scheduler/app/celery_app.py` 的 `beat_schedule` 只有
`auto_sync_check`（每分钟）+ `check_cookie_health`（02:00）；`daily_sync_all` 及
`sync_single_source` / `resync_all_books` / `crawl_all_source` 全仓没有任何派发点
（无 `send_task`/`apply_async`/`delay`）。按旧文档排查「凌晨为什么没同步」必然走错方向。
顺带查到两件事：`services/task_queue.py::enqueue_crawl_all` 已退化成 `return task_id or ""`
的**空壳**（4 个调用点都在纯调用它，无返回值使用），而 `crawl_all_source` 被路由到 `crawl`
队列 —— crawler 容器的 Celery worker 是 `-Q scheduler` 启动的，**那个队列从来没人消费**。

**改动（自动同步）**：

- 删除 `services/task_queue.py` 与 4 处调用（`crawl.py` ×2、`yuedu.py`、`source_changes.py`）：
  `crawl_tasks` 行本身就是队列，写行即入队（`docs/crawl-queue.md`），调用点是纯噪音。
- 删除 `tasks.crawl_all_source` + `_crawl_all_source_async`（唯一派发者已不存在，队列也没人消费）、
  它的 `task_routes` 条目，以及 celery 配置里的 `crawl` 队列。
- `scheduler/app/tasks.py` 模块 docstring 改成如实描述：哪两个是**定时**的、哪三个是
  **手动入口**（`docker exec … celery -A celery_app call tasks.<name>`），并说明它
  「不是自动全站发现」，因为自动排期走 `auto_sync_check` + Admin 设置。
- `docs/full-site-sync.md`「自动更新」重写：beat 的两条 crontab、`auto_sync_check` 读 Admin →
  自动同步设置（默认关闭 / 默认 03:00 / 可设间隔）、`AUTO_SYNC_MAX_PAGES` 的真实归属、
  以及**明确写出能力缺口**：自动同步只翻目录前几页，不在前几页里的老书不会被检查新章节，
  要手动跑 `tasks.resync_all_books`。

**根因 3（熵）——已确认零引用的代码**：逐个核实调用点后退休下列载体（`code-retirement`，
本地 git 可回滚；不涉及任何持久化状态）：

| 退休对象 | 核实结论 |
| --- | --- |
| `frontend/src/pages/SearchPage.vue`（437 行） | `/search` 早已 `redirect` 到 `/books`（`router/index.ts`），全仓无引用；它是高级搜索的第二份实现 |
| `backend/app/core/rate_limit.py` | `main.py` 只留了被注释掉的导入与注册，全仓无其它引用（曾因 asyncpg/greenlet 冲突关闭） |
| `backend/app/services/storage_backends.py` | `create_storage()` 零调用者；更关键的是 S3/WebDAV 子类只覆盖 4 个方法，封面/正文图片/路径解析仍是本地实现，**从来不是一个能用的后端** |
| `backend/app/db_init.py` | `init_models()` 零引用；是绕过 Alembic 的第二条建表路径（backend 容器启动本来就跑 `alembic upgrade head`） |
| `backend/app/core/events.py` | `subscribe()` 零调用者，`services/sync.py` 的 6 处 `emit()` 全部丢进空监听表 |
| `schemas/common.py`、`schemas/book.py::AuthorOut`、`schemas/cookie.py::CookieMaskedOut`、`ai_client.py::describe_model_chain` | 四个符号零引用（前者整文件只有 `PaginatedResponse`） |
| `services/sync.py` 的 `_exception_names` + `TRANSIENT_EXCEPTION_NAMES` 再导出 | 零调用点，只被 `test_transient_taxonomy.py` 引用；两层共用一个分类器的**不变式**改为「sync.py 里不许再出现这两个名字」+「分类必须走 `core_transient`」，比原来的同对象断言更强 |

**顺带修掉的过期文档/配置**：`.env.example` 补齐 14 个「代码在读、文档没写」的变量
（`AUTO_SYNC_MAX_PAGES`、`YUEDU_PLAYWRIGHT_CONCURRENCY`、`SYNC_TASK_*` 三项、
`HTTP(S)_PROXY` 等），删掉已退休的 `STORAGE_BACKEND`/`S3_*`/`WEBDAV_*`；`BACKEND_PORT`/
`FRONTEND_PORT` 从「写了没人读」改成 docker-compose 真正读取，并补 `NGINX_PORT`；
`docs/NovelHub-AI-Development-Context.md` 的 Storage 行改成真实方法表 + 明写「没有对象存储后端」，
并把两条新红线写进第 5 节（不许再引入 `create_all` 建表；API 令牌只接只读接口）；
`docs/README.md` 的 handoff 体积数字改成实测值。i18n 删掉 52 个「标识符在整个前端源码里
一次都不出现」的键（中英各 52 行，脚本先断言每个键恰好出现 2 次且为单行才动手）。

**另外清掉的 22 处死导入**：退休过程里写了个 AST 级审计（导入名在整份文件里只出现在自己的
import 行上），在 `backend/app`、`crawler/app`、`scheduler/app` 里抓到 22 个真·未使用导入
（`admin.py` 的 `Source`/`SourceChange`/`get_current_user`、`ai_client.py` 的 `logger`、
`services/{backup,cookie_health}.py` 的 `uuid4`、`crawler/registry.py` 的 `select`、
`plugins/{alicesw,yuedu}/login.py` 的 `asyncio` …）。全部逐一核对「只出现一次」后按原行
尾（CRLF）删掉，删完再跑 AST 解析确认文件仍合法、重扫为 0。**注意 `from __future__ import
annotations` 会被这种审计误报为未使用**，别照着删。

**验证**：后端 `925 passed`（新增 9 条令牌测试 + 2 条分类不变式测试；同时修好 20 条因依赖改名/
`patch("app.services.sync.emit")` 失效的旧测试）；`vue-tsc --noEmit` 干净、`vite build` 通过；
前端启动产物里已无 `SearchPage` chunk。

**复查后判定「不是问题」的项**（避免下次重复报）：

- `sync.py::content_image_limit()` 的 `getattr(settings, …, 512)` 兜底确实永不生效，但它是**防御性**
  写法（全仓 `core/config.py` 的读取函数都是这个风格），删掉只能消除一处重复字面量，收益低于
  改动风险 —— 保留，不再当缺陷。
- `NovelHub-AI-Development-Context.md` 「约 434 行」是**准确**的：`plugins/yuedu/__init__.py`
  实测 436 行（此前把它和别的文件搞混了）。
- `scripts/seed_super_admin.py` / `scripts/init.sh` 无引用，但都有独立作用（按名字创建/提升
  super_admin；建目录 + `docker compose up -d --build`），属手动运维入口 → 保留。
- `book_versions` 表只被 `delete` 命中：这是**持久化状态**，不属代码退休，不自动处理。
- 22 个 `.py` 带 UTF-8 BOM（`alembic/versions/0005_source_config.py`、`api/routes/categories.py`、
  `core/{error_handlers,logging}.py`、`models/{category,book_category}.py`、`repositories/` 全部、
  `schemas/{category,crawl}.py`、`services/{admin,auto_categorize,manual_login}.py`、
  `crawler/app/crawler_service.py`）：Python 3 接受带 BOM 的源码，运行时无影响；只有「自己写的
  AST/diff 脚本」会被 `ast.parse` 卡住。要清一条命令即可，但不值得在同一个提交里再脏 22 个文件。
- 任务进度条在三处各算一遍（`AdminPage.vue`、`SyncPage.vue` ×2）：收敛需要改前端状态层，
  不是顺手能做完的改动 → 仍然挂着。

**仍有效**：`X-API-Token` 只认只读书库接口，加接口要同时改 `TOKEN_ACCEPTING_ROUTES`；
自动同步的真实触发点是 `auto_sync_check`，要「每天把库里老书也检查一遍新章节」目前只能手动
`tasks.resync_all_books`（想要自动，应把它做成自动同步的一个模式，而不是无条件定时任务）。

## 48. 正文单条件漏召回与 AND 假命中（2026-10-05）

**现象**：正文搜「乳环」只有 2 条；再加正文「师妹」的 AND 条件却显示 89 条。

**只读核对**：线上 Meilisearch v1.12 默认排序的前 300 个候选中，正文连续含「乳环」的有 6 条；
使用 `matchingStrategy: all` 排序的前 300 个候选中有 293 条。联合查询返回 89 个候选，其中 86 条正文
实际同时连续含「乳环」和「师妹」。

**根因**：单条件正文查询沿用默认 CJK 排序策略，候选窗口太浅且更看重末字，Python 子串复核前就漏掉了
大量真实命中；同字段 AND 则相信了引擎的带引号短语结果，没过滤字符散落的 3 条假命中。

**改动**：多字正文候选改用 `matchingStrategy: all` 排序；命中不足 40 条时把默认排序候选并入并去重。
AND 对小型、完整的精确结果集（最多 200 条）先取回正文逐条复核并修正总数；其他结果页也严格按正文
过滤，不再把假命中伪装成精确命中。变更仅在本地，未修改 NAS 容器或 `yuedu/`。

**验证**：`backend/tests/test_search_service.py` 覆盖候选重排、低命中回退和 CJK AND 假命中；共 57 项通过。

## 49. 正文搜索停在 300 条、命中片段太短（2026-10-06）

**现象**：正文搜索最多显示 300 条；命中片段在列表里展示较少，阅读上下文不够。

**根因**：单条件正文搜索只扫描前 300 个候选，并把 `total` 设为已扫描候选中的命中数；前端据此禁用下一页，后端原有的按需扩窗实际不可达。

**改动**：正文查询按 1000 条分块扫描 Meilisearch 完整候选窗口（`maxTotalHits=10000`），再精确复核、缓存和分页；高级多条件正文查询只保留命中片段，同字段 AND 扩至最多 10000 个章节 ID。正文片段从命中后 160 字扩至 320 字，列表展示从手机 4 行 / 桌面 2 行扩至 8 行 / 4 行，并提高联合搜索的 Meilisearch 裁剪长度。前端搜索缓存版本升至 v3，避免旧短片段继续显示。

**边界与代价**：所有正文搜索路径的候选上限是 Meilisearch 的 10000 条，宽泛词扫描会明显更慢；章节元数据的多条件搜索仍保留原候选窗口。要对 116k 章节做到任意深的全库子串检索，需要另建 n-gram 索引。

**验证**：`test_search_service.py` 59 项、`test_search_api.py` 与 `test_search_cover.py` 共 9 项通过；`npm run typecheck` 和 `npm run build` 通过。新增 1250 条候选跨 1000 条分块及短期缓存回归测试。改动仅在本地，未访问或修改 NAS，也未修改 `yuedu/`。

## 50. 书源搜索改成「全部书源并发 + 流式返回」（2026-10-06）

**现象**（用户报）：「去掉搜索的数量限制，并提高获取结果的速度」。书源搜索页只能
**选一个源**、每次固定 **30 条**、**没有下一页**；想找一本书要挨个源点一遍。

**根因**：`BooksPage.vue` 的 `runSourceSearch` 写死 `page=1&limit=30` 且模板里没有任何分页
控件，后端 `GET /sources/{id}/search` 也只处理一个源。线上 20 个启用书源，全部是 yuedu。

**改动**（新增并发 fan-out，两个新接口 + 一处 UI）：

- 新增 `services/search_fanout.py`：`search_async()` 把一个关键词并发打到**每个可见且启用的
  书源**，产 `start` / 每源一条 `source`（结果或错误）/ `done` 事件。
  - 可见性判据抽成 `can_search_source()`，`routes/sources.py::_can_view_source` 改为委托它：
    单源与多源两条路径用同一份规则（admin 全可见；非 admin 只可见 `owner_id IS NULL` 或本人；
    R18 / 全年龄偏好继续过滤），**命名 id 不能绕过判据**。
  - `SEARCH_FANOUT_CONCURRENCY`(8) 只限制同时在飞的站数；每个源仍走自己的
    `concurrentRate` / 每源「同步间隔」限速（`transport._sleep_rate_limit`），所以站点看到的
    请求频率与单源搜索一致，扇出不会变相压站。
  - `SEARCH_FANOUT_SOURCE_TIMEOUT_SECONDS`(20s) 给每个源单独计时，一个死站只影响它自己。
  - 所有数据库访问串行化在一把锁后面：worker 共享请求的那一个 `AsyncSession`，asyncpg 不允许
    同一连接并发。库内「已入库」查询放在取到 semaphore **之外**，否则扇出会退化成排队等 Postgres。
  - `get_plugin()` 每次都返回**新实例**，所以多个源不会共享可变插件状态。
- 两个新接口（都放在 `/{source_id}/search` 之前，避免 `search` 被当成 source id）：
  `GET /sources/search`（聚合 JSON）与 `GET /sources/search/stream`（SSE，结果**按完成顺序**
  推送，快的源先显示）。`sources=` 可只在指定源里搜，`limit=` 每源条数（默认
  `SEARCH_FANOUT_RESULTS_PER_SOURCE`=20，上限 100）。
- 前端：`BooksPage.vue` 书源搜索页新增「全部书源 / 单个书源」切换 + 每源条数下拉
  （10/20/30/50/100）；全部书源模式按源分组、先到先画，仍在跑的源显示计数，无结果/失败的源
  收进 `<details>` 里并带失败原因；离开页面 `onBeforeUnmount` 会 abort 流。
  `api/stream.ts` 的 SSE 解析抽成 `pump()` 并新增 `streamGet()`（`EventSource` 带不了
  Authorization 头，所以仍走 fetch）。

**验证**：新增 `backend/tests/test_source_search_fanout.py` 29 项（含并发性——
4 个源各 50ms 必须远快于串行 200ms、慢源超时不拖住快源、失败源不吞掉别的源结果、
命名 id 不越权、禁用源不搜、插件构造失败不算崩、SSE 帧格式与逐源推送）；后端全量
**960 passed**；`npm run typecheck` 与 `npm run build` 通过。

**仍有效**：书源搜索结果**上限不再是 30 条**，而是「每源 N 条 × 源数」；但**单个源仍然只有
第 1 页**——一个源自己分页（第 2、3 页）仍取不到，需要给 fan-out 加「每源多页并发」才能到。
线上 20 个源时实测并发就是 20 个请求，`SEARCH_FANOUT_MAX_SOURCES` 可设上限。

## 51. 库内搜索为什么「去不掉 10000 上限」，以及正文搜索为什么慢（2026-10-06）

**结论先说**：这两件事都不是改参数能解决的，根因是**用 Meilisearch 当全文字符串索引**
（666k 章正文、94GB 索引、12GB 内存 / 2 CPU 的容器）。下面是在线实测，供下次直接引用。

**实测（只读，NAS 上 Meilisearch 1.12.8，43,630 本书 / 666,328 章）**：

| 事实 | 数值 |
|---|---|
| `books` 索引窗口 10000（只取 id） | 0.5s（热）/ 7.3s（冷） |
| `chapters` 索引窗口 10000（只取 id，**无 q、纯 filter**） | **514s / 631s**（两次） |
| `chapters` 正文 1000 条（当前正文搜索的一「块」） | **73-110s / 每个查询**（冷热都慢） |
| `chapters` 按 `book_id` 过滤后取 73 条正文 | 8.2s |
| 单个正文块的大小 | 1000 条 ≈ **20-72 MB** |
| `q=的` 的 `estimatedTotalHits` | 10000（= 引擎上限，不是真实命中数） |
| index 体积 / 内存 / CPU | **94GB**（`data.ms/indexes`）/ 12GB 限额（实测已用 10.13GB）/ 2 核 |
| 索引写入速率 | 8.2 个 task/分钟，**常年有积压** |

**根因（三条，缺一不可）**：

1. **上限是引擎的，不是我们的**。Meilisearch 的 bucket sort **按设计**在
   `pagination.maxTotalHits`（默认/线上 10000）处截断，`estimatedTotalHits` 也停在同一个数。
   把 `maxTotalHits` 调到 30000 可以下发（PATCH 返回 `taskUid`），但线上**轮询 20s 都没生效**
   ——settings 任务排在**几十万条文档索引任务**后面。且在索引长期积压的机器上，放宽上限只会
   让每个查询扫更多文档。
2. **正文搜索的耗时与查询词无关，是「按文档取正文」的固定成本**。实测 `乳环`(93.7s)、
   `铃铛`(99.7s)、`仙`(72.9s) 三个词、无论稀有还是常用，取 1000 条正文都要 70-110s，
   即 **~0.07-0.1s/文档**。所以「更精确的词会更快」是错的，慢的是把正文从盘上捞出来。
3. **索引本身已经压垮了内存**。666k 章 × 约 140KB 正文 = 94GB 索引塞在 12GB 容器里，
   再叠加常年排队的索引写入，于是连「只取 10000 个 id、不带 q」都要 8-10 分钟。

**因此：**

- `MAX_TOTAL_HITS` / `CONTENT_CANDIDATE_LIMIT` / `CONTENT_WINDOW_MAX` 这些常量**不是**瓶颈，
  调大只会更慢；第 49 节把正文窗口从 300 提到 10000，在这台机器上等于把一次正文搜索从
  ~30s 变成 **10-18 分钟**（10 块 × 73-110s），实际不可用。
- 「任意深、全库」的字符子串检索需要**另一套索引**，且正文不在 Postgres 里
  （`chapters` 表没有 `content` 列，正文只在 Storage 与 Meilisearch 各一份），所以 n-gram /
  `pg_trgm` 都要重新把 666k 章正文读一遍入库——`pg_trgm` 可用但**未安装**，且对 CJK 只对
  ≥3 字串有效（trigram 从字符切，2 字词退化成全表扫）。

**下一步的候选（按代价从低到高，尚未做）**：

1. **给正文入库加体积上限**（例如只索引每本书前 N 章，或把 `CONTENT_INDEX_LIMIT` 从 100k
   降到 20-30k），索引能瘦一半以上，是最快见效且可回滚的一步；代价是老书的中后段搜不到。
2. **正文搜索彻底不进引擎**：只索引书名/作者/章节名，正文检索改成在需要时从 Storage 读
   （NAS 是 NVMe，但 666k 文件的全扫描要自己做并发与中断控制）。
3. **把 `chapters` 索引与 `books` 索引拆到不同实例/机器**，给搜索容器更多内存（当前 2 核
   12GB 是硬伤）。
4. 真正要「无上限」：另建一套「正文 → 子串索引」（如外部 n-gram 索引或独立 PG 表 + 前缀索引），
   这是个独立项目，不适合顺手做。

**验证方式**：以上数字都来自 NAS 上的只读 curl / psql（见 `_scratch/nh_probe*.sh`）；本次未改动
线上任何配置（`maxTotalHits` 已确认仍是 10000，`nh_scale_probe` 是既有的一次性索引）。

## 52. 代理设置只覆盖了「手动登录」：其余浏览器/HTTP/curl 入口直连（2026-10-12）

**现象**：后台「代理设置」已开启（`storage/proxy_config.json` → `http://127.0.0.1:27890`），
远程手动登录能打开被墙站点，但 webJs 渲染、自动登录、JS API 登录、起点登录仍报
`ERR_CONNECTION_CLOSED` / `ConnectTimeout`，日志初判是「代理没生效」。

**根因**：把 `proxy_config` 接进请求路径的只有一部分代码——webJs 渲染（`render.py::_launch_chromium`，
launch 级 proxy）、yuedu HTTP（`transport.py`）、jsoup shim 的 curl、后端 yuedu 路由早就接上了；
漏网的是：yuedu 表单自动登录的 `new_context`、`_do_api_login` 的 `httpx.AsyncClient`、
`PlaywrightCrawler.start()`（起点/番茄抓取主路径）、起点/番茄 `auto_login` 里
`browser.new_page()` 的默认 context、以及 `js_runtime._build_login_script` 里登录 JS 自带 curl。
（任务书里 `yuedu/__init__.py:1797` 与任何版本都对不上：NAS 容器内代码与本地 HEAD 一致，
逐处按实际代码核对后，除 webJs 渲染已是 launch 级 proxy 外，其余缺陷都成立。）

**改动**（只改本地代码）：

- `app/services/proxy_config.py`：新增 `playwright_context_kwargs()`，enabled 时返回 `{"proxy": {...}}`。
- `app/crawler/plugins/yuedu/login.py`：`_execute_playwright_login` 的 `new_context` 接入；
  `_do_api_login` 的 httpx 补 `proxy=` 并统一 `trust_env=False` / `verify=False`（同 `transport.py`，
  代理的本地 CA 拦截 httpx 默认不认）。
- `app/crawler/playwright_crawler.py`、`plugins/qidian/__init__.py`、`plugins/fanqie/__init__.py`：
  浏览器 context 接入（后两者原是 `browser.new_page()` 默认 context；fanqie 与起点同款，一并修）。
- `app/crawler/plugins/yuedu/js_runtime.py`：登录 JS 的 curl 补 `-x "$DSH_HTTP_PROXY" -k`
  （与 jsoup shim `__nhCurlRaw` 同款；容器里没有 `HTTPS_PROXY`，Chromium 也不读环境变量）。

**验证**：`backend/tests/test_proxy_wiring.py` 8 条（回退改动后 6 条失败）；全量
`cd backend && python -m pytest -q` → **968 passed**。部署需重建 backend 与 crawler 两镜像
（~~两镜像共用 `backend/` 代码~~ —— 更正：**`backend/` 代码被 backend、crawler、scheduler
三个镜像共用**（`crawler/Dockerfile:34`、`scheduler/Dockerfile:24` 都 `COPY backend/`），
三个都跑同步/索引写入，改 `app/` 下的任何东西都要三个一起重建，见第 54 节）。

**注意**：`cf_clearance` 绑定出口 IP，代理开启后 Cookie 的取得（远程浏览器）与校验
（httpx / 自动登录浏览器）必须都走代理，否则同一书源必然验证码/403。

## 53. 库内搜索的数量上限真去掉了：索引期 gram + filter（2026-10-12）

**现象**：搜「的」这类常见字，结果只有 10 000 条、翻到某一页就到底；`total` 明显小于真实命中数。
第 28 节记为「未做」，第 51 节判定「改常量解决不了」。

**根因（上层的那一条）**：`pagination.maxTotalHits` 是引擎的**硬顶**——`limit=30000` 也只回
10 000（本次在本机 Meilisearch 1.10 上复现：`engine limit=30000 for '小说' -> 10000 hits`），
而元数据扫描窗口又恰好是 10 000（`METADATA_CANDIDATE_LIMIT`），两者叠在一起，
**任何查询都永远看不到第 10 000 名之后的文档**。

**做法**（第 28 节自己记的「更干净的方案」，这次只做元数据，正文不碰）：

- 新增 `app/services/search_ngrams.py`：把书名/作者/章节标题/所属书名/所属书作者按 **1-gram +
  2-gram** 展开成一个 filterable 字段（`title_grams` / `author_grams` / `book_title_grams` /
  `book_author_grams`）。查询变成普通 filter：`铃铛` → `title_grams = "铃铛"`；
  `白骨精` → `(title_grams = "白骨") AND (title_grams = "骨精")`（超集，Python 再复核连续子串）。
  单字查询用 1-gram（原来会退回窗口，等于没修）。
- **模糊（fuzzy）也必须收敛，否则等于没改到搜索框**：`BooksPage.vue` 的 `fuzzyFields` 让搜索框对
  title/author 一律发 `fuzzy`，而 fuzzy 的判定是「查询里每个字都要出现（任意顺序、可断开）」——
  字段里有 1-gram，所以「各字 1-gram 的 AND」与 `_condition_score` 的模糊门**严格等价**（不是超集），
  `铃铛` → `(title_grams = "铃") AND (title_grams = "铛")`。第一版只收了 exact，实测发现搜索框
  一点收益都没有，才补上。
- **归一化必须照抄 `_condition_score` 的两侧差异**：字段侧 `" ".join(list).lower()`（不 strip），
  查询侧 `value.strip().lower()`。合成一个函数的话，查询 `" 铃铛 "` 会去要求它自己那两个空格的
  gram，把所有真命中都过滤掉——这条有专门的单测。
- 字段缺失时**自动回退**到原来的窗口路径：回填没跑完就启用 filter 会把没回填的书**藏起来**
  （比截断更糟）。所以 `gram_index_ready()` 只在 `sync_book_grams()` **校验**过「没有任何文档缺字段」
  之后才置位，且**不在热路径上探测**（一辈子只变两次的事不值得每次搜索多一个请求）。
- 写入路径统一带 gram：`index_book` / `index_chapter` / `buffer_chapter` / `rebuild_index`。
- 天花板 `MAX_TOTAL_HITS` 10000 → **200000**，可由 `MEILI_MAX_TOTAL_HITS` 覆盖（是索引
  **设置**，应用即可生效，不需要重建）。
- 顺手修的既有 bug：`update_book_tags` / `update_chapter_tags` 用的是 `add_documents`
  （HTTP **POST = 整体替换**），一次只写 tags 会把整篇文档冲成 `{id, tags}`——`kind` 一起没，
  那本书当场从 /novels、/comics 搜索里消失，直到重启触发 `sync_book_kinds` 回填。改 `update_documents`
  （HTTP **PUT = 合并**）。
- `routes/search.py`：`advanced_search` / `search_books` 是**同步** Meilisearch 客户端，原来直接
  在 `async def` 里调用。backend 部署为 2 个 worker（NAS 侧 `--workers 2 --port 18000`，见第 55 节），
  但一次正文搜索（线上实测 105s）仍会**占死其中一个 worker 105 秒**、容量减半。改 `run_in_threadpool`。
- **前端不用改**：页数完全由后端报的 `total` 驱动（`totalPages()` / 「跳至 __ 页」的 `:max`），
  `total` 报对了页数自然就够。顺带记两条容易踩的接线事实：书库页的**搜索框**并不是走
  `GET /api/search`，而是 `loadSearch()` → `POST /search/advanced` 发**一个**条件；`GET /api/search`
  （`search_books` / `search_chapters`，直接问引擎、`total` 取 `estimatedTotalHits`）**前端没有调用**，
  它的上限这次没动。

**实测（本机 Meilisearch 1.10，33 573 本合成语料，同一份语料/引擎，只切路径）**：

搜索框那条路（`title` + **fuzzy**，即 `BooksPage.vue` 真实发的形状）：

| 查询 | 真值 | 窗口路径 total | gram 路径 total | 窗口传输行数 | gram 传输行数 | 窗口秒 | gram 秒 |
|---|---|---|---|---|---|---|---|
| `铃铛` | 3 052 | 3 052 | 3 052 | 6 145 | **3 092** | 0.12 | **0.04** |
| `白骨精`（无真命中） | 0 | 0 | 0 | 5 494 | **0** | 0.04 | **0.00** |
| `小说`（全部书名都含） | 33 573 | **10 000** | **33 573** | 10 040 | 33 613 | 0.08 | 0.32 |

精确模式（高级搜索）同形状，结论一致。

- 「传输行数」比墙钟时间更有说服力：本机索引小，看不出耗时差异；但**引擎必须递过来的文档数**
  是硬件无关的。常见词（`铃铛`）从 6 145 降到 3 092——因为引擎的逐字匹配本来会把 `铃木`/`铛…`
  一起吐出来再由 Python 剔掉，现在 filter 直接给真命中集；**无命中查询从 5 494 行降到 0 行**。
  常见查询的耗时也随之下降（0.12→0.04s），因为要搬的文档少了一半。
- `小说` 那行传输行数变多、耗时上升是**必然的**：要报出 33 573 就得拿到 33 573 行（35 个 1 000 行的
  分块，0.32s）。这不是变慢，是原来那份答案本身是错的。
- 边界（都实测过）：末页可取（offset 33 533 → 40 条）；越界一页返回 0 条且**不抛异常**；
  单字 `的` → 6 715 = 真值；**`maxTotalHits` 没生效时（NAS 现状）报 10 000 且不报错**——
  即第 51 节说的「设置任务排在几十万条索引任务后面」不会让这次改动出错，只是暂不生效。

**为什么没有放开章节侧**：第 51 节的线上数据是 666k 章 / 94GB 索引 / 12GB 容器，**只取 id 的
10 000 行窗口要 514-631s**。所以加了按索引区分的扫描预算：books 用整个天花板，
chapters 停在 10 000（是原来的 10 倍，不是全库）。gram filter 让每个分块变**选择性**的，
但本机语料证明不了 666k 章上的绝对耗时——**上线后第一件事是量一次 chapters 的 gram 查询**，
再决定 `SCAN_BUDGET_CHAPTERS` 怎么调。

**没做的**：

- **正文（content）仍然是老样子**：`CONTENT_CANDIDATE_LIMIT` = 10 000，第 51 节的
  「1 000 条正文 73-110s / 一次正文搜索十几分钟」**没有变**。正文不进 gram（每章几万个 token），
  要解决得按第 51 节的候选清单走（给正文入库加体积上限 / 正文搜索彻底不进引擎 / 拆实例）。
- 分块仍是**串行**的（`_scan_condition` 的 while 循环），没有并行化；也没有做「自适应块大小」
  （命中多时改用 10 000 行的大块）。两者都能减少请求数，但在拿到 NAS 上章节侧的真实分块成本前
  不值得动。
- 章节侧**同字段 AND**（`_conjunction_search`）窗口仍是 10 000，没有跟着放开。
- `description` / `book_description` / `tags` / `category_names` 没有 gram（长文本 token 爆炸；
  数组字段是精确枚举，走窗口足够），它们的元数据条件仍受原窗口限制。
- `sync_book_grams` 的**回填主体**（读 PG 分批 `update_documents`）只有 skip 分支有单测，没有
  在真库上跑过；`rebuild_index` 里新增的置位也没有单测（需要 DB）。

**验证**：`cd backend && python -m pytest -q` → **1020 passed**（改动前基线 1013）。
部署后 `GET /indexes/books/settings/pagination` 可以确认 `maxTotalHits` 是否已经拿到 200000；
`POST /api/search/index/grams` 是回填的手动入口（启动时会自动跑，探针说没缺就是 no-op）。

## 54. 第 53 节的 gram 上线第一天没生效：`Book.author_name` 是 property（2026-10-15）

**现象**：第 53 节部署 22 小时后，线上搜索行为**与改动前完全一样**。三个容器的代码、`maxTotalHits`
都对，但索引里几乎没有 gram 字段：

```
books    : title_grams 506   / 45 974 篇
chapters : title_grams 204   / 732 462 篇     ← 只有部署后新写入的文档有
```

**根因（我写错的 SQL）**：`Book.author_name` 是**关系上的 Python property**
（`app/models/book.py:60-63`：`author = relationship("Author", lazy="joined")` + `@property`），
不是映射列，**不能出现在 `select()` 里**。启动日志里的原文：

```
WARNING app.main:_backfill_grams:100 | Search gram backfill failed:
  Column expression, FROM clause, or other columns clause element expected,
  got <property object at 0x7efdcd868130>.
```

回填在**第一句查询**就抛错，`_backfill_grams` 只记一条 warning 就结束，**之后不再重试** →
`_gram_ready` 从未置位 → 搜索一直走老的窗口路径。**这就是"保守门控"的价值**：它让搜索在这 22 小时里
**没有出错**，只是没变好；如果当初让 filter 无条件启用，这 732k 篇文档会**全部从元数据搜索里消失**。

同时那条探测告警是**预期噪音**，不是故障：启动时 `_ensure_index` 刚下发 `filterableAttributes`，
设置任务还没生效，所以 chapters 探测报 `Attribute title_grams is not filterable`；代码把"探测不了"
一律当"缺失"（安全方向）。

**第二处（我自己引入的性能问题）**：第 53 节把元数据扫描改成了 `_SCAN_CHUNK`(1 000) 一块，而
**Meilisearch 每个请求都会把整个候选集重新排一遍序**（没有游标）——45 000 本书 = 45 次 45 000 条
的排序，而老代码刻意用"一次宽请求"。已改回大块（`METADATA_SCAN_CHUNK = 10 000`，即
第 28 节验证过的那个 ~10 MB 单请求尺寸），章节的 10 000 预算因此变成**一个请求**而不是十个。

**线上实测（2026-10-15，只读）**：

| 项 | 值 |
|---|---|
| 三个容器代码 | backend / crawler / scheduler **全为新代码** |
| `pagination.maxTotalHits` | **200000**（已生效） |
| books / chapters 文档数 | 45 974 / **732 462** |
| 已有 gram 字段 | 506 本 / 204 章（= 部署后新写入的，说明**在线写入路径正确**） |
| Meilisearch 任务队列 | enqueued 0 / processing 0，历史 446 533 条，单任务排队 ≈4 分钟 |
| 回填规模 | 46k 本书 + 732k 章；按 1 000/批 = **~740 个任务**，按 10 000/批 = **~74 个** |
| `/volume1` | 16T/17T 已用（**95%**，927 G 空闲）；内存 13/31 G；swap 5/17 G |

**章节索引的 filter 成本（同一个 q，chapters，limit=1000，都在 `book_title` 上搜）**：

| 实验 | 耗时 |
|---|---|
| A 无 filter（老路径每块） | **0.0717 s** |
| B 选择性 filter `book_id = 某本 5 376 章的书` | 0.159 s |
| C 宽 filter `kind = "novel"`（几乎全库） | 0.148 s |
| D gram filter `book_title_grams = "铃铛"` | 0.0968 s |

- **同一条 A 在部署当天量到 8.57 s**，这次 0.07 s → 差距是**冷热缓存**，不是路径差异。
  所以「章节侧很慢」不能只看单次数字。
- 第 51 节的 514-631 s 是 **`q=""` + 纯 filter**（引擎要排序全部 732k 篇）；带 `q` 时查询先收窄，
  filter 的成本被盖住。**这两组数字不能互相外推。**

**修复**（本轮改动）：

1. `sync_book_grams` 改用 `outerjoin(Author, Author.id == Book.author_id)`；章节查询用
   **`outerjoin` 而非 `join`**：book 行缺失的章节也必须拿到自己的 `title_grams`，否则它永远"缺失"、
   探针永远不过、gram 路径永远开不起来。
2. 探测改为**检查所有 gram 字段**（`title_grams NOT EXISTS OR author_grams NOT EXISTS`）：
   只有 `title_grams` 的索引能骗过单字段探测，然后让章节标题搜索把文档藏起来。
3. `GRAM_BACKFILL_BATCH = 10 000`（原沿用 `KIND_BACKFILL_BATCH = 1 000`）：740 → 74 个任务。
4. 元数据扫描改回大块（见上）。
5. **`_gram_ready` 加自愈**：`backend/` 代码被三个容器共用，只要有一个没重建，它写入的新书就没有
   gram 字段，而陈旧的"已就绪"会**静默藏掉这些书**（表现像"书不在库里"，不像 bug）。现在每
   `GRAM_READY_TTL_SECONDS`(600s) 复探一次，不通过就退回窗口路径并打 warning。

**回归测试**：`test_gram_backfill_statements_are_executable` 用假 session 走**真实代码路径**，
把语句 `compile()` 一遍 —— 把 `Author.name` 换回 `Book.author_name` 时它以**与线上一字不差的报错**
失败（`Column expression, ... got <property object at ...>`）。SQL 类错误单测盖不到，只有编译能盖。

**验证**：`cd backend && python -m pytest -q` → **1034 passed**。

**教训（三条，可复用）**：

- **ORM 的 property 不是列**：`select()` 里只能放 `Column`/`InstrumentedAttribute`；
  实例上能读的属性（`book.author_name`）在查询里必须换成 join。这类错误在**启动后台任务**里
  只表现为一条 warning —— 必须让"回填/迁移失败"比"搜索变慢"更容易被看见。
- **"每个请求重排整个候选集"是分块扫描的隐藏代价**：分块只在"每行都很大"（正文）时才划算。
- **一次性的迁移任务必须有可观测的完成信号**：第 53 节在 skip 分支没有日志，导致"回填完成"和
  "从未运行"在日志里长得一样；这次靠直接探测索引才定位到。

## 55. 同步任务超时与索引写入队列被堵：孤儿文档 + 全库重写（2026-10-15）

**用户报告**：「同步任务里面有超时，因为连接时间太长」。**结论：与第 53/54 节的改动无关**，是站点侧；
但顺着查出一个**更严重的既有问题**（索引写入队列被一次注定无效的全库重写堵住），已解除并根治。

**超时的根因（站点侧，非本项目可控）**：

```
WARNING Configured proxy http://127.0.0.1:27890 request failed for
        https://www.wn09.shop/photos-view-id-34609774.html (ConnectTimeout); retrying direct
```

| 实测（从 NAS 宿主） | 结果 |
|---|---|
| 直连 `wn09.shop` ×2 | **10 s 超时、http=000、失败** |
| 走代理 `wn09.shop` ×2 | total **5.79 s / 5.55 s**、http=200（慢但通） |
| 代理自身（走它访问 google ×3） | connect 0.0002 s / total 0.18 s / **204** |
| `YUEDU_HTTP_CONNECT_TIMEOUT` | 默认 **5.0 s** < 该站走代理需要的 5.8 s → 必然 ConnectTimeout |

- **历史基线**：近 30 天**没有任何任务**的 error 含 `timeout`（一直被"回退直连"兜住）；最近一次任务
  失败是 **10-13**，10-14、10-15 **零失败**。24 小时内 `_Timeout` 只有 8 条，全是 ConnectTimeout，
  且只指向这一个站点。**不是回归，是一直如此。**
- 想让它同步：把 `YUEDU_HTTP_CONNECT_TIMEOUT` 调大（例如 12），或放弃该源。

**真正的严重问题：`sync_book_kinds` 每次启动都重写全库 718k 章，而且注定无效**

- 索引里有 **3 427 个孤儿文档**：chapters 索引中 `kind NOT EXISTS` 的文档，拿 id 回 Postgres 查
  **0 rows**（PG 里已删除，索引里没删）。回填只能从 PG 取数据 → **永远修不好它们** →
  `kind NOT EXISTS` 探测**每次启动都命中** → 每次启动重来一遍全库重写。
- 更糟的是它**每次启动被下发两次**（日志里 "Backfilled search kind" 出现两遍；队列里
  `docs/task=1000 × 1435 = 718k × 2`）。
- 再叠加第 54 节的 gram 回填（732k 章）→ Meilisearch 写入队列被两轮全量重写堵死。
  **实测**：单个批次从 10:11:47 开始 **19 分钟没结束**、最后一个成功任务也停在 10:11:47；
  `enqueued 55 / processing 1580`；Meilisearch **10.92 → 11.03 GiB / 12 GiB**；
  宿主 **load 9.42、iowait 27-33%、idle 5-13%**；涉及 **2 870 656 个文档重写**（≈ 全库的 4 倍）。

**为什么章节的 gram 回填是灾难而 books 不是**：Meilisearch 每次更新都会**重新分词整个文档**，
而 chapter 文档带最多 `CONTENT_INDEX_LIMIT`(100 000) 字的正文 → 给 732k 章加字段等于近乎重刷整个
94 GB 索引。books 没有正文，所以便宜。

**处置（已执行）**：只取消 chapters 索引里 `receivedDocuments >= 1000` 的批量任务
（**保留** books 的 gram 任务和爬虫 1 文档/条的实时写入），共 **1 578 个任务被取消**
（`POST /tasks/cancel?uids=...`；注意 **v1.10 只接受查询参数**，JSON body 会回
`missing_task_filters`；取消**正在处理**的批次要等它自己结束，FIFO）。结果：

| 指标 | 处置前 | 处置后 |
|---|---|---|
| `processing` | 1580 | **2** |
| `canceled` | 0 | **1578** |
| `books.title_grams` | 536 | **45 983（全部）** |
| 宿主 load | 9.42 | **6.00** |

**代码修复（三处，第 54 节风格的根因修复）**：

1. `missing_document_ids(index, filter)`：把"探测到缺失"从**决定全库重写**改成**收集真正缺的 id**。
2. `sync_book_kinds` 启动路径改为「只补探测到的 id + **删除孤儿**」：孤儿永远补不上，删掉它才是
   让探测最终能报"完整"的唯一办法（它同时也是一个用户点不开的搜索结果）。章节的 kind 查询
   改用 `outerjoin`，让"章节在、书没了"的情况也能拿到 kind。
3. `sync_book_grams` **默认只回填 books**；chapters 需显式开
   `MEILI_GRAM_BACKFILL_CHAPTERS=true`。未启用的索引**绝不置位 ready**（否则搜索会拿它没有的字段
   去 filter，返回空）。verify 阶段先 `purge_orphan_documents` 再判就绪 —— 否则孤儿会让 gram 门
   永远过不去，和第 2 点的 kind 探测是同一个坑。

**回归测试**：`missing_document_ids` 分页；启动修复**只写探测到的文档**（断言写入的 id 恰好是
报上来的两个，且没有库遍历）；孤儿被删除而不是重写；chapters 默认不参与 gram 回填且不被标就绪。

**部署注意**：**先部署这次修复，再重启 backend**。当前线上代码的 gram 回填默认包含 chapters，
此时重启会再排 732k 章的重写。部署后重启，`sync_book_grams` 会看到 books 已完整 → 直接置位 →
**books 的 gram 路径生效**（搜索框的书名/作者搜索从此全库），chapters 保持窗口路径。
`sync_book_kinds` 则只删那 3 427 个孤儿，不再重写全库。

**验证**：`cd backend && python -m pytest -q` → **1039 passed**。

---

## 56. 「爱丽丝书屋的书正文内容是错的」：同名书共用一个目录 + AI 只存得下一套供应商（2026-10-18）

**现象 A（正文不对）**：从书源抓回来的书打开就发现正文不对。线上实测三本：
《丝袜高跟良家熟妇沉沦记》第 1-7 章正文是一张广告图 + 图说，
《妈妈、岳母、媳妇我们过着神仙般的日子》全 8 章是 4 张别的书的封面图，
《好色人妻》第 1 章正文的 H1 是「亚洲尺码和欧洲尺码专线的区别」。

**根因（两个，都在代码里）**：

1. **章节文件按「作者 / 书名 / 章节号」定位，不唯一**。`BookStorage.book_dir(author, title)` 只有
   两级，而书名会撞车：线上《好色人妻》有 **4 本**（爱丽丝书屋 / BB成人小说 / 一夜春宵 / 要撸小说，
   作者都是燃烧一切），四种书的 `chapters.content_path` 全都指向
   `storage/books/燃烧一切/好色人妻/00000N.md`。谁的同步后跑谁覆盖谁 —— 用 DB 里的 `hash`
   和磁盘上的 sha256 一比就能看到：000003-000013 是 BB 那本的，000001/000002 又是第三本的，
   总之**没有一本的正文是自己的**。
2. **"看起来健康"的坏正文永远不会被重抓**。`_chapter_has_real_content` 只判空、反爬页、
   裸图片 URL；图片型的垃圾正文（推荐位/广告图）会被当成合法漫画章节留下，
   而增量同步对已存在的章节直接跳过；`resync_book` 也是增量，没有"整本重下"的口子。
   同理，被别的书覆盖过的文件，只要不是空，旧逻辑看不出来。

（另外，症状的另一半来自旧版本解析：站点返回替代页时会把推荐位的封面图当正文存下来。
现在的通用解析优先取正文容器，这一半在当前代码里已经不复现 —— 但它存下去的东西还在库里。）

**改动**：

- `backend/app/services/storage.py`：新增 `BookRef(book_id, source_id, source_book_id)`。
  `book_dir()/write_chapter()/write_metadata()` 收 `ref`：目录空着、或已属于这本书（认
  `metadata.json` 的 `book_id`，老文件按 `source_id`+`source_book_id` 认）就用原目录，
  否则写 `books/<作者>/<书名>~<book_id 前 8 位>/`。**没撞车的书目录不变**，历史
  `content_path` 是绝对路径，照常能读，不需要迁移。`write_metadata` 现在也写 `book_id`。
- 新增 `BookStorage.chapter_digest()`：按**文本**（不是字节）重算 sha256 —— 与
  `write_chapter` 当时算的一致，Windows 的 CRLF 也不会误判。
- `backend/app/services/sync.py`：`_chapter_file_is_ours()` 用 `Chapter.hash` 比对磁盘内容，
  对不上就是别的书覆盖过 → `_chapter_has_real_content` 返回 False → 重抓；
  `sync_book(..., refetch_content=False)` / `resync_book(book_id, refetch_content=False)`
  新增整本重下（`_reconcile_chapter_ids` 里把所有章节判为陈旧）。
- `backend/app/api/routes/books.py`：`POST /api/books/{id}/sync?refetch_content=true`。
  书籍详情页新增「重新抓取正文」，用于修已经存坏的正文。
- `manual_import.py` 也带上了 ref（导入两本同名书同样会互相覆盖）。
- 这种"被别的书覆盖"的章节是**静默重抓**的，所以同步结果多了一个 `repaired_chapters`
  计数，书籍详情页同步后会提示「其中 N 章的正文原本属于同名的另一本书…」。

**现象 B（AI 只能配一套供应商）**：设置 → AI 只有一份 provider / Key / 模型，换家就得重填。

**改动**：`app_settings.ai_providers`（JSON 列表，Key 逐条 `enc:` 加密）+ `ai_active_profile`；
`ai_config.py` 里 `AIProviderProfile` / `parse_profiles` / `_merge_profiles`，
`resolve_ai_config` 有列表时以列表为准、没有时仍旧用 `ai_provider` 等单套键（环境变量兜底不变）；
`PUT /api/admin/ai` 接受 `profiles`（整表替换）+ `active_profile_id`，**带了 profiles 时提交的
单套字段会合并进生效的那条**（老前端缓存不至于写进被忽略的键）。前端 `adminAI.ts` 持有草稿列表，
`AiPanel.vue` 加供应商列表（切换 / 复制 / 删除 / 清除 Key），i18n 中英各一套。

**验证**：`cd backend && python -m pytest -q` → **1070 passed**（新增
`test_storage_book_dirs.py`：真事故的四本《好色人妻》复现、覆盖检测、`refetch_content`、
`repaired_chapters` 计数；`test_ai_provider_profiles.py`：多供应商读写、掩码保 Key、
老前端字段合并、升级不丢 Key、Key 不回显；`test_ai_api.py` 走路由再钉一遍 profiles；
`test_proxy_config_storage.py` 见第 57 节）。前端 `npm run typecheck && npm run build` 通过。

**给线上用（重要）**：这个坑的规模比看到的几本大得多 —— 线上实测
**1 435 个目录被 3 304 本书共用，涉及 270 208 章**（全库 46 436 本书 / 718 221 章）。
部署后：

- **已存坏的正文不会自动变好**：撞过车的章节只要 hash 对不上，下次同步（含定时同步）会
  自动重抓，**量大且会持续一阵子**（每本书按 1.2s 的站点间隔慢慢补，别指望一次同步就完事）；
- 只想先修手上要看的那几本：用书籍详情页的「重新抓取正文」（`refetch_content=true`），
  其余交给同步自己慢慢修；
- 这些书里"由旧版本写坏、但 hash 是对的"（广告/推荐位正文）**不会**被自动判出来，
  只能靠「重新抓取正文」。遇到就点它。

**在本机复现这类书源问题**：`HTTPS_PROXY=http://127.0.0.1:10808`（本机是 fake-ip DNS，
插件直连不通；系统代理只对 httpx 的 trust_env 生效，JS 侧的 `java.ajax` 走 curl +
`DSH_HTTP_PROXY`），并且要 `YUEDU_HTTP_CONNECT_TIMEOUT=30` —— alicesw 建连要 6~8 秒，
默认 5 秒必然 ConnectTimeout，很容易被误判成"站点挂了"。yckceo.com 在系统代理白名单里，
抓书源 JSON 反而要 `trust_env=False`。

---

## 57. 「代理配了、浏览器能翻墙，但同步却说访问不到站点」：代理配置写在容器层，重启就没了（2026-10-18）

**现象**：排查第 56 节时实测线上 crawler 容器里 `curl https://www.alicesw.com/...` 直接
`http=000`（连不上），而 `/app/proxy_config.json` 根本不存在 —— 用户明明在「设置 → 代理」里
把 NovelHub 指向了 metacube 的代理端口。爱丽丝书屋这类站点在 NAS 上**没有直连路由**，
代理没了就等于整个书源全失败。

**根因**：`proxy_config._config_path()` 写的是 `Path(settings.STORAGE_PATH).parent /
"proxy_config.json"`。`STORAGE_PATH` 是 `/app/storage`（**挂载卷**，backend/crawler 共用），
而它的 parent `/app` 是**镜像自己的可写层**：容器一被重新创建（compose 重建、升级镜像、
甚至某些重启方式），这个文件就没了，内存里的默认值又是从 `HTTPS_PROXY` 环境变量读的
（线上没设），于是静默回到"直连"。

**改动**：`backend/app/services/proxy_config.py`
- `_config_path()` 改为 `Path(settings.STORAGE_PATH) / "proxy_config.json"`
  （即 `/app/storage/proxy_config.json`，跟着挂载卷走）；
- `_read_file_config()` 仍会读旧路径 `/app/proxy_config.json`（只读、不写），
  老装机的设置不用重新填；新路径优先。

**验证**：`backend/tests/test_proxy_config_storage.py`（保存后落在 storage 卷里、进程内清空后
仍能从磁盘读回、旧路径仍可读）。

**提醒**：部署后如果"设置 → 代理"里还是空的，先点一次保存让它落到新路径，之后重启就不会丢了。

---

## 58. 更多「正文不对」的三种成因：猜出来的目录、只有导航/广告的正文、切换书源点了没反应（2026-10-18）

第 56/57 节之后用户又报了 7 本书、3 类现象。逐本查线上库，是**三个独立成因**（不是同一个 bug），
都已在本地区分修复：

### A. 「章节名是一串搜索词 / 别的书名」：目录是猜出来的，猜到了推荐位（要撸小说、Icu）

线上实测：**12 本书 / 379 章**是这种"把别的书当章节"的垃圾目录 —— 要撸小说的
《致最终残留之物》《妈妈似乎被寄生了》《好色人妻》（11 本 / 242 章，URL 形如
`/books/<别的书 id>/`，章节名是「致最终残留之物完整版哪里看」「…by葬之镜百度网盘」
「妈妈是寄生兽漫画」，正文就是那张广告图）和 Icu 的《当我穿越变成宝可梦豪力后（宝可梦世界）》
（137 章，URL 是 `https://…/xs_ls/<别的书 id>`，全是**其他书的详情页**，所以"每章内容都重复"
且"章节名也不对"）。

根因：这两个书源都声明了 `ruleToc.chapterList`（`ul#ul_all_chapters > li` / `id.myList@li@a`），
但线上页面那一段匹配不到（要撸小说的书页对普通 HTTP 直接 403，Icu 的书页结构也变了），
于是走到**通用链接扫描**；扫描唯一的标准是「像章节的 URL」，而书页上的「热搜词 / 最近更新」
区块里全是**别的书**的链接 —— 正好都长得像章节（`/books/<id>/` 有两段路径；
御宅屋那种 `/read/65333.html` 与本书 `/read/65332.html` 形状完全一样）。

改动（都在插件里，没有为单个站点写死）：
- `selectors.py` 新增 `CHAPTER_TITLE_RE`（第12章 / （03） / 12. / 楔子 / 番外 / Chapter 3 …）；
- `urls.py` 新增 `_id_segments()` / `_toc_entry_matches_book_id()`：猜出来的链接必须**延伸本书
  URL**（`/book/54294` → `/book/54294/217367.html`）或**复用本书的 id 数字**
  （`/read/65332.html` → `/read/65332/6972399.html`）；光是"形状一样"不算；
- `parsing.py::_parse_book_generic` → 新增 `_filter_guessed_chapter_links()`：
  **书源声明了 `chapterList`**（说明它告诉过我们章节长什么样，只是规则失效了）时，只保留
  "与本书有关的 URL" 或"标题像章节"的链接；一个都不剩就返回 0 章 —— 让同步明确报
  「这本书解析不出目录」，而不是塞进一堆别的书。没声明 `chapterList` 的书源保持原样
  （论坛类书源本来就把每层楼放在无关 URL 上，通用扫描就是它的正式解析器）。

### B. 「正文是广告图 / 搜索图标 / 上一章下一章」：页面没带正文，旧逻辑把它当正文存了（御宅屋）

御宅屋的《催眠系统》第 1 章、《绿情仙路》第 2 章正文是一张 `<img alt="搜索">`
（`/css/h_search.png`，站点自己的搜索图标）；而 `#nr1` 在那种页面里只有
「投推荐票 上一章 ← … 章节目录 → 下一章 加入书签」这一行导航。

改动：
- 插件 `chapter.py` 新增 `_content_is_chapter_chrome()`：抽出来的正文**短于 120 字且含两个以上**
  导航短语（上一章/下一章/目录/加入书签/投推荐票…）→ 直接报错
  「Chapter page returned only navigation/ads, not the chapter text」，
  同步按章节失败处理并保留重试机会，不再把导航存成正文；
- `_NOISE_IMAGE_RE` 补上 `search|menu|header|footer|/css/|btn_`（站点 UI 素材不算章节图片）；
- `sync.py`：`_stale_chapter_reason(book_has_prose=…)` —— **纯图片章节在"有正文的书"里
  判为陈旧（`image-only`）**，重新抓；整本都是图片的漫画书仍然保留（这是合法图集）。
  命中 repair 的章节和"被别的书覆盖"一起计入 `repaired_chapters`，同步完会提示。

### C. 「切换书源点了没反应」（网页）

`BookDetailPage.vue` 只在 `onMounted` 里读 `route.params.id`，而"切换书源"是
`router.push('/books/<另一个 id>')` —— 同一个路由 `/books/:id` 会**复用组件**，
`onMounted` 不再执行，页面就停在原来那本书上（地址栏变了而已）。
现在把加载逻辑提成 `loadBook(id)`，用 `watch(() => route.params.id, …, {immediate:true})`
驱动，并在切换时清空上一本的章节/书源/书签等状态；点自己那一条不跳转。

**验证**：`cd backend && python -m pytest -q` → **1077 passed**（新增
`test_generic_toc_ignores_other_books_pages` / `…_reports_no_chapters_when_every_link_is_another_book` /
`…_drops_other_books_of_the_same_shape` / `…_keeps_chapter_titled_links_without_a_book_relation` /
`test_chapter_navigation_only_pages_are_not_content` /
`…_image_only_chapter_is_junk_only_in_a_book_that_has_prose` /
`…_reconcile_repairs_image_only_chapters_of_a_prose_book`）。
另外用**线上真实页面**（local 代理抓的 yswhub / yaoluku HTML）跑过新守卫：
yaoluku 的 `/books/<id>/` 列表页 → 0 章；yswhub 书页 → 0 章（原来会出 6 本别的书）；
yswhub 第 1 章 → 正文 0 字节（原来会是那张搜索图标）。前端 `npm run typecheck && npm run build` 通过。

**给线上用**：
1. 部署后先修 A 类的 12 本：**书籍详情页「重新抓取正文」**（`refetch_content=true`）——
   注意 Icu 的域名 `ztopaq7zrz.hq555.icu:1678` 从本机/NAS 都连不上（source 注释里也写了会换域名），
   连不上时这本书会报"同步失败"，换域名更新书源后再重试；
2. B 类的书（御宅屋等）在下次同步时会自动重抓那些纯图片章节，抓不到就明确报
   「只有导航/广告」，不会再存一张搜索图标；
3. C 只需要重新部署前端（浏览器强刷一次）。

---

## 59. 「重建索引半天没好、磁盘一直大量读写」：每日全量 tar 备份 + 索引每本书一个任务（2026-10-18）

**现象**：网页点了「重建索引」，半天过去还在大量磁盘读写，搜索也没变快。

**线上实测（2026-10-18 12:20 前后）**：

| 观测 | 值 |
|---|---|
| Meilisearch 排队任务 | **54 629**（books 46 447 + chapters 7 527） |
| 上一个完成的章节批次 | **8 007 章耗时 5 小时 10 分**（10-17 23:14Z → 10-18 04:24Z） |
| 正在跑的批次 | 652 个"单文档 books"任务，12:24 开始；抽两次 2 分钟窗口**完成 0 个** |
| 重建请求本身 | nginx `POST /api/search/index/rebuild` → **HTTP 499**（01:47 客户端就断了） |
| 备份容器 | 01:28 起 `tar -I zstd` 打包整个 storage，**11 小时**才写到 253 GiB / 上次全量 257 GiB，且最近一分钟只长 6 MB |
| 数据库备份 | **0 字节**：`pg_dump: connection ... 127.0.0.1, port 15432 failed: Connection refused` |
| 磁盘 | pool1 89% 满（剩 1.9 T），daily 7 份 × 250 GiB + weekly 60 天 |

**根因（三个，都在备份/索引的形状上，不是站点或数据问题）**：

1. **每天一次全量 `tar -I zstd` 打包 250 GiB**：在这个 4 核 NAS 上要跑 **15~19 小时**
   （10-16 那次 20:07 → 次日 15:20），把磁盘占满 —— 同一时间 Meilisearch 索引一批 8 007 章
   要 5 小时，就是因为抢不到 IO。而且 7 天 × 250 GiB 的压缩包把盘吃掉了 1.8 T。
2. **备份容器一启动就先备份**：`while true; do ... sleep 86400` 的写法让**每次重启/redeploy
   都立刻开始一轮全量**。这次是 01:27 重启 → 01:28 开始 tar，正好和索引重建撞在一起。
3. **`pg_dump` 在 Postgres 就绪前执行**：备份容器和 postgres 同时启动，连接被拒后脚本
   不检查、继续往下走，留下一个 **0 字节的 dump**（而且要到 24 小时后才会重试）——
   也就是说当天实际只有 storage 备份、没有数据库备份。

4. （索引侧）`rebuild_index` 用 `index_book()` 逐本提交：**每本书一个 Meilisearch 任务**，
   46 176 个单文档任务，每个都是一次 LMDB 写事务；加上重建挂在 HTTP 请求里同步跑，
   客户端 30 秒超时后 nginx 记 499、后端继续跑，用户既看不到进度也没法取消。

**改动**：

- **新增 `scripts/backup.sh`**（`docker-compose.yml` 的 backup 服务改为挂载并执行它）：
  - 数据库：`pg_dump` 写到 `*.part`，**成功且非空**才改名成正式备份；写 `pg_isready` 等待
    循环（`BACKUP_WAIT_SECONDS`，等不到就跳过这一轮并记日志，不会再留空文件）；
  - 正文：**硬链接快照** `data/backup/storage/daily/<时间>/` —— 用 `cp -al` 从上一份快照
    硬链接（瞬间、不占空间），只复制「上次之后改动过的文件」，再扫掉已删除的文件；
    每份快照都像一棵完整目录树，恢复就是拷目录。**一份 + 增量**，每天分钟级；
    `--remove-destination` 是必须的（普通 `cp` 会截断共享 inode，把上一份快照写坏）；
    **绝不**硬链接 live 目录（crawler 会原地改写章节文件，共享 inode 会连快照一起改）；
  - 重启不再立刻备份：`BACKUP_INTERVAL_SECONDS` 从 `last_cycle` 续算；
  - `BACKUP_STORAGE=0` = 只备份数据库（完全不要正文快照）；
  - 保留策略按数量（日 7 / 周 4），周快照也是硬链接，几乎不占空间。
- `backend/app/services/search_index.py`：`rebuild_index` 的 books 也**批量提交**
  （`BOOK_BUFFER_SIZE = 500`），46 176 个任务 → ~93 个。

**验证**：脚本**在 NAS 上真实的 `postgres:17` 镜像里**跑过（`docker run --rm`，只挂 `/tmp`
临时目录，跑完即删）：`sh -n` 通过；第一轮全量 → 第二轮只搬改动（1 改 1 增 1 删，内容正确、
被删文件只在旧快照里、共享文件 inode/link 数正确、改动文件拿到新 inode）；`BACKUP_STORAGE=0`
不建快照；重启后只等待不立刻备份。后端 `cd backend && python -m pytest -q` → **1078 passed**
（新增 `test_rebuild_index_sends_books_in_one_batch_not_one_task_each`）。

**线上怎么换**（NAS 的 compose 是改过的：host 网络 + `PGPORT=15432`，和仓库默认不同）：

```yaml
  backup:
    image: postgres:17
    container_name: novelhub-backup
    restart: always
    network_mode: host          # NAS 上原本就是这样
    environment:
      PGHOST: 127.0.0.1
      PGPORT: 15432
      PGUSER: novelhub
      PGPASSWORD: <同 postgres>
      PGDATABASE: novelhub
      TZ: Asia/Shanghai
      BACKUP_STORAGE: "0"        # 先用 0 让机器安静；夜里再改回 1 跑第一份全量
    volumes:
      - ./data/backup:/backup
      - ./storage:/app/storage:ro
      - ./scripts/backup.sh:/usr/local/bin/novelhub-backup.sh:ro
    entrypoint: ["sh", "/usr/local/bin/novelhub-backup.sh"]
```

```bash
docker compose up -d --force-recreate backup   # 只重建备份容器
docker logs -f novelhub-backup                 # 看 "[backup ...] database dump ok"
```

**别忘了**：确认新的 `db_*.dump` 不是 0 字节之后，再把旧的 `data/backup/daily/storage_*.tar.zst`
和 `weekly/` 里的 tar 删掉（约 1.8 T）；`BACKUP_STORAGE=1` 的**第一份快照是真全量拷贝**
（老 tar 不能当种子，硬链接不跨文件系统），约 1~2 小时，放夜里跑，之后每天都是增量。
另外队列里那 5.4 万个「重建任务」不会因为重启消失（Meilisearch 的队列落盘），
要么等它排空，要么按 uid 分批 `POST /tasks/cancel` 取消 —— 备份不再抢 IO 后吞吐会快很多。

---

## 60. 「点重建索引后不知道进度」：重建改成后台任务 + 进度条（2026-10-18）

**现象**：设置 → 搜索索引里点「重建索引」，页面只能干等；等不到结果（网关 30 秒超时、或关掉页面）
就完全看不到"跑到哪了、还要多久、成没成"。线上点过一次之后，后台其实还在跑（499 了也照跑）。

**根因（三个设计问题，都在"重建"这件事上）**：

1. `rebuild_index()` 挂在 **HTTP 请求里同步跑**：它要读 46 436 本书 + 718 221 个章节文件、
   往引擎推 ~76 万份文档，NAS 上是小时级；网关 30 秒就断开（nginx 记 `499`），后端继续跑，
   于是"点了没反应、过很久也不知道好没好"。
2. **没有进度状态**：只在最后返回 `{"books": n, "chapters": n}`，中途毫无信息。
3. backend 线上是 **`--workers 2`**：请求会落到不同进程，**内存里的进度变量两边看不到**
   （所以要落盘或落库）。

**改动**：

- `backend/app/services/search_index.py`
  - 进度状态落盘到 `storage/.search-rebuild.json`：`phase`（starting/books/chapters/done/
    failed/cancelled/stale）、书籍/章节/文档三条计数、`percent`、`message`、`error`、
    `started_at`/`updated_at`/`finished_at`、`cancel_requested`，外加 **`heartbeat`** ——
    心跳超过 180 秒说明进程死了（容器重启），`read_rebuild_progress()` 会翻成
    `phase=stale`，UI 不会永远转圈。
  - `rebuild_index(progress=…, should_stop=…)`：每写满一批就上报（`BOOK_BUFFER_SIZE` 500 本 /
    `CHAPTER_BUFFER_SIZE` 100 章），每批开头检查一次取消标记（**不是**每章一次，718k 次文件读
    太贵）；被取消时抛 `RebuildCancelled`。
  - `start_rebuild()` / `cancel_rebuild()` / `_run_rebuild_background()` /
    `rebuild_progress_callback()`（写盘节流 1 秒，`phase` 变化强制写）。已有一个在跑时
    再点只会拿到同一个进度，**不会并发跑两份**（两份会把对方的索引删掉）。
  - 先 `count(books)` / `count(chapters)` 拿到总数，进度条开局就有分母。
- `backend/app/api/routes/search.py`：`POST /api/search/index/rebuild` 默认**后台启动**
  （立刻返回 `{status, progress}`，`?wait=true` 保留旧的同步行为给脚本/冒烟测试）、
  新增 `GET /api/search/index/rebuild/status`、`POST /api/search/index/rebuild/cancel`。
- `frontend/src/pages/AdminPage.vue`：设置 →「搜索索引」加**进度条**（阶段、百分比、
  书籍/章节/文档计数、已用时间、预计剩余）+「取消重建」按钮；2 秒轮询，**进页面就读一次
  状态**（关掉页面再回来照样能看到），完成后自动刷新上面的书籍/章节统计。

**验证**：`cd backend && python -m pytest -q` → **1087 passed**；新增
`test_search_rebuild_api.py`（4 个：立刻返回/状态接口/`?wait=true`/取消透传）、
`test_rebuild_progress_round_trips_and_detects_a_dead_rebuild`、
`test_start_rebuild_refuses_a_second_concurrent_run`、
`test_background_rebuild_publishes_done` / `…_publishes_failure`、
`test_content_index_limit_defaults_to_20k_and_is_configurable`；前端
`npm run typecheck && npm run build` 通过。

**同一次里把「入库正文上限」从 10 万字降到 2 万字**（否则进度条只会停在个位数）：

- 实测（线上，2026-10-18）：`data.ms/indexes` 只有 15 G、磁盘读 **0 MB/s**、CPU **100%** ——
  重建不是 IO 瓶颈，是引擎在给 CJK 正文分词；**100 章一批要 43~90 分钟**，
  上一批 `duration=PT2598`（43 分钟）。相当于 **~26 秒/章**。
- 原因：库里 **11 627 个章节文件 ≥ 90 KB**（最大 **1.38 MB**，是个整本 TXT 被当成一章导入的），
  旧上限 10 万字 → 单章文档 10 万字。7 182 批 × 43 分钟 ≈ 按"月/年"计。
- 改动：`search.py::CONTENT_INDEX_LIMIT` 默认 **20 000**，新增
  `SearchIndexMixin.content_index_limit()`（读 `MEILI_CONTENT_INDEX_LIMIT`，0/非法值用默认），
  `rebuild_index` / `sync.py`（两处）/ `manual_import.py` 三处写索引统一走它。
  **正文全文仍在 storage 里**，只是"索引副本"变短；正文搜索的候选窗口每查询重新打分，
  前 2 万字已覆盖绝大多数命中。
- 想恢复更深的正文搜索：`.env` 设 `MEILI_CONTENT_INDEX_LIMIT=100000` 再重建（会重新变慢）。

**给线上用**：部署 backend + frontend 后，**当前正在跑的那次重建会随容器重启中断**
（旧代码没有进度状态，也不会有记录），索引会停在已写入的样子 —— 重新点一次「重建索引」即可，
这次会看到进度条。进度条统计的是"已经提交给 Meilisearch 的文档量"，引擎消化完才真正可搜，
所以重建期间搜索可能只覆盖部分章节（UI 里也写了这句）。

---

## 61. 同步（sync）热路径优化：每章少读一次、惰性整本扫描、批量提交（2026-10-18）

线上是 46 436 本书 / 718 221 章，全站同步的**本地开销**（不算法），主要来自下面三处。
三条都改完，`cd backend && python -m pytest -q` → **1094 passed**（新增 6 个测试）。

1. **每个章节文件被读两次 → 一次**
   `_stale_chapter_reason()` 先 `read_chapter()`，然后 `_chapter_file_is_ours()` 又
   `chapter_digest()` **把同一个文件再读一遍**算 sha256。现在把已经读到的正文直接传进去
   （`_chapter_file_is_ours(chapter, content=...)`，走新的 `storage.text_digest()`，
   与 `write_chapter` 记在 `Chapter.hash` 上的算法完全一致）。全站同步因此少读 **71 万次**
   文件 —— 部署机是机械盘池，这是实打实的 IO。
2. **"这本书有没有正文"的整本扫描改成惰性 + 记忆化**
   以前每次同步开头就 `any(_chapter_body_has_prose(ch) for ch in ...)`：`any()` 只对
   **正文书**短路（第一个有正文就停），**漫画书要把整本读完**才知道"没有正文"。
   现在 `book_has_prose` 可以是可调用对象（`_resolve_book_has_prose`），只在真的遇到
   `image-only` 章节时才计算，且一本书最多算一次。正文书 → 0 次扫描。
3. **章节行从"每章一次 commit"改成"每 `SYNC_CHAPTER_COMMIT_BATCH`（默认 25）章一次"**
   commit 就是一次 WAL fsync，3 000 章的书以前要 3 000 次。现在：写满一批提交一次，
   循环结束再补一次（`finally`）。**顺序仍保证**：先 `commit` 再 `buffer_chapter`，
   所以索引里不会出现数据库没有的章节（`_flush_chapter_writes` 把待入队文档攒在
   `pending_index_docs` 里，提交成功后才推给 Meilisearch —— 顺带把"每章一次
   `to_thread`"也变成"每批一次"）。
   失败语义：提交失败 → 原样抛给调用方回滚，并按 `pending_chapter_writes` 如实扣减
   `created_chapters`（报告不虚报），这些章节的**文件已经在盘上**，下次同步重新抓行即可；
   崩溃最多丢一批（默认 25 章）。
   附带修掉一个旧毛病：`buffer_chapter` 以前在 `commit` **之后**抛错会落进章节失败分支，
   把**已保存**的章节报成 failed；现在只记一条 warning，索引下次同步补上。
4. 测试：`test_reconcile_does_not_scan_for_prose_when_every_chapter_has_text`、
   `…_computes_the_prose_verdict_once_when_one_chapter_is_image_only`、
   `test_reconcile_reads_each_chapter_file_once`、
   `test_flush_chapter_writes_commits_before_indexing`、
   `…_survives_an_indexing_failure`、`…_propagates_a_failed_commit`、
   `test_sync_book_commits_chapter_rows_in_batches`；
   原有的 `test_sync_book_continues_after_database_error` 用
   `SYNC_CHAPTER_COMMIT_BATCH=1` 保留"单章失败不影响整本"的原语义。

**还没做（评估过，等决定）**：
- **章节内图片是串行下载的**（`_process_content_images` 一个个 `await fetcher`，
  注释里写明是为了让进度条有东西动）。漫画单章几百张图时这是主要耗时，改成 3~4 并发
  （保留 `image_progress_cb`）能把漫画章节提速数倍；代价是上游压力与进度语义变化。
- **`checkpoint_cb` 每章一次 `db.refresh(task)`**（`crawl_runner._wait_if_paused`，
  一次 SELECT + `db_lock`）：限流到 ~1 秒一次，暂停/取消最多晚 1 秒生效。
- 每次同步仍会读该书写过的每一章做健康检查（§56/§58 的修复手段）。想彻底免掉需要
  给 `chapters` 加一个"已验证"标记列 + 迁移；单章成本已经降到 1 次读，暂不做。

上面那两条（图片并发、checkpoint 限流）**已在 `b8caf76` 里做完**：
`SYNC_IMAGE_CONCURRENCY`（默认 3，`_process_content_images` 用信号量并发抓图，进度回调每张仍触发一次、
替换正文仍按顺序）与 `CheckpointThrottle`（`_CHECKPOINT_REFRESH_SECONDS = 1.0`，
`crawl_runner._wait_if_paused` 不再每章 `db.refresh`）。

---

## 62. 「0 章」到底是谁的错：同步错误现在带上书页诊断（2026-10-19）

**背景**：要撸小说《致最终残留之物》同步失败，报错永远是同一句
`Book page returned no usable metadata/chapters: … (title=…, chapters=0)`，
但实测同一个 URL 在几分钟内会给出**四种完全不同的响应**（取决于代理节点给出的出口 IP）：

| 实测 | 现象 | 该做的事 |
|---|---|---|
| `curl` 走代理 | **403** + `<script>window.location.href="/book/54294"</script>`（120 字节跳转桩） | 换代理节点 / 更新 Cookie |
| Playwright 带 Cookie | 页面 295 KB 正常加载，但 `ul#ul_all_chapters` **是空的** | 站点对该 IP 限流 |
| Playwright | 拿不到 `ul_all_chapters`（容器整个不存在） | 规则可能过期 |
| Playwright | 60 秒超时 | 换节点 |

**改动**：

- `crawler/plugins/yuedu/book.py` 新增 `describe_book_page(html, toc_selector)` 与
  `toc_container_hint(selector)`：把上面四种情况分成不同的可读判词（跳转/挑战页、
  人机验证页、目录容器不见了、容器是空的、解析不出章节链接）。`BookMixin`
  在「TOC 解析成 0 章」的两条退出路径上调用 `_record_book_page_diagnosis()`
  记下 `(toc_url, 判词)`（与 `_explore_page_diagnostics` 同款）。
- `services/sync.py` 新增 `_last_book_diagnosis(plugin)`，把那句话追加到
  `Book page returned no usable metadata/chapters` 的报错里（最长 200 字）。
- 测试：`test_describe_book_page_says_which_knob_to_turn`（四种判词 + 无 selector 不炸）、
  `test_last_book_diagnosis_appends_the_page_verdict`（含畸形记录不抛异常）。
  提交 `d27a59e`，全套 `pytest -q` → **1098 passed**。

**顺带记一笔线上事实**：要撸小说网源的 `ruleSearch.bookUrl`/探索规则本身就是
`div.img_span a@href@js:result + ',{"webView":true}'`，插件看到这个后缀会自动走
Playwright（`transport._get` → `_get_with_web_js`，`fallback_http=False`）。
但**老书的 `books.source_book_id` 里没有这个后缀**，所以它们一直走普通 HTTP →
403。2026-10-19 已给该源 887 本的 `source_book_id` 补上 `,{"webView":true}`
（注意：SQL 必须走 `psql -f -` 的 stdin，用 `-c "…"` 会让两层 shell 把 JSON 的引号吃掉，
变成 `{webView:true}` 反而 404）。
---

## 63. 书库首页 1.8 秒 → 0.4 秒：`/books/home` 的 44 条查询和缺掉的分类索引（2026-10-20）

**现象**：「书库」页面打开慢。

**测量**（线上 backend 容器里直接调路由函数，管理员身份）：

| 端点 | 实测 |
|---|---|
| `/books/home` | **1 761.7 ms**，22 个分类 → **44 条 SQL**（每类一条 `count(*)` + 一条 `LIMIT`） |
| `/books/browse` | 47.9 ms（正常） |

**两个原因**：

1. `get_books_home` 在 `for category in categories:` 里各跑两条查询 —— 22 类 = 44 条，
   每条都 join `book_categories`（6.2 万行）。
2. **`book_categories` 只有复合主键 `(book_id, category_id)`，按 category 查没有索引**
   → 每条分类查询都退化成顺序扫描。`books(updated_at)` / `books(kind)` 本来就有索引，
   所以 `/books/browse` 不受影响。

**改动**：

- `app/api/routes/books.py::get_books_home`：计数改成**一条 `GROUP BY category_id`**；
  每类前 6 本改成**一条窗口函数查询**
  （`row_number() OVER (PARTITION BY category_id ORDER BY updated_at DESC)` 再筛 `position <= N`），
  最后一次性 `selectinload` 取回 106 本书再按分类分组。**44 条 → 3 条**。
- `app/models/book_category.py` + 迁移 `0037_book_category_index`：
  `CREATE INDEX IF NOT EXISTS ix_book_categories_category_id ON book_categories (category_id, book_id)`
  （线上已手建同名索引，迁移用 `IF NOT EXISTS` 保证幂等）。

**实测对比（线上库：22 类 / 46 436 本 / 62 668 条关联）**：

| 方案 | 耗时 |
|---|---|
| 旧：44 条查询 | 1 761.7 ms |
| 新：分组计数 99 ms + 窗口取前 N 185 ms + 载入书 90 ms | **≈ 380~420 ms** |
| 对照：`LATERAL` 每类 `LIMIT 6`（补索引后） | 573 ms（更差，未采用） |

**验证**：`pytest -q` → **1104 passed**（`tests/test_migrations.py` 的 head 断言同步更新）；
`/books/browse` 的 SQL 未动。
---

## 64. 阅读时问 AI：结果存档并在同类提问里复用（2026-10-21）

**需求**：阅读时用 AI 提问/分析，结果要存下来；下次对**同一本书**问类似的问题时，把上次的结论带进提示里一起分析。

**范围决定**（用户确认）：① 只复用**同一本书**的历史分析；② 命中时**照常调用模型**，只是把旧答案作为参考资料塞进提示（不做"直接返回缓存"）；③ **所有读者共享**。

**实现**：

- 新表 `ai_book_insights`（迁移 `0038_ai_insights`）：`book_id` / `chapter_id`(SET NULL) /
  `user_id`(SET NULL) / `question` / `answer` / `answered_by` / `hit_count` / `stale` /
  时间戳；索引 `(book_id, updated_at)`、`chapter_id`。
- `app/services/ai_insights.py`：
  - `similarity()` = **问题文本的字符二元组 Jaccard**（中文没有空格，这是最便宜且确定的相似度；
    「主角是谁」对「这本书的主角是谁」≈0.43，无关问题 <0.15）。以后要换成向量相似度只需改这一个函数。
  - `related_insights()`：同一本书里取相似度 ≥ `RELATED_QUESTION(0.3)` 的前 3 条，并给命中项 `hit_count += 1`。
  - `prior_block()`：把命中的「问 / 答（截 600 字，标 `stale`）」拼成提示段，并要求模型
    「与旧结论一致就复用、不一致或原文更新则以原文为准并指出差异」。
  - `remember_insight()`：保存问答；同一本书里相似度 ≥ `SAME_QUESTION(0.8)` 视为同一问题 →
    **更新**该条（不新增），每本书最多 200 条、超出按「最少使用 + 最旧」清理。
- `app/api/routes/ai.py`：`/ai/chat` 与 `/ai/chat/stream` 先把提示拼上
  `prior_block(related_insights(...))`（作为**用户消息的一部分**，不污染读者的对话历史），
  回答后再 `remember_insight()`（流式答复在流结束后落库）；
  新增 `GET /ai/insights/{book_id}`（列表）与 `DELETE /ai/insights/item/{id}`
  （作者或管理员可删）。
- 重新抓取正文时（`sync._release_chapter_references`）把引用该章的旧分析标 `stale`，
  下次命中时提示模型"原文已更新，请核对"。
- 开关：`AI_INSIGHT_REUSE`（默认 true，`docker-compose.yml` / `.env` 都能改）——
  关掉即恢复"每次都从零回答"，也不再写表。

**验证**：`pytest -q` → **1111 passed**（新增 `tests/test_ai_insights.py` 6 个：
相似度分档、提示拼装/截断/stale、只取本书相关、重复问题合并、异常不抛、
`/ai/chat` 确实把旧分析塞进 message 并把新答案落库）。

---

## 65. 问答里混进「思考过程」、摘要/人物/时间线全失败：推理模型的 reasoning 被当正文（2026-10-22）

**现象**（用户报）：手机阅读时 AI 侧栏的**摘要 / 人物 / 时间线**都报失败；问答的回复里
夹着一段英文「参数」一样的自我分析（`We need answer Chinese, same language. User asks 大致内容…`）。

**证据**（线上 NAS，供应商 `custom` = commandcode，模型 `minimax/minimax-m3.1-flash:free`）：

- `ai_book_insights` 里 5 条存档的答案，正文前全是一段英文推理，之后才是中文回答。
- 直接打供应商：非流式响应 `choices[0].message` 同时有 `content` 和 `reasoning_content`；
  `usage.completion_tokens_details.reasoning_tokens` 有值。流式响应里**思考块只有
  `delta.reasoning_content`、没有 `content` 键**。
- `ai_client` 的两处 fallback 把思考当答案：`_parse_completion()` 在
  `content` 为空时取 `reasoning_content`；`_delta_text()` 在 `delta.content` 为 `None`
  时取 `delta.reasoning_content`。于是流式问答把思考当成正文推给前端（并落库成"历史分析"），
  非流式在预算被思考吃光后把思考当成"答案"返回。
- 三条分析调用把 `max_tokens` 写死成 900 / 2200 / 3000。思考模型先思考再回答，
  实测 8 章（2.5 万字）的「人物」请求思考就要 3 000+ token：`finish_reason=length`、
  `content=""`、`reasoning_content` 一大段 → `parse_json_list` 把思考当成散文回退成
  「一条没有名字的人物」，摘要则直接抛「AI 返回了空摘要」→ 前端显示失败。
- 修复后实测：同一模型、同一本书，`max_tokens` 给够后人物识别 15 s 正常返回 JSON；
  6 章摘要 84 s 返回中文要点；流式只输出 `2`（不再带 `We need…`）。

**实现**：

- `app/services/ai_client.py`
  - 新增 `_content_text()`：只认 `content`（字符串或分段数组），**永不**回退到
    `reasoning_content` / `reasoning`。
  - `_parse_completion()`：`content` 为空且响应里带思考时抛 `AIError`，文案直接给处置
    （调大「最大输出 token」到 4096 以上，或换非思考模型），不再把思考当答案；
    `_delta_text()` 只取 `delta.content`，思考块返回空串。
  - `chat()` 新增 `timeout` 参数（分析类请求要读几十章，交互式 90 s 不够）。
  - 连通性测试的 `max_tokens` 16 → 256：思考模型的 16 token 全用在思考上，
    以前会显示"连不上"。
- `app/services/ai.py`：分析类调用不再写死小预算——`_analysis_budget(cfg)` =
  `max(4096, 配置的 max_tokens)`，`_analysis_timeout(cfg)` = `max(配置 timeout, 300s)`；
  摘要的 map/reduce、人物、时间线四处都走它。

**验证**：`pytest -q` → **1128 passed**（新增 4 个：流式丢弃思考块、只返回思考时报可处置错误、
正文不被思考覆盖、分析预算/超时下限）；线上用同一供应商跑通人物与摘要。

**注意**：`ai_book_insights` 里修复前写下的那几条答案仍带着英文思考，会被 `prior_block()`
当成"旧结论"再喂给模型；要清掉请手工删除（`DELETE /api/ai/insights/item/{id}`）。

---

## 66. 重建索引时，启动的 gram 回填在同一个索引里抢写（2026-10-22）

**现象**：重建索引进度条正常在涨，但 meilisearch 里 `chapters` 的文档数比重建"已提交"的多
（12:02 时 453 199 vs 387 600），其中约 9.6 万条只有 `title` / `book_title` / gram 字段、
**没有 `content` / `book_id`**；引擎队列长期顶在 200 条上限，每批 1 万文档要 45~60 分钟。

**根因**：NAS 的 `docker-compose.yaml` 打开了 `MEILI_GRAM_BACKFILL_CHAPTERS: true`，
后端启动时 `sync_book_grams()` 会对**全部 71.6 万章**做 gram 回填（`update_documents`，
每批 1 000 条）。用户在同一分钟点了「重建索引」：重建删除并新建索引后，回填仍在按
`Chapter.id` 顺序往里写，而这些章节重建还没写到 → 于是出现"重建没提交过、但索引里已有"的
半成品文档；回填的写任务还和重建抢同一个引擎队列。索引删除任务本身是成功的
（meili 任务 16730/16702 在 22:19–22:20 完成），文档不是上一轮残留。

**实现**：`app/services/search_index.py`

- 新增 `rebuild_in_progress()`（读 `.search-rebuild.json` 的 `running`）。
- `sync_book_grams()`：启动时若重建在跑 → 直接 `skipped/rebuild` 返回，一条都不写；
  已经在走的话，在每个批次之间检查一次，重建一起来就停（`interrupted`），
  并跳过收尾的孤儿清理/完整性探测（重建会自己写 gram 字段并标记 ready）。

**验证**：`pytest -q` → 1128 passed（新增 2 个：重建期间回填不动、已开跑的回填在一批内让位）。

**部署建议**（NAS 上，需重建镜像后）：重建索引前先重启后端（或直接
`MEILI_GRAM_BACKFILL_CHAPTERS: false`）——重建本身会写 gram 字段，章回填只在
"不重建、只想给旧索引补字段"时才需要。已污染的索引要重新重建一次才干净。

---

## 67. 「取消重建」点了要等 3 分钟才生效（2026-10-22）

**现象**：后台点「取消」后按钮一直停在「正在取消」。实测 14:48:54 发起的取消，
14:52:05 才真正停下（3 分 11 秒），而且这段期间进度消息一直是
「等待搜索引擎消化（队列 207 条）…」，看起来像没点上去。

**根因**：`rebuild_index` 只在批次边界调 `check_stop()`（第 100 章写完、下一批开始
之前），而每批写完一定会进 `wait_for_engine()`：引擎队列顶在 200 条上限时它要等满
`MEILI_BACKLOG_MAX_WAIT_SECONDS`（默认 300 s），**等待循环不读取消标志**；更糟的是它
每 2 秒用「等待搜索引擎消化…」覆盖 `cancel_rebuild()` 写下的「已请求取消…」消息。

**实现**：`wait_for_engine(should_stop=None)` 每轮（2 s）轮询取消标志，命中立即抛
`RebuildCancelled`；`rebuild_index` 书/章两处调用都把 `should_stop` 传进去。取消现在
在 2 秒内生效。

**验证**：新增 `test_wait_for_engine_stops_as_soon_as_the_rebuild_is_cancelled`；
`pytest -q` → **1129 passed**。
---

## 68. 「重新识别」改不动被锁成漫画的小说（2026-10-22）

**现象**：书库里一批小说被存成了漫画，管理页点「重新识别」（勾选严格重算也一样）
完全不动。用户报了两类：约 45 本被一个「漫画」标签锁死，约 20 本是「第一章是占位图」
锁死。

**根因**：`book_kind.resolve_kind()` 是一条短路链，**标签一命中就直接返回 comic**，
而且同步侧只能升不能降，所以：

1. **标签锁死**：书自带 `漫画` tag（源站给的），`auto_categorize` 又据此打上 `漫画`
   分类。真实数据里 43 本就是这样，正文全是文字，但标签一票否决。
   顺带一个更隐蔽的来源：`classify_category_names()` 给标题/简介匹配也加分，《在漫畫店
   被輪姦》《假戏真做的淫妻写真》这种**标题里带"漫畫/写真"的小说**会被自动分到
   `漫画`/`写真` 分类，`Book.kind` 再跟着分类走。
2. **占位图锁死**：`reclassify_books()` 只读**第一章**。《好色人妻》《禁锢的爱情》等
   第一章是站点的一张占位/搜索图标图（1 张图、零文字），`is_comic_content()` 判成画廊，
   整本书就此升成漫画且再也降不回来。同步侧同理，见下。

**改动**：

- `services/book_kind.py` 重写判定为**证据 + 多章投票**：
  - 抽 `KIND_SCAN_CHAPTERS`(6) 章（首章必抽，其余均摊全本）逐章投票，
    `content_verdict()` 按**过半数**决出 comic/novel；决定性明确时提前停读。
  - **正文证据压过标签**，且是双向的：正文说是小说，就能把 `漫画` 标签锁死的书改回来。
    这是"重新识别点不动"的直接修复。
  - 抽不到任何可决章节时返回 `None`，回退到标签/书源/原值——**没同步章节的漫画不会被
    因为"没东西可读"而改成小说**（库里有 218 本这种）。
  - 新增 `is_ambiguous_chapter()`：**1 张图 + 零文字 + 无「全话阅读」标题 = 弃权**，
    不投任何一方。小说的占位图因此不再投 comic，而单页画册也不会被误投 novel。
- **「全话阅读」是关键判别式**，别删：Legado 把图片源整本合并成一章并用这个标题。
  库里 **1819 本漫画只有一章、且很多只同步到 1 页**，第一次试算就是用"1 张图=占位图"
  把 1586 本真漫画误判成小说（试算 `would change: 1625`，其中 1586 本 `ch=1`）。
- `services/sync.py`：单章即升 comic 改成 `should_promote_to_comic()`（≥2 章投画廊且
  过半数），重抓单章那条路径加 `not is_ambiguous_chapter()`。同步只能升不能降，所以
  宁可晚一章也不要错升。
- `services/auto_categorize.py`：`漫画`/`写真`/`图集` 这三个**决定 kind 的分类**
  （`KIND_BEARING_CATEGORIES`）现在必须有 tag 命中，标题/简介加分不再单独成立。
- **重新识别改成后台任务 + 进度**：新增 `services/reclassify_progress.py`（进度落盘，
  因为 NAS 是 `--workers 2`，内存全局会有一半概率答"没在跑"）；
  `POST /books/reclassify` 默认 `wait=false` 立刻返回，`GET /books/reclassify/status`
  轮询，`POST /books/reclassify/cancel` 取消。前端 AdminPage 加进度条、计数、
  后端消息与完成结果，并复用 `formatDuration` 那套展示。

**验证**：`backend/tests/test_book_kind.py` 补到 24 条（占位图弃权、全话阅读单页画册、
标签被正文推翻、无章节不改判、同步单章不升级）；`pytest -q` → **1143 passed**
（改动前 1141）。远端库做过只读试算（只读，未写库）。

**仍然有效的提醒**：判 kind 时"1 张图"永远不能单独下结论——它同时是小说占位图和
单页画册的形状；要区分只能靠「全话阅读」标题，或者干脆弃权让别的章节说话。

**追加优化（同日）**：`scan_book_votes` 的 `storage.read_chapter` 是阻塞文件 I/O，
原来直接内联在 async 循环里，会把跑后台任务的 uvicorn worker 整个冻住（NAS
`--workers 2`，等于一半 API 含进度轮询全停）。现改走 `asyncio.to_thread`；返回值
同时改为 `(votes, chapters_read)`，弃权章也计入读取数，进度数字反映真实 I/O。

---

## 69. RAG 索引改成三条路：按需、打开即建、后台批量（2026-10-22）

**需求**：配好向量模型后要能"对书库的书籍进行处理"，但不能一键跑全库。三种方式都要有，
并且要有硬上限、进度和成本提示。

**为什么必须限量**（同一天实测的库量）：46 412 本 × 15.4 章 ≈ 71.6 万章，每章约 5~7 个
片段 → **350~500 万片段**；每个片段一条 JSONB 向量（1 024 维 ≈ 20 KB）→ **70~100 GB**，
embedding 请求约 **22~30 万次**（每次 16 条）。所以全库不是配置问题，是不该做的事。

**实现**：

- `services/rag_jobs.py`（新）：一个后台队列 + 单 worker。
  - 状态落盘 `storage/.rag-jobs.json`（NAS 是 `--workers 2`，内存全局会有一半概率答"没在跑"），
    进度端点轮询它；`.rag-jobs.lock` + 过期时间保证只有一个 worker 真的在跑。
  - 上限：批量 `MAX_BATCH_BOOKS=200`、每本 `MAX_CHUNKS_PER_BOOK=2000`；
    自动队列 `MAX_AUTO_QUEUE=20`、每天 `AUTO_DAILY_LIMIT=20` 本、每本 300 片段；
    连续失败 `MAX_CONSECUTIVE_FAILURES=3` 次就停（限流/坏 Key 不会自愈）。
  - 跳过硬约束：漫画、已建过向量、没有可读章节、设置未开启、队列已满、当天额度用完。
  - 取消在**当前这本书写完之后**生效（单本中途不中断，避免写半本）。
- `services/rag.py`：章节循环里加 `await asyncio.sleep(0)`，一本上千章的书不再把整个
  uvicorn worker 冻住（后台任务和 API 共用一个事件循环）。
- API：`POST /rag/auto/{book_id}`（读者打开书籍时触发，任意可见该书的用户）、
  `POST /rag/batch`（管理员，`scope=unindexed|book_ids`）、`GET /rag/jobs/status`、
  `POST /rag/jobs/cancel`。批量只挑**还没有向量**的小说，按 `updated_at` 倒序。
- 配置：新增 `ai_rag_auto_index`（默认 **false**，`ai_config` 的字段/键/解析/`public_dict`
  全套 + `AIConfigUpdate` + `.env.example` 的 `AI_RAG_AUTO_INDEX`）。
- 前端：AI 设置页「语义检索」加自动建索引开关（保存后生效）；「RAG 索引管理」加批量表单
  （本数 ≤200、每本片段 ≤2000）、按当前设置估算 **约 X MB / Y 次请求** 的警告、
  进度条（完成/跳过/失败/片段、当前书名）、取消按钮，4 秒轮询一次。
  `ReaderPage` 在打开/切换书籍时 fire-and-forget 调 `/rag/auto/{id}`，失败静默
  （问答仍走章节窗口模式）。

**验证**：`backend/tests/test_rag_jobs.py` 14 条（队列去重、批量硬上限、chunks 上限、
自动索引的 6 种拒绝理由、每日上限、重复入队、runner 正常收尾/连续失败停止/取消）；
`pytest -q` → **1158 passed**；前端 `vue-tsc --noEmit` 与 `vite build` 均通过。

---

## 70. 跨书找相似：书库画像（pgvector）+「找相似」页（2026-10-22）

**需求**：看到一段有意思的情节，想找**其他书**里类似的故事。这不是"某本书内的问答"，
所以不能复用章级 RAG。

**量级决策**：全库章级向量 = 71.6 万章 → 350~500 万片段、70~100 GB、22~30 万次请求，
为"找相似"付这个代价不值。改成**每本书 4 条画像向量**：均匀抽 4 章各截 900 字
（短书把全文切 4 段），前面拼书名/作者/标签/简介。46 412 本 → **18.5 万向量**、
约 **1.3 GB**、约 **1.16 万次请求**（4 本 / 请求，每本 4 段 = 16 条）→ 1~2 小时。

**实现**：

- 迁移 `0040_book_profiles`：`CREATE EXTENSION vector` + `book_profiles(book_id, segment,
  excerpt, embedding vector(1024), model)` + HNSW（cosine）。维度固定 1024：pgvector 索引
  要求固定维度，而推荐的中文向量模型（bge-m3 / text-embedding-v3 / embedding-3）都是 1024。
  **数据库镜像要换 `pgvector/pgvector:pg17`**（与 postgres:17 同大版本，数据目录兼容）。
- `services/book_profiles.py`：画像文本构造（`segment_texts` / `metadata_line` / 抽样）、
  `insert_profiles`（原生 SQL `CAST(:embedding AS vector)`，不需要 pgvector 的 Python 驱动）、
  `similar_books`（一次 `ORDER BY embedding <=> $1 LIMIT n`，返回带 `excerpt`）、
  `book_vector`（一本书用自己的 4 段取平均当查询向量）、`stats`。
- `services/library_jobs.py`：整库构建的后台任务，状态落盘 `.library-jobs.json`、锁文件
  `.library-jobs.lock`（复用 `rag_jobs.acquire_file_lock`，pid 存活判断解决重启残留）。
  每批 4 本一次 embedding + 一次 commit；批次间可取消；连续 3 批失败就停；
  与 `rag_jobs` 互斥（两边 `start` 会互相拒绝，避免同时打 embedding 和磁盘）。
  单次上限 50 000 本（防手滑），默认 2000。
- API：`POST /rag/library/build`、`GET /rag/library/status`、`POST /rag/library/cancel`
  （管理员），`POST /rag/library/search`（普通用户，`query` 或 `book_id`）。
  检索按"书内最像的一段"聚合，结果经过 `ensure_book_visible`（私有/R18/已隔离的书不外泄）。
- 前端：导航新增**「找相似」**页（粘贴情节 → 结果卡片显示相似度 + 命中片段）；
  书籍详情页加「找相似」；AI 设置页「RAG 索引管理」加**书库画像**构建区
  （本数、估算 MB/请求、进度条、取消），与 RAG 队列一起 4 秒轮询。

**部署顺序**（重要）：先换 postgres 镜像并重建（`docker compose up -d postgres`），
再起 backend（`alembic upgrade head` 才会执行 `CREATE EXTENSION`）；反过来 backend 启动会失败。
换镜像前先确认有一次可用的数据库备份。

**验证**：`backend/tests/test_book_profiles.py` 9 条（抽样、短书切段、读不到正文、向量字面量、
构建任务的上限/取消/与 RAG 队列互斥）；`pytest -q` → **1168 passed**；
前端 `vue-tsc --noEmit` 与 `vite build` 通过。

---

## 71. 部署卫生：镜像 tag 钉死 + 参考源码不进构建上下文（2026-10-23）

**缘起**：核对"仓库里有没有 PHP/Go/Java"时发现两件事。

1. **`yuedu/` 一直躺在 crawler/scheduler 的构建上下文里**。它是 Legado 安卓客户端的
   参考源码（1816 个文件、21 MB、844 个 kt + 88 个 java + 7 个 jar），没有任何 Dockerfile
   COPY 它，所以从没进过镜像；但每次 `docker build`（context = 仓库根目录）都要把它传给
   daemon。`.dockerignore` 补上 `yuedu`（顺带 `dumps` / `logs` / `.workbuddy` / `.pytest_cache`）。
2. **浮动 tag**：仓库写 `nginx:latest`、`redis:7-alpine`、`meilisearch:v1.10`，而 NAS 上实际跑
   的是 `nginx:latest`（镜像停在 **2019 年的 1.17.4**）、`redis:7-alpine`、`meilisearch:v1.12`。
   浮动 tag 的含义是"第一次 pull 时的样子"，不是"最新"，`docker compose pull` 随时可能变成
   一次没人计划的升级。现在钉成：`nginx:1.27-alpine`（compose + 前端 Dockerfile 的运行阶段）、
   `redis:7.4-alpine`、`getmeili/meilisearch:v1.12`；`postgres:17` 保持大版本写法（备份容器
   的 `pg_dump` 也用它，必须与服务端同大版本）。

**注意**：NAS 上下次部署会真的把 nginx 从 1.17.4 拉到 1.27（配置用的是常规 `map` /
`proxy_pass` / SSE 头，兼容；如果不想顺带升级，把 compose 里那一行改回 `nginx:latest` 即可，
但那就还是浮动 tag）。

**技术栈结论（写下来免得再查）**：线上只有 Python 3.13（backend/crawler/scheduler）、
Node（前端构建 + 执行书源 JS 规则的运行时）、nginx、PostgreSQL(+pgvector)、Redis、Meilisearch。
**没有 PHP、没有 Go、没有 JVM**；Java/Kotlin 仅存在于 `yuedu/` 参考源码里，不参与构建和运行。

---

## 72. 多条件「精准」正文搜索：75 条不是被截断；新增书级聚合 + 提高窗口（2026-10-25）

**现象**：用户用多条件精准搜索「正文 乳环」AND「正文 师妹」，只有 75 条，怀疑只搜了前一万章。

**实测（线上 716 373 章索引）**：调用后端服务原样跑查询，返回 75、耗时 17~39 s；
引擎短语查询 `"乳环" "师妹"` 只有 **78** 章命中（乳环 2 211 章、师妹 12 023 章），
逐条核对正文后 75 —— **这就是全库真实结果，不是被截断**。
同一查询换成模糊模式（词元 AND）是 **6 312** 章、3.7 s；模糊+精准混用则掉进逐条扫描，要 123 s。

**为什么 75 是真的**：「精准」在正文条件上被构造成带引号的**短语查询**（`_conjunction_query`），
要求两个字连续出现；「模糊」只要求每个字符在本章出现。

**改动 1（用户选项 3）——精准 AND 的候选窗口提高到引擎上限**：
`conjunction_window()` = `max(CONJUNCTION_CANDIDATE_LIMIT, max_total_hits())`（10 000 → 200 000），
`_conjunction_rank` 改成按 `METADATA_SCAN_CHUNK`(10 k) 分页拉 id —— 一次要 20 万条 id 的响应有几十 MB，
会把 worker 顶住；`_conjunction_search` 的总数与缓存键同步改用新窗口。

**改动 2（用户选项 2）——书级聚合**：`POST /search/advanced` 新增 `aggregate: chapter|book`。
当 `aggregate=book`、`match=and`、且**全部条件都是正文**时走 `_content_book_and`：

- 每个条件单独问引擎（精准=短语、模糊=词元 AND），`attributesToRetrieve=["id","book_id"]`，分页到 200 000；
- 按 `book_id` 求交集，按各书命中数排序；每本书返回**最稀有那个条件**命中的章节（片段就展示这个最特征性的词）；
- 任一条件命中数超过 `BOOK_LEVEL_CONDITION_LIMIT`(50 000) 就返回 `None` 回退章节级 —— 否则"的"+"他"这种词
  会拉几十万条 id、把请求拖到分钟级，而那种查询按书聚合本来也没有意义。

前端：高级搜索面板在 AND 时显示「按书聚合（不同章节也算）」勾选，请求带 `aggregate`，
分页缓存键与会话快照都带上它（否则切换聚合方式会读到另一种模式缓存的页）。

**验证**：新增 5 条用例（窗口到顶、`_conjunction_rank` 分页、书级交集、`advanced_search` 路由、
非正文条件不被改道）；`pytest -q` → **1173 passed**；前端 `vue-tsc --noEmit` 与 `vite build` 通过。

**性能提醒**：书级聚合要额外拉两遍 id 列表，在这台 NAS 上引擎一次 10 k 半径的响应实测 5~60 s 波动，
所以默认关闭、由用户显式勾选；勾选后前端已有 loading 态。

**顺带**：索引重建已于 2026-10-25 03:03 完成（716 373/716 373 章，books 46 412），
meili `chapters` 716 373 条、`isIndexing=false`、队列 0、库 **102.2 GB**。

## 73. 「按书聚合」的正文 AND 卡片整条空白：代表章节被自己的查询丢掉（2026-11-07）

用户报：三条件正文搜索（母狗 / 乳环 / 师妹）出来一堆**只有类型徽标、没有标题也没有正文**的卡片。
本地复现（Meilisearch 1.12.0 + 真实 `SearchService`，不连库）：`aggregate=book` 时三本书各把一个词放在
不同章节，`total=4`，其中三条输出
`{"type":"chapter","id":"x1c1","book_id":"","title":"","book_title":"","author":"","content":"","snippet":""}`。

**根因**在 §72 新增的 `_content_book_and`：它按**最稀有的条件**给每本书挑一个代表章节，却拿**完整的三词
conjunction query** 去 `_hydrate_around` 取片段。`_hydrate_around` 只带 `filter: id IN [...]`、不带
`matchingStrategy`，引擎默认 `last` —— 只回答命中词最多的那批文档。代表章节通常只含那一个词，于是
**被整条丢掉**；`docs.get(doc_id)` 落空，`hit = {"id": doc_id}`，book_id / title / book_title / author /
content / snippet 全空，前端 `v-if="hit.snippet"`（BooksPage.vue:1093）不渲染正文，卡片只剩类型徽标。

**顺带排除的旧猜测**：`_hydrate_around` 的 `attributesToRetrieve` 不含 `content` **不影响**
`_formatted.content`。Meilisearch 1.12 的 `compute_formatted_options` / `add_crop_to_formatted_options`
（crates/meilisearch/src/search/mod.rs）只要求字段在 `displayedAttributes` 里、裁剪在完整文档上做；
实测 `_formatted.content` 正常返回（crop 285/302 字）。空白只能是「该 id 没被水合回来」或「该章本身没有正文」。

**改动**（`backend/app/services/search.py`）：

1. `_content_book_and` 改用 `self._conjunction_query([active[rarest]])` 只按**最稀有词**水合，并把该词作为
   `values` 传给 `_serialize_scored_hit`，片段锚定在这个特征词上（代表章节本来就是为它挑的）；
2. `_hydrate_around` 兜底：水合后 `missing = [id for id in ids if id not in docs]`，非空就记一条 debug
   日志、再用**空 query** 的 `_hydrate` 补一次 —— 掉队的 id 至少拿到元数据和章节开头片段，不再序列化成裸 id。
   （空 query 的调用走的是 `_hydrate`，`_hydrate_around` 的 query 只决定裁剪起点，补出来的片段是章节开头。）

**验证**：本地真实引擎复现，修复后四条命中全部有 book_title / author，片段落在「母狗」上；新增 3 条回归用例
`test_book_level_and_centres_the_excerpt_on_the_rarest_condition`、
`test_advanced_search_book_aggregate_never_serves_a_blank_card`、
`test_hydration_retries_without_the_query_when_the_engine_drops_ids`，
在撤掉修复后分别**失败**（`assert hydration[0].args[0] == '"师妹"'` 拿到完整 conjunction；
空卡片断言拿到 `{'type': 'chapter', 'id': 'c2', 'book_id': '', ...}`），改动后通过。
`cd backend && pytest -q` → **1176 passed**。

**未做**：没有给「索引里正文本来就是空」的章节加特殊标记 —— 那种卡片仍只显示标题，属于数据问题（重建索引时
`storage.read_chapter` 读失败会写 `content=""`），与本次的查询逻辑无关。

## 74. 「找相似」必 500（joined-eager 缺 `unique()`）+ 批量建索引上限 200→1000 + 隔离书兜底（2026-11-11）

用户报两件事：1）用「找相似」就报错；2）批量建索引的数量要能多些。

### 74.1 找相似：只要**有命中**就 500

前端拿到的原文是
`InvalidRequestError: The unique() method must be invoked on this Result, as it contains results that include joined eager loads against collections`
（`backend/app/api/routes/rag.py` 的 `library_search` 原样冒泡）。

根因：`backend/app/models/book.py` 里 `tags = relationship("BookTag", lazy="joined")` 是「联接式预加载的**集合**」，
SQLAlchemy 2.0 消费这种 Result 必须先 `.unique()`：
`backend/app/api/routes/rag.py:357` 的 `(await db.scalars(select(Book).where(Book.id.in_(...)))).all()` 少了它。
只有命中非空时才会执行这段（`:354` 的 `if not best: return {"items": []}` 会提前返回），所以**画像没建时一切正常，
建完画像才必炸** —— 现象像是「功能一上线就坏」。

同类第二处在 `backend/app/services/rag.py:397`（`RAGService.list_indexed_books`，管理端「已建索引的书」列表），
同样 `select(Book)` + 直接迭代。仓库里其它 12 处消费 `select(Book)` 的地方都调了 `.unique()`，只漏了这两处。

**改动**：
- `backend/app/api/routes/rag.py:357` 补 `.unique().all()`（这里要的是 ORM 实体，`ensure_book_visible` 需要整本书）；
- `backend/app/services/rag.py:396` 改成 `select(Book.id, Book.title)` 取列：只要标题，顺势绕开联接式预加载，也不会再被
  别人加回 `lazy="joined"` 时重新踩到。

**顺带修的漏光**：`ensure_book_visible`（`backend/app/services/visibility.py:43`）只查 owner/R18，**不查 `hidden`**，
而它的「孪生」查询级函数 `apply_book_visibility`（同文件 :72）明确写着「隔离行对所有人不可见，管理员也一样」。
结果 `hidden=True` 的书能从按 id 加载的所有端点（正文、书签、进度、AI、本次的找相似）读出来 —— 而
`docs/ai-assistant.md:144` 已经对外承诺「已隔离的书」会被过滤。补 `getattr(book, "hidden", False)`（沿用邻居
`can_view_r18` 的 getattr 写法，`SimpleNamespace` 桩对象不带该字段时不炸）。

### 74.2 批量建索引：每次最多 200 → 1000 本

`MAX_BATCH_BOOKS`（`backend/app/services/rag_jobs.py:44`）从 200 提到 **1000**，每本片段上限仍是 2000。
运行方式不变（仍是逐本、可取消、失败连续 3 次即停），只是允许一次排队更多书。同步的口子：
- `frontend/src/stores/adminAI.ts:419` 的 `Math.min(200, ...)` → 1000；
- `frontend/src/components/admin/AiPanel.vue:490` 的 `max="200"` → 1000；
- `frontend/src/stores/i18n.ts:187` / `:1134` 的中英文标签「（≤200）」→「（≤1000）」；
- `docs/ai-assistant.md:79`、`:93`。

默认值仍保持 20 本/次（不把「悄悄花掉几十万次向量请求」变成默认行为），要跑大的就手填 1000。

### 74.3 验证

新增 `backend/tests/test_rag_library_search.py`（3 条，走**真 ORM 会话**而不是 mock —— 这个缺陷就在「Result 怎么被消费」上，
mock 出来的会话对任何写法都点头）：
- `test_library_search_returns_hits_for_books_with_tag_collections`：一本带两个标签的书 + 两段命中，断言 200 且合成一张卡；
- `test_library_search_drops_hidden_hits`：隔离书不出现在结果里；
- `test_list_indexed_books_titles_come_from_a_column_query`：管理端列表拿得到标题、chunks、chapters。

SQLite 编译不了 `JSONB`（`users`/`sources`/`chapter_embeddings` 等 6 张表带它），测试里用 fixture 把这些列临时换成通用
`JSON`、跑完还原，不污染其它用例。

另外在 `backend/tests/test_rag_jobs.py` 加 `test_batch_ceiling_allows_a_thousand_books`（断言上限 ≥1000 且 1000 本能排进队列），
把「上限是多少」这个产品决定钉住。

撤掉三处修复后三条用例分别失败（找相似两条返回 `{"detail":"Internal server error"}`，管理端列表抛
`InvalidRequestError`），改动后通过。`cd backend && pytest -q` → **1180 passed**；`cd frontend && npx vue-tsc --noEmit` 无报错。

**未做**：没动 `frontend/src/pages/DiscoverPage.vue` 的错误展示 —— 它把后端 detail 原样显示，之前看到的那句英文就是
SQLAlchemy 的原文；根因修掉后不再出现，真要改也是「把 5xx 换成友好中文」，与本次缺陷无关。

## 75. 手机漫画切源、向量任务进度与配置（2026-11-19）

- 《美丽新世界》在 NAS 有同名小说和漫画。`books.py` 的切源列表改为同标题、同阅读类型。源站漫画页会累积以前各话的图片，`yuedu/chapter.py` 在核实上一话的完整图片前缀后，仅保留本话。用修复后的解析器验证了第 2、30、215 话和 NAS 图片请求。已存的受影响章节需要重新同步正文。
- `rag_jobs.py` 按已处理、排队和当前书校正进度，在新一轮队列开始时重置计数和错误。手动章节索引和书库画像支持选择全部。`ai_config.py` 保存独立的向量供应商列表，已有单套配置可在首次保存时保留。搜索索引重建增加确认。
- `ReaderPage.vue` 优先加载漫画当前页，在分页阅读中居中图片并预取相邻页。`books.ts` 预取下章实际使用的首个内容分块。手机视口验证了首图、翻页、居中、重建确认和向量供应商切换。

## 2026-11-19 同步并发与长书目录

旧队列按每个任务同时抓 3 本书预留连接，默认最多并行 6 个书源。`crawl_runner` 现在按本轮排队情况分配独立书籍会话；
默认池可同时启动 13 个逐本抓取的书源。配置与示例见 [爬取队列](crawl-queue.md)。

YueDu 的 `book.py` 移除了章节目录的 20 页截断。任务在翻目录期间也会上报进度。回归用例覆盖两种分页规则、
25 页 2,550 章、回链及重复目录。详情页和阅读器共用可搜索的目录，旧书再次增量同步即可补章。

漫画的正文翻页与图片本地化原本各有 512 的默认上限。YueDu 图集分页和 `SyncService._process_content_images`
现默认读完整章，显式限额和旧章补抓见 [全站同步](full-site-sync.md)。本地回归覆盖 530 页的链式／列表式翻页、
530 张图片落盘、下一章边界、重复页及正数限额。

## 单帖书源、续读和书库交互

### 风月文学网 h528 等单篇文章

部分阅读书源会把侧栏标题拼进书名，用页面自身作目录，再从整页 HTML 的第一个常用字开始截取正文。旧的署名兜底还会读到相邻文章的作者。

- `backend/app/crawler/plugins/yuedu/book.py` 和 `post.py` 在目录只指向本页、书名混有多个标题、正文区域唯一且主标题相符时，按文章提取署名和标题。对整页截取规则，从正文区域保留段落与插图，移除菜单、侧栏和页脚。独立的正文选择器、分页及替换规则仍由书源处理。
- 只有明确且带正文的独立分章标题才会生成多个目录项。同一页只取一次，首章保留旧来源标识，其余章节使用页内标识。无可靠署名时显示未知作者，相邻帖子不合并。
- `backend/app/services/sync.py` 在整书同步时识别带多行标题的旧章节，沿用原章节记录更新正文。单章操作遇到需要拆分的旧帖会提示整书同步。首章 ID 不变，但旧整帖的百分比和书签不一定对应新分章后的段落。
- 无需数据库迁移。更新 backend、crawler 和 frontend 后，管理员可在书籍详情中点击「编辑」再点「重新同步」。如果旧标题已清理但正文仍不对，用「重新抓取正文」。批量处理可在同步页只选目标书源，让任务遍历旧书所在的目录页。只检查最新几页的自动任务无法覆盖全部旧书。

### 阅读和书架

- `ReaderPage.vue` 和 `utils/readerProgress.ts` 在移除正文前保存，按书串行提交，排除加载失败和仍在定位的章节。分块续读按整章比例计算。服务端沿用整数百分比，同一设备在章节版本和服务端读数匹配时保留更细的页内位置。
- `BookDetailPage.vue` 并行获取书籍、目录和进度。书签携带明确位置，目录在当前章附近分批展示。书架通过 `GET /progress` 一次读取最近 20 本可见书的章节和更新信息，移除收藏可撤销。
- 临时身份校验失败可以重试，凭据过期时保留站内返回路径。书库搜索丢弃迟到的结果，书源搜索可单源重试和返回原列表。首次使用按权限引导导入或新建同步。

### 本地回归

在 `backend` 运行 `python -m pytest -q`。重点用例在 `tests/test_post_chapters.py` 和 `tests/test_progress.py`。
在 `frontend` 运行 `npm run typecheck`、`npm run build`，安装 Python Playwright 和 Chromium 后运行 `python tests/ux_regression.py`。
浏览器用例使用本地构建和模拟接口，覆盖桌面退读、40 万字分块续读、失效章节、书签、漫画页码、登录、搜索、收藏和首次导入。

## 其他书源的署名、分章和正文分页

- 禁忌书屋的发帖账号会出现在页面作者和结构化数据中。单帖优先取作品标题或正文开头的署名，单独配置的作品作者也会保留。没有可靠署名时不再把代发账号当成作者。御宅屋的描述若在作者名后拼接宣传语，用书源指定且与前缀相符的作者链接校正署名。
- 中文成人文学网短篇和 69 成人小說網这类单帖，只在目录指向本页、主标题匹配且正文区域唯一时按文章读取。先保留段落，再应用替换规则。只有开头目录逐项匹配后面的独立章节标题且每节有正文时才移除重复目录。已有分篇链接时保留原目录。爱丽丝书屋等书源的章名中，制表符转换为空格。
- 西瓜看书的入库样本带有成组的页尾按钮。正文解析会去掉这组按钮。书源未配置分页规则时，只跟进同源、同章、页码连续的链接，遇到缺页、重复正文或相邻章节边界时报告错误并保留旧章。检查时原站返回 HTTP 403，分页路径用模拟页面验证，更新后建议抽查一篇多页正文。
- 本次仅需更新 backend 和 crawler，无需迁移。对已有书籍执行整书「重新同步」才能更新署名和目录。旧章仍在目录中时，带页尾按钮、标题异常或与单帖纯文本不符的章节会沿用原记录补抓。仅检查最新几页不会覆盖早期入库的书。整帖拆章后，旧书签的段落位置需要核对。
- 在 `backend` 运行 `python -m pytest -q tests/test_single_post_sources.py tests/test_post_chapters.py`。全量回归运行 `python -m pytest -q`。

## 书架进度、书源搜索与目录恢复

- 书架以前用最近 20 条阅读记录给所有收藏标进度。`GET /books/favorites` 现在随收藏返回当前用户的 `progress`，只关联属于该书的章节。章节指针已失效时返回空值。书架可按书名、作者、标签和分类搜索，按进度筛选，按收藏时间、阅读时间、更新时间或书名排序。「有后续章节」表示最新章号大于读到的章号。
- 书库在常见手机宽度下默认使用紧凑视图，保留用户手动选过的密度。从详情返回时恢复原列表和滚动位置。高级搜索按浏览历史恢复条件。管理员的整分类、整书源删除入口放在对应完整列表的管理区，避免把交叉筛选的数量误当作删除范围。
- 全部书源搜索的流式事件在分组上提供书源 ID。前端在同步时沿用所属分组，单源重试和多源搜索共用可见书籍匹配逻辑。切到书源搜索后按需加载单个书源的本地预览，停止搜索保留已有结果。详见[书源搜索](source-search.md)。
- 详情和阅读器通过 `useChapterList.ts` 独立加载目录，失败可原地重试。目录支持倒序、首末章和定位当前章。搜索只匹配一章时可按回车直接打开。阅读器切入后台时会尝试保存有效进度。
- 更新前端和后端即可，无数据库迁移。后端在 `backend` 运行 `python -m pytest -q`，重点用例见 `test_progress.py` 和 `test_source_search_api.py`。前端在 `frontend` 运行 `npm run typecheck`、`npm run build` 和 `python tests/ux_regression.py`。浏览器用例使用模拟接口和虚构书籍。

## 正文定位、书源管理与批量同步

- 书库原先只把章节 ID 传给阅读器，打开搜索结果再退出会覆盖续读进度。`BooksPage.vue` 现在通过当前浏览记录传递正文关键词，`ReaderPage.vue` 在预览期间暂停写入进度。点「返回结果」保留原进度，点「从这里读」才从命中处接着读。
- 阅读中点「查找」或按 Ctrl / ⌘ + F。Enter 和 Shift + Enter 切换匹配，Esc 退出预览。`ReaderFindBar.vue` 对简繁转换后的段内文字做字面匹配，忽略英文大小写，不搜索图片和属性。书库模糊命中时本章可能没有完全相同的字词，可直接改词。长章追加正文后会重新查找，计数旁的 + 表示还有内容未加载。
- 书源列表以前先显示完整手动表单，批量导入后只能直接选中第一项。`AdminPage.vue` 和 `SourcesPanel.vue` 将导入与刷新分开处理，可重试刷新，按本次导入、归属、启用状态或 Cookie 过期筛选。批量入口仅预选有同步权限且启用的新增和更新项，仍需手动启动。
- `SyncPage.vue` 和书源管理共用名称、ID、域名搜索。全选、反选和取消勾选只作用于当前结果。「只看已选」可检查跨筛选保留的条目。页数留空或填负数以前会触发整站同步，现在只有明确填 0 才会整站同步。批量失败保留失败项，任务进度刷新中断可单独重试。
- 仅需更新前端，无数据库迁移。在 `frontend` 运行 `npm run typecheck`、`npm run build` 和 `python tests/ux_regression.py`。浏览器测试使用本地模拟接口，覆盖三种阅读布局、长章后续分块、书源权限、导入后刷新失败、筛选范围及任务刷新恢复。

## 书源同步时的作者、标签和分类

- 旧解析会挑最短的作者，把作者字段值、站点分类菜单和推荐栏当标签。YueDu 的 `parsing.py`、`book.py`、`explore.py` 现在限定书页信息范围，按作品署名和字段边界取值。`services/book_metadata.py` 统一清理书源字段，`sync.py` 在详情缺少有效值时使用列表或旧记录。
- `auto_categorize.py` 优先匹配标签中的题材，减少简介里的普通词和歧义词引起的误分。`search_index.py` 在重新同步时更新已有章节的作者和检索用的字符组合，保留章节正文。
- 更新 backend、crawler 后按[全站同步](full-site-sync.md)重新同步目标书籍，无数据库迁移。在 `backend` 运行 `python -m pytest -q`。重点用例见 `test_source_metadata.py`、`test_auto_categorize.py`、`test_resync_quality.py` 和 `test_search_service.py`。

## 书架同步、同名书分级与索引重建

- `sync.py` 修复单页发现错误分支和书架回滚后读取失效对象的问题。书源标签批量查找、按差异写入。封面复用同时核对书籍、地址和文件头。下载失败保留可用的旧图。
- `sync_book_meta.py` 和 `book_rating.py` 在提交搜索文档前处理同名全局书分级冲突。同步和审批按相同顺序锁定书籍，分级与保留标签一同提交。审批结果更新书籍和旧章节索引。后台审批页按动作区分冲突与删除申请。
- `search_index.py` 按主键分页重建，索引批次之间释放数据库连接，复用书名与作者的检索字段。隔离书和没有所属书籍的章节不计入进度，重建与启动补写均跳过这些记录。
- 更新 backend、crawler、frontend，无数据库迁移。详见[全站同步](full-site-sync.md)。回归用例在 `test_sync_maintenance.py`、`test_resync_quality.py` 和 `test_search_service.py`。前端构建后运行 `python tests/ux_regression.py` 检查审批页面。

## 部署前检查与恢复验证

- `crawl_runner.py` 和 `sync.py` 在逐本提交进度时保存当页网址、累计数和最近完成页的摘要。重启后任务能识别重排的目录和反复出现的末页。详见[爬取队列](crawl-queue.md)。
- `search.py` 路由复用书库的可见范围查询，按用户读取页面标签。书源归属、公开状态、分级与自定义标签变化会批量更新索引中的书和章节，已隔离的书不会重新入索引。详见[全站同步](full-site-sync.md)。
- `storage.py` 在锁内核对并写入目录归属。同名书遇到短标识冲突时再用完整标识。手动导入共用文件回滚逻辑，数据库提交成功后分批索引。前端在保存范围变化和导入后索引失败时提示影响。
- 后端独立构建和仓库根目录构建使用不同的 `.dockerignore`。更新服务时可使用 `docker compose up -d --build backend crawler scheduler frontend`。本轮没有数据库迁移。已有部署先暂停正在写入的任务，待服务就绪后再继续。
- 在 `backend` 执行 `python -m pytest -q` 和 `python -m alembic heads`。在 `frontend` 执行 `npm run typecheck`、`npm run build` 和 `python tests/ux_regression.py`。重点回归强制中断、重复页、同名目录、手动导入失败和旧索引可见范围。

## 书源代理切换、登录与会话隔离

- 浏览器可访问时，同步可能仍优先直连，常驻 Node 也可能沿用旧代理。`proxy_config.py` 按目标协议选择地址，配置写入失败会在设置页提示。`transport.py` 按书源和具体代理记录故障，冷却结束后恢复代理优先。需要固定走代理时，在「设置 → 系统与网络 → 代理」取消勾选「代理失败时允许直连」。旧配置默认允许，详见[全站同步](full-site-sync.md)。
- `js_runtime.py` 在每次求值前刷新代理。脚本登录改用标准输入和独立的 curl 参数。`login.py` 正确编码账号字段并读取多条 Set-Cookie。共享 HTTP 连接池仅在单次跳转链内暂存 Cookie，启用 CookieJar 的书源实例自行保留会话。脚本 Cookie 按实例和登录状态隔离。
- `explore.py`、`chapter.py` 等保留搜索、发现和章节的浏览器渲染要求，网页和图片请求合并书源与 URL 指定的请求头。章节的独立规则引擎沿用当前账号。
- 更新 backend、crawler、frontend，无数据库迁移。后端 `tests/test_proxy_routing.py` 用本机监听器验证实际请求路径、切换代理、并发跳转、登录和保存失败。前端构建后运行 `python tests/ux_regression.py` 检查加载、重试和保存。

## 代理测试、等待中的请求与批量书源导入

- 旧请求在限速前固定线路，连接池排队超时还会触发换池和回退。YueDu 的 `transport.py`、`images.py` 和 `book.py` 共用重试逻辑，在每次放行时读取代理设置，区分本地排队与实际连接故障。
- 书架同源重定向时，HTTPX 会丢掉手动传入的 Cookie。`SourceHttpClient` 现在仅在同源跳转链内保留这些值，优先使用服务端更新或删除的结果。用新 Cookie 重新导入书源会清理已过期的时间，保留未来的过期时间。
- `ProxyPanel.vue` 和 `services/source_repository.py` 支持管理员从 backend 测试当前表单的 HTTPS 代理。测试只检查书源仓库的首次响应。crawler 网络仍需单独验证，详见[全站同步](full-site-sync.md)。
- `routes/yuedu.py` 修复一键导入链接重复解码、列表逐条下载和嵌套仓库重复请求。批量查找已有规则、Cookie 和审批记录，规则与 Cookie 同次提交。`AdminPage.vue` 清理失效预览并区分审批与同步。
- 更新 backend、crawler、frontend，无数据库迁移。后端回归见 `tests/test_proxy_routing.py` 和 `tests/test_yuedu_import.py`，前端构建后运行 `python tests/ux_regression.py`。

## 书源手动登录与书架探测

- 书源页只发起登录请求，没有显示远程浏览器。现在由 `ManualLoginDialog.vue` 管理截图、操作和关闭。后端 `manual_login.py` 校验发起人、账号和当前书源，串行处理同一窗口的操作，闲置 5 分钟后回收。会话仍在单个后端进程内。
- 旧版会用空输入测试 Cookie，把首页推荐当作个人书架，网络故障还可能触发自动登录。`cookies.py`、`bookshelf.py` 和 `cookie_health.py` 现在区分已保存的值、空书架、网络故障和明确拒绝登录的响应。具体用法见 [Cookie 指南](cookie-guide.md)。
- `transport.py`、`images.py`、`render.py` 和 `jsoup_shim.js` 将自动附加的 Cookie 限于书源同源地址。书架链接、书籍地址也按同源过滤。依赖不同域名的书源需要检查其实际登录和书架地址。
- 更新 backend、crawler 和 frontend，无数据库迁移。回归见 `tests/test_manual_login.py`、`tests/test_bookshelf_probe.py`、`tests/test_proxy_routing.py` 和前端 `tests/ux_regression.py`。

## 新书入库后等待搜索索引

- 2026-12-31 只读检查时，`engine_backlog()` 返回 16,184，统计范围包括所有索引的排队中和处理中任务。书籍队列中 12,890 个文档写入任务各提交 1 本书，另有 18 个设置任务。最早的书籍任务已等待近 25 小时。最近入库的 20 本书均未出现在书籍索引中。
- 全站同步曾逐本提交书籍并清空章节缓冲。现在 `crawl_index.py` 按目录页合并并发写入，按 ID 去重，达到批量上限或每 30 秒提交，结束、暂停和取消时提交剩余数据。章节仍在数据库提交后才加入缓冲。单本同步和手动导入保持直接提交。索引设置相同时跳过重复写入。
- 书库单条件书名、作者搜索在分页前合并引擎排名和数据库近期变动。范围依据书籍队列最早时间、缓存有效期和短暂缓冲确定，复用 `ix_books_updated_at`，保留分级、所有权、书源和小说漫画过滤。页面只在同一条浏览历史内恢复非空结果。正文、章节名、组合搜索、带标签过滤的查询和旧版 GET 搜索仍依赖引擎。
- 更新 backend、crawler、frontend 即可，无数据库迁移。已有队列继续处理，无需全量重建。在「设置 → 搜索索引」刷新可查看各索引未完成任务数、最早入队时间和最近更新时间。回归见后端 `test_search_recent.py`、`test_sync_service.py` 和前端 `tests/ux_regression.py`。

## 代理可用时的书源故障与重复同步

- NAS 只读检查中，backend 和 crawler 经同一代理访问 `example.com` 都返回 200，访问书源仓库却失败，其中一次报告自签名证书。`ProxyPanel.vue` 和 `source_repository.py` 增加可选的「对照测试」，按站点报告状态和证书问题。测试只从 backend 发起，未改变书源导入、代理和直连策略。
- `jsoup_shim.js` 以前把上游错误也报告为 200。现在返回实际最终状态，curl 传输失败时为 0。`js_runtime.py` 收到完整的请求失败响应后保留 Node 进程和会话。`transport.py` 和 `render.py` 在书源间隔结束后才申请共享浏览器名额，遇到明确验证页直接报告。`crawl_runner.py` 在成功同步书籍并保存断点后重置连续重试计数。
- 全站同步以前会重复提交没有变化的书。`sync.py`、`crawl_index.py` 和 `search_index.py` 先比对修改前后的数据，再批量核对索引，跳过一致的文档并合并零散章节更新。`search_recent.py` 在分页前排除不可见或失效的书名、作者命中。`routes/search.py` 将索引维护接口限制为管理员使用。
- 更新 backend、crawler 和 frontend，无数据库迁移。已有队列继续处理。回归覆盖 `test_proxy_routing.py`、`test_source_interval.py`、`test_crawl_queue.py`、`test_resync_quality.py`、`test_search_recent.py`、`test_search_rebuild_api.py` 和前端 `tests/ux_regression.py`。
