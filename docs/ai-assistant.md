# AI 助手（问答 / 摘要 / 人物 / 时间线 / 划词 / RAG / 同步排错）

面向使用与排错。架构与历史根因见 [codex-handoff.md](codex-handoff.md) 第 18、20 节。

## 1. 配置（设置 → AI）

AI 配置存在数据库里（`app_settings`，键名 `ai_*`），改完立即生效，**不需要重建容器**。
环境变量只在后台没有填写对应字段时才作为兜底。

### 1.1 模型供应商（可以存多条）

「模型供应商」一栏保存多套配置，点一下即切换 —— DeepSeek 主力、本地 Ollama、别家代理线路
各存一条，不用每次重填 Key。列表里每条显示名称、提供方与模型，当前生效的那条标「使用中」，
右边可以**复制**（改一份不影响原来的）或**删除**（保存后生效）。

- 每一条 = 名称（备注用）+ 提供方 + 接口地址 + 模型 + API Key；点列表里的某一条，下面就是它的字段。
- **API Key 逐条加密**（AES-GCM），接口只回掩码与「是否已存」；换条目时输入框会清空，
  留空 = 不改这条的 Key，点「清除 Key」才是删掉它。
- **升级后第一次进来**：列表里会显示当前那套配置（提示「还没保存成供应商列表」）。
  点一次保存，它就变成第一个供应商，之后想加几条都可以。
- 存储在 `app_settings.ai_providers`（JSON）+ `ai_active_profile`（生效的那条 id）。
  **一旦存过列表，对话用的 provider / base_url / model / api_key 全部以列表为准**；
  没有列表时仍然是 `ai_provider` / `ai_base_url` / `ai_model` / `ai_api_key` 四个键
  （以及 `AI_*` 环境变量）说了算。
- 浏览器里缓存着旧前端（还在提交单套字段的那个版本）也不会写坏配置：它提交的
  provider / base_url / model / api_key 会落到**当前生效的那条**上。

「语义检索（RAG）→ 向量模型供应商」也可以保存多套配置。选中一套并保存即可切换，和对话供应商独立。
原来的向量配置会出现在列表第一条，首次保存时保留其密钥。每条可单独配置、复制或删除，复制时需要重新填写密钥。
专用向量供应商使用自己的密钥，本地 Ollama 可留空。选择「与对话模型相同」且留空向量地址和密钥时，会复用对话密钥。
若切换到输出不兼容的向量服务，先停止建索引，再用新配置重建已有章节向量和书库画像。

### 1.2 其它字段

| 字段 | 说明 |
|---|---|
| 启用 AI 功能 | 总开关。OpenAI 兼容且填了 Key 时默认开启 |
| 提供方 | OpenAI / DeepSeek / 通义千问 / Kimi / 智谱 / SiliconFlow / Ollama / Hermes / Claude / 自定义 |
| 模型 | 留空用提供方默认值（如 `deepseek-flash`、`qwen-plus`、`claude-3-5-haiku-latest`）；旁边的 **「拉取模型」** 会调 `{base}/models` 列出服务端真正提供的模型，点一下即填入 |
| 接口地址 | 留空用提供方默认值。OpenAI 兼容端点写到 `/v1` 即可，会自动补 `/chat/completions`；Claude 会自动补 `/v1/messages` |
| API Key | AES-GCM 加密入库，接口只回掩码；本地 Ollama 这类服务可以留空 |
| Temperature / 最大输出 token / 超时 / 上下文上限（字符） | 生成参数，对所有供应商生效 |
| 使用代理 | 走代理发请求。勾选后留空表示**复用爬虫代理**（设置 → 代理里的地址） |
| 向量模型供应商 | RAG 使用的向量服务，可单独保存多套，每套包含提供方、模型、接口地址和密钥 |
| 问答时使用语义检索 / 检索片段数 | 是否用 RAG、检索几个片段 |

**测试连接**会分别探测对话接口和向量接口，并显示：解析出的请求地址、是否走代理、耗时、
返回的模型名。报错信息会直接说明原因（Key 无效 / 404 模型名或路径错 / 429 限流 / 超时与代理）。
它测的是**已保存的生效供应商**，所以改完字段要先点「保存」。

### 常见提供方

| 提供方 | Base URL | 对话模型 | 向量模型 |
|---|---|---|---|
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-flash`（另有 `deepseek-v4-pro`） | 无（要 RAG 需另配向量提供方） |
| 通义千问 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` | `text-embedding-v3` |
| 智谱 GLM | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash` | `embedding-3` |
| SiliconFlow | `https://api.siliconflow.cn/v1` | `Qwen/Qwen2.5-7B-Instruct` | `BAAI/bge-m3` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` | `text-embedding-3-small` |
| Claude | `https://api.anthropic.com` | `claude-3-5-haiku-latest` | 无 |
| Ollama（本地） | `http://localhost:11434/v1` | `qwen2.5:7b` | `nomic-embed-text` |

NovelHub 在 NAS、Ollama 在另一台电脑时，向量接口地址填 `http://<电脑局域网IP>:11434/v1`。
Ollama 要监听局域网地址，Windows 入站规则可以仅放行 NAS。如果启用了 AI 代理，代理规则要让电脑的局域网 IP 直连。
使用书库画像时可装 `bge-m3`，保存向量配置后在「测试连接」确认模型返回 1024 维。

## 2. 阅读器里的用法

- 侧栏 **AI 助手**：四个标签页 —— 问答 / 摘要 / 人物 / 时间线。
  - 问答是流式的，边生成边显示；回答下方会标出用到的章节（RAG 模式标「语义检索」，
    否则标「当前章节附近」）；
  - 摘要可以选择章节范围、详细/简要、最多章节数；章节很多时会**等距抽样**并在结果里说明；
  - 人物 / 时间线返回结构化卡片；模型没吐 JSON 时会保留原始文本，不会丢结果。
- **选中正文**会浮出工具条：解释 / 翻译 / 润色 / 续写 / 问 AI。翻译可以在结果卡片里切换
  目标语言并重新生成；「问 AI」会把选中的文字带进侧栏提问。

提问的上下文优先取「你当前读到的章节」附近若干章；如果这本书建过 RAG 索引，
会先做语义检索，这样问很早之前的伏笔也能找到原文。

## 3. RAG 索引

**建索引有三种方式**（都只对**小说**有意义，漫画不需要向量）：

| 方式 | 入口 | 特点 |
|---|---|---|
| 按需逐本 | 设置 → AI → RAG 索引管理 → 输入书籍 ID → 建立索引 | 默认索引本书全部正文；要补齐此前截断的索引，勾选「重建已有索引」 |
| 打开即建 | 设置 → AI → 语义检索 → 「打开书籍时自动建索引」+ 保存 | 读者打开一本书就排队后台建；**每天最多 20 本**、队列最多 20 本、每本最多 300 片段、已建/漫画/无章节跳过 |
| 后台批量 | 设置 → AI → RAG 索引管理 → 「后台批量建索引」 | 只挑**还没有向量**的小说，按最近更新排序。默认 20 本、每本最多 400 片段；书籍和片段上限可分别设为 `0`，表示全部。页面关掉后仍会继续运行，可随时取消 |

每个向量请求最多处理 16 个正文片段，每个片段写入一条 JSONB 记录。1 024 维向量约占 20 KB，
350 万至 500 万片段约占 70 至 100 GB，并需要数十万次请求。填具体上限时，界面会估算空间和请求量。

后台任务状态保存在 `storage/.rag-jobs.json`，页面通过 `GET /api/rag/jobs/status` 显示进度。
取消会在当前书处理完后生效。任务取消、连续失败停止或中断后，未处理的书会从本次队列移除。
下一次批量建索引会重新选取符合条件的书并从零统计，错误详情可在任务卡片里展开。

```bash
TOKEN=<你的 JWT>
# 按需建索引（管理员）
curl -X POST "http://localhost:8088/api/rag/index/<BOOK_ID>?force=true" \
  -H "Authorization: Bearer $TOKEN"
# 后台批量（管理员，以下示例选择 20 本并索引它们的全部片段）
curl -X POST "http://localhost:8088/api/rag/batch" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"limit":20,"max_chunks":0,"scope":"unindexed"}'
# 批量进度 / 取消（管理员）
curl "http://localhost:8088/api/rag/jobs/status" -H "Authorization: Bearer $TOKEN"
curl -X POST "http://localhost:8088/api/rag/jobs/cancel" -H "Authorization: Bearer $TOKEN"
# 读者打开书籍时触发"打开即建"（任意可见该书的用户，返回排没排上及原因）
curl -X POST "http://localhost:8088/api/rag/auto/<BOOK_ID>" -H "Authorization: Bearer $TOKEN"
# 状态（普通用户，需可见该书）
curl "http://localhost:8088/api/rag/status/<BOOK_ID>" -H "Authorization: Bearer $TOKEN"
# 语义检索
curl -X POST "http://localhost:8088/api/rag/search" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"book_id":"<BOOK_ID>","query":"第一次见到她是在哪里","top_k":6}'
# 已建索引的书
curl "http://localhost:8088/api/rag/index?limit=50" -H "Authorization: Bearer $TOKEN"
```

单本同步建索引会反复调用向量接口，几百章的书可能需要一两分钟。手机端可用后台批量建索引，关闭页面后任务仍会继续。
单本 API 的 `max_chunks` 参数可以指定正整数上限，有正文片段被截断时，结果中的 `truncated` 为 `true`。

### 3.1 跨书找相似（书库画像）

想「看到一段情节，找其他类似的书」时用这个，它和上面的**按书 RAG 是两套索引**：

- 每本书最多生成 **4 条画像向量**，每段最多 900 字。从已有正文的章节分散取样，遇到缺失文件、重复正文或纯图片章节时会尝试候补章节。
  只有一个长章节的书会从开头到结尾分散取样。书名、作者、标签和简介只参与第一段的向量计算，命中时展示正文。
- 管理员在 **设置 → AI → RAG 索引管理 → 书库画像** 里构建。默认 2000 本，可输入更大的数量，填 `0` 会处理所有待建画像的书籍。
  后端升级到迁移 0042 后，普通构建会处理未建画像、旧版取样和模型名不同的书。可先填小批量验证，后续构建会跳过已更新的画像。
  同模型的旧画像在更新前仍可检索。若更换了模型权重但沿用同一模型名，请用构建 API 的 `force: true` 重建。
  任务在后台运行，可取消，页面每 4 秒刷新进度和已建总量。
- 从书籍详情页点 **「找相似」** 会以这本书为主。可以补充想重点匹配的情节，清空后搜索即可回到只按原书推荐。从导航进入则直接按输入的情节检索。
- **最近搜索**保留同一账号在当前浏览器提交过的最近 20 条描述。点选可回填编辑，点「清空记录」可删除。直接打开找相似页面会回填上一次的描述。
- 在同一标签页打开一本书再返回，会保留搜索内容、已加载的书籍和滚动位置。刷新页面会结束本次结果浏览。
- **全库关键词**检索当前账号可见的书籍资料和已建全文索引的章节。同一本书的章节先按书归并，每批在书籍和章节两个索引中各取最多 24 本，再合并去重。点击「加载更多关键词匹配」可继续向后翻。原文覆盖范围取决于同步和全文索引进度，以及每章索引字符数配置。
- **使用 AI 辅助找书**默认关闭，页面会记住选择。关闭时，文字搜索使用本地 Meilisearch 的书籍和章节索引。仅按书搜索会优先复用现有向量，也可以通过原书标签、简介等线索搜索。
- 开启 AI 后，例如输入「想看囚徒挑拨守卫，趁乱逃走，别靠武力」，搜索页会显示模型提炼的情节和排除条件。AI 模式把原话与提炼后的情节一起向量化。从某本书进入时，补充的情节在此模式中占主要权重。向量服务未配置或请求失败时会自动改用本地关键词搜索。
- AI 模式复用 **设置 → AI** 中当前启用的对话模型、代理和向量服务。首批最多调用两次对话模型，分别发送读者描述，以及描述与少量可见候选书的书摘、简介。「AI 核对书摘」展示可逐字对上的引文，其余候选会标出「画像相似」或「全库关键词」。点击「加载更多画像相似书」会核对下一批候选，可复用之前的描述分析和向量。对话模型未配置或调用失败时，页面会说明回退情况。
- 输入描述并开启 AI 时，若 0.7 秒后仍在搜索，页面会同时查询本地关键词索引，有命中就先展示，最终结果返回后更新列表。找相似对单次描述解析、向量化和书摘核对的等待上限分别为 20、12 和 40 秒，管理员配置的超时更短时取较短值。关键词搜索只为通过可见性筛选且将要展示的章节命中取书摘。搜索响应的 `Server-Timing` 头记录各检索步骤的耗时（毫秒）。
- 模型根据已有画像和章节索引取样检索。书里有某段情节，但候选书或对应段落没有被选中时，仍可能漏掉。只凭片段也无法确认全书都没有某个元素。已有画像可直接使用此模式。
- 要求向量模型输出 **1024 维**（bge-m3 / text-embedding-v3 / embedding-3），
  数据库要跑 **pgvector** 镜像（`pgvector/pgvector:pg17`），迁移 0040 会建
  `book_profiles` 表与 HNSW 索引。

```bash
TOKEN=<管理员 JWT>
# 构建（limit=0 处理所有符合条件的书籍）
curl -X POST "http://localhost:8088/api/rag/library/build" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"limit":500,"force":false}'
# 进度 / 取消
curl "http://localhost:8088/api/rag/library/status" -H "Authorization: Bearer $TOKEN"
curl -X POST "http://localhost:8088/api/rag/library/cancel" -H "Authorization: Bearer $TOKEN"
# 检索（普通用户）：文字，或按一本书找相似
# 带文字时可加 "use_ai":true 开启 AI 理解与书摘核对
curl -X POST "http://localhost:8088/api/rag/library/search" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"query":"主角被关在箱子里挑拨两派","top_k":12}'
curl -X POST "http://localhost:8088/api/rag/library/search" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"book_id":"<BOOK_ID>","top_k":12}'
```

迁移 0043 为新向量记录供应商、向量接口地址和模型名共同确定的标识。已有同模型名的旧画像可以继续找候选书。旧章节索引或不同服务的索引用正文匹配，新建且来源一致的章节索引可以直接比较向量。若服务在原地址、原模型名下更换了权重，需要重建索引。

- **按书搜索**会综合原书画像及分散抽取的最多 4 个已建章节片段。有可用向量时直接复用。原书只有旧章节索引时，会通过已配置的向量服务将抽取的原文向量化一次（每次搜索最多一批）。可选的补充描述使用一次额外的向量请求，普通搜索中原书占主要权重。
- **画像候选与排序**从读者可见的兼容画像中检索，排除原书与前面批次已经返回的画像候选。页面每批取 24 本，再从每本已建的章节向量索引按阅读顺序分散抽取最多 16 段调整排序。正文用词重合或兼容向量的相似度可以提高匹配分。有章节证据时展示该章的原文，只有画像的书保留画像分。
- **已有章节索引也能用于建画像**。构建时可复用来源一致且覆盖所选正文的章节向量；仅有兼容章节片段的书可以用这些片段生成画像。首段结合书籍元数据单独向量化。书籍有画像后即可作为全库候选。

要验证升级效果，可在重建前后用同一模型、同一账号搜索同一组情节，记录每次前五本里有几本符合情节，同时核对命中原文。

## 4. 同步报错诊断

失败的时候不用自己啃日志：**同步页 → 选中那个失败的任务 → 「AI 分析这次报错」**。
任务以 `failed` 或 `completed_with_errors` 结束时也会自动分析一次（**设置 → AI → 同步失败后自动
AI 分析**可以关；每个任务最多分析一次，手动「重新分析」才会重跑）。

它会基于这些证据给结论：任务级报错、逐书/逐章失败明细（按错误文本分组带样本）、该书源最近几次
任务、**该书源的登录状态**（有没有 Cookie、Cookie 的**名字**、保存/过期时间、有没有自动登录凭据；
**Cookie 的值不会发给模型**）、以及**书源规则 JSON 全文**。

> 规则 JSON 的 `header` 里看不到 cookie 字段是正常的（Cookie 存在 cookies 表里），
> 所以「有没有 Cookie」一律以证据里的「登录状态」一节为准 —— 见
> [codex-handoff.md](codex-handoff.md) 第 27 节。

输出四块：

| 输出 | 说明 |
|---|---|
| 分类 | 站点侧问题 / Cookie 问题 / 站点限速 / 代理与网络 / 书源配置问题 / 源站已删书 / 无法确定 |
| 结论 + 判断依据 | 一到两句结论，加上从证据到结论的推理 |
| 建议下一步 | 具体动作，例如「稍后重试」「去浏览器过验证后导入 Cookie」「检查代理」 |
| 建议修改书源配置 | 字段路径、当前值、建议值、理由、风险等级；**只有当分类是配置类问题时才有** |

### AI 能改配置吗？—— 只能提，不能改

- AI **从不直接写** `sources.config`。它提出的是补丁提案，必须点「**提交为待审批提案**」，
  然后到 **设置 → 审批** 里逐条看 diff（字段 / 当前值 / 建议值 / 理由 / 风险）后点「批准」，
  才会真正写入书源。「拒绝」则什么都不发生。
- 分类为**站点侧 / 代理 / 源站删书**时，服务端会**强制丢弃**模型给出的规则修改建议
  （即使模型硬要提），因为改规则解决不了这些故障，只会把好源改坏。
- 补丁只能落在 `config.*`（书源规则，深度合并，不会清掉其它规则）和
  `enabled` / `url` / `name` / `plugin_name` / `is_r18` / `sync_interval_seconds`
  这几个字段上；其它键一律忽略。
- 明确不做：自动导入或改写 Cookie、任何绕过验证码 / WAF / 登录限制的操作、自动改解析规则。

> 「站点限速」分类最常见的正确处置**不是**改规则，而是给这个书源配一个「同步间隔」
> （设置 → 书源 → 编辑 → 同步间隔，单位秒/请求；搬山人这类站点按站点说明填 60）。
> AI 也可以直接建议 `sync_interval_seconds` 的值，同样要你批准才生效。见
> [codex-handoff.md](codex-handoff.md) 第 21 节。

### 接口

```bash
TOKEN=<管理员 JWT>
# 分析（force=true 重跑）
curl -X POST "http://localhost:8088/api/ai/diagnose/<TASK_ID>" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{"force":true}'
# 读取已存结果（404 = 还没分析过）
curl "http://localhost:8088/api/ai/diagnose/<TASK_ID>" -H "Authorization: Bearer $TOKEN"
# 把建议转成待审批提案
curl -X POST "http://localhost:8088/api/ai/diagnose/<TASK_ID>/propose" \
  -H "Authorization: Bearer $TOKEN"
```

诊断接口都是管理员权限：回答里会引用书源规则原文。

**怎么读结论**：如果分类是站点侧/Cookie/限速/代理，按「建议下一步」处理，不要改规则；
如果分类是「书源配置问题」且建议里带具体字段，先看「当前值」那一栏——如果标了
「当前值与 AI 的说法不一致」，说明模型记错了原文，以你看到的当前值为准。

## 5. 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/ai/status` | 是否可用、用哪个模型、不可用原因 |
| POST | `/api/ai/chat` | 一次性问答（带 `sources`） |
| POST | `/api/ai/chat/stream` | 流式问答，SSE：`sources` / `delta` / `done` / `error` |
| POST | `/api/ai/summary` | 章节范围摘要（map-reduce） |
| POST | `/api/ai/person` | 人物识别 |
| POST | `/api/ai/timeline` | 时间线 |
| POST | `/api/ai/transform` | 划词：解释 / 翻译 / 润色 / 续写 / 自定义 |
| POST | `/api/ai/transform/stream` | 同上，流式（`start` / `delta` / `done` / `error`） |
| GET/PUT | `/api/admin/ai` | 读取 / 保存 AI 配置（管理员，不回显 Key）。PUT 可以带 `profiles`（整份供应商列表）+ `active_profile_id`；**带了 `profiles` 就是整表替换**，某条的 `api_key` 传掩码或干脆不传 = 保留它已存的 Key，传空串 = 清掉 |
| POST | `/api/admin/ai/test` | 连通性测试（管理员） |
| POST | `/api/admin/ai/models` | 拉取服务端可用模型列表（管理员） |
| GET | `/api/ai/diagnose/{task_id}` | 读取某次同步任务的 AI 诊断（管理员） |
| POST | `/api/ai/diagnose/{task_id}` | 分析该任务（管理员，`force` 重跑） |
| POST | `/api/ai/diagnose/{task_id}/propose` | 把建议转成待审批的书源修改提案（管理员） |

问答请求可以带 `chapter_number`（当前章）、`mode`（`auto` / `rag` / `window`）和 `history`
（最近 10 轮，用于追问）。

## 6. 排错

| 现象 | 原因 / 处理 |
|---|---|
| 侧栏显示「AI 还没有配置好」 | 设置 → AI 里启用并填 Key；点「测试连接」看具体原因 |
| HTTP 401 / 403 | Key 不对、没该模型权限，或填的是别家的 Key |
| HTTP 404 | Base URL 路径或模型名不对；对比「测试连接」里显示的请求地址 |
| `无法连接 AI 服务` | 国内直连 OpenAI / Anthropic 需要打开「使用代理」；代理地址填 mihomo 的混合端口 |
| HTTP 400 `The supported API model names are …` | **模型名写错了**。服务端会把自己接受的模型名列出来，前端会把这些名字做成按钮，点一下填进「模型」→ 保存 → 重新测试。也可以点「拉取模型」让服务列出全部可用模型。 |
| HTTP 429 | 限流或余额/配额不足，稍后重试 |
| 回答里说「给出的片段里没有提到」 | 该书没建 RAG 索引，只带了当前章节附近；建索引后再问 |
| 回答里混进英文的自我分析（`We need answer…`） | 旧版后端把思考模型的 `reasoning_content` 当成了正文（思考块本身没有 `content`）。升级后端后新回答干净；升级前落库的旧分析还会被 `prior_block()` 当参考资料带进提示，建议删掉（`DELETE /api/ai/insights/item/{id}`） |
| 摘要 / 人物 / 时间线报「AI 只输出了思考过程，没有产出正文」 | 模型是思考模型，思考把「最大输出 token」用完了（`finish_reason=length`、`content` 为空）。到 设置 → AI 把「最大输出 token」调到 **4096 以上**（供应商允许时越大越好），或换成不强制思考的模型 |
| 人物 / 时间线 / 摘要很久才回来 | 思考模型要先"想"再答：实测 6 章摘要约 1 分半、8 章人物 15 秒~3 分钟（取决于章节长度）。分析类请求的超时下限已放宽到 300 秒；嫌慢就换非思考模型或调小「最多章节数」 |
| RAG 相关报「需要一个支持向量化的服务」 | 向量提供方/模型没配；DeepSeek 不提供 embedding，需另选一个向量提供方 |
| 摘要只覆盖了一部分章节 | 超出「最多章节数」上限，结果里会标注「已等距抽样」 |
| 回答半天不出字 | 网关是否缓冲了 SSE：响应需要 `X-Accel-Buffering: no`，nginx 的 `/api` 需要 `proxy_buffering off`（仓库配置已带） |
| 同步页看不到「AI 分析这次报错」 | 该入口只对管理员显示；任务状态要是 `failed` 或部分失败 |
| 诊断结果里没有「建议修改书源配置」 | 正常：AI 判定为站点侧/代理/Cookie/删书类问题，改配置解决不了（服务端也会强制丢弃这类建议） |
| 诊断报「AI 功能未启用」 | 先去 设置 → AI 配好并「测试连接」通过 |
| AI 说「书源未配置 Cookie」，但设置 → 书源显示「已保存 Cookie」 | 旧版证据里没带 Cookie 状态，模型只能照着书源 JSON 的 `header` 猜（那里本来就不会有 cookie 字段）。现在证据会带 `## 登录状态（Cookie）`（只给 cookie **名字**与保存/过期时间，不给值），提示词也要求以它为准。**已存的那条诊断不会自愈**：在同步页对该任务点「重新分析」即可 |
| AI 说「已保存 Cookie」，可我还是被站点拦 | 已保存 ≠ 仍有效：拦截页/403/要登录时按「Cookie 可能已过期」处理 —— 在浏览器里重新过验证，再导入一次 Cookie；不是改书源规则 |
| 加了供应商、切过去却还是老模型在回答 | 列表改动要**点保存**才生效（`ai_active_profile` 是保存时才写的）；「测试连接」测的也是已保存的那条 |
| 删掉所有供应商之后，AI 又变回以前那套配置 | 正常：没有列表时 `ai_provider` / `ai_api_key` 等单套键（或 `AI_*` 环境变量）就是唯一来源。想彻底换掉，就留一条供应商别删 |
