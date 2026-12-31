# 爬取队列

全站同步任务存放在 `crawl_tasks`，由 crawler 容器的队列 worker 执行：按 `priority` 从高到低、
再按创建时间取任务。同一书源同时运行一个任务。不同书源默认最多同时运行 **13 个**。
`SYNC_WORKER_CONCURRENCY=0` 自动按 crawler 队列进程的连接池计算上限。
正数可进一步限制并行书源数，例如设为 `8` 时，其余任务会继续排队。

默认连接池可用 30 个连接，其中 4 个留给队列管理和状态写入。每个任务需要一个任务会话和至少一个独立的书籍会话。队列按本轮待启动的任务数分配剩余预算：
空队列同时收到 13 个不同书源时，每源逐本处理；收到 8 个时，每源最多并行 2 本；收到 2 个时，
每源最多并行 3 本。已运行任务保留其配额，后续任务在剩余预算内启动。书源请求间隔仍然生效。

## 队列挂了会自愈

队列循环（`backend/app/services/crawl_runner.py::_worker_loop`）有两层保护：

- **循环自己不死**：每轮循环体都在 `try/except Exception` 里，数据库抖一下只记一条
  `Crawl queue loop error; retrying:` 并退避 5 秒后继续轮询（`_LOOP_ERROR_BACKOFF_SECONDS`）。
  以前这里的 `_next_pending_tasks` 是裸调用，一次数据库故障就能让整个队列永久停摆。
- **挂了会被重启**：循环每轮写一次心跳文件（`backend/app/core/heartbeat.py`，默认
  `/tmp/novelhub_queue_heartbeat`）。crawler 容器的 PID 1（`crawler/app/main.py`）除了看子进程
  「退出了没」，还看心跳是否还新：超过 `SYNC_QUEUE_HEARTBEAT_TIMEOUT_SECONDS`（默认 300 秒；
  队列循环最多 2 秒一轮，所以只有真挂死会触发）没动就退出 → `restart: always` 重启容器 →
  启动时的 `_reset_stale_running_tasks()` 把控死在 `running` 的行改回 `pending` 重新跑。
  心跳文件写不进去时只打印一行警告并退回“只看子进程退出”，不会造成重启死循环。

> 2026-09-22 线上：数据库后端被信号 13（Broken pipe）打死，集群 reinitializing 24 秒。这次
> 抖动让队列循环的下一次轮询抛异常、协程直接结束，而 `asyncio.run` 的收尾又卡在一个不接受
> 取消的协程上——进程活着、CPU 0、队列一小时不消费任何任务，期间新建的两个任务一直显示
> 「排队」。上面两条就是针对它补的。

## 任务级看门狗（`SYNC_TASK_STALL_SECONDS`）

这是和上面**互不相干**的另一层：它盯的是任务行里的进度字段（`crawl_runner._progress_marker`），
60 分钟没变就把**那一个任务**判失败并释放队列槽位——队列本身照跑其它源。

所以这层只有在“进度证据足够细”时才是准的：

- 图片计数（`current_images_done` / `current_images_total`）在每张图开始下载前更新，见
  `sync._process_content_images` 的 `image_progress_cb`；
- 长篇书籍翻目录时更新 `current_toc_pages_done`，也会检查暂停或取消；
- YueDu 章节的分页计数（`current_content_pages_done`）在每个章节页面返回后更新；漫画画廊先
  遍历“下一页”再下载图片，避免整个画廊抓取期间任务行看起来停滞；
- 章节级进度不再只等第 10 次才写库：`_CHAPTER_PROGRESS_COMMIT_SECONDS`（30 秒）一到就写。

一个图集章节可能先逐页读取数百个画廊页面，再逐张保存图片；两阶段都可能耗时很久，
所以任务页现在显示章节页与图片计数，watchdog 也会根据这两个计数判断任务是否仍在推进。

## 能做什么

- 暂停排队中或运行中的任务；暂停发生在翻页/换书边界，worker 立刻空出来跑别的任务；
- 继续已暂停的任务（从保存的页继续，已下载章节按 URL 去重）；
- 取消排队 / 暂停 / 运行中的任务；
- 把任务置顶（`move-front`），插到其它排队任务前面。

想让新站点先跑：暂停当前任务 → 置顶新任务 → 新任务立即开始 → 之后再继续旧任务。

## API

```bash
curl -X POST http://localhost:8088/api/crawl/tasks \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"source":"yuedu_xxx","max_pages":20,"priority":0}'

curl -X POST http://localhost:8088/api/crawl/tasks/<task_id>/pause
curl -X POST http://localhost:8088/api/crawl/tasks/<task_id>/resume
curl -X POST http://localhost:8088/api/crawl/tasks/<task_id>/move-front
curl -X POST http://localhost:8088/api/crawl/tasks/<task_id>/cancel
```

字段说明与常见报错见 [full-site-sync.md](full-site-sync.md)。

## 重启后从哪里继续

每本书得到同步结果后，worker 会在同一次进度提交中保存当前页已处理的网址和累计计数。容器重启时，任务重新读取该页目录，按网址跳过已记录的书。目录顺序变化、末尾斜杠和页内锚点不影响匹配。若进程在一本书完成但进度尚未提交时退出，这本书可能再检查一次，已保存的正常章节会按增量规则跳过。

跨批次保留最近 32 个已完成目录页的地址集合摘要。遇到重复页时任务会结束，避免不限页数的任务反复排队。任务明细最多保留 200 条，优先保留整书失败和部分章节失败记录。中途强制退出时，当前批次的明细可能不完整，已提交的累计计数仍然保留。
