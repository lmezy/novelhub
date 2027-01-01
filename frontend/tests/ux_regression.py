"""Run after npm run build with Python Playwright and Chromium installed.

    python tests/ux_regression.py

Serve dist from memory-intercepted requests. No API, accounts or NAS are used.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import async_playwright, expect

DIST = Path(__file__).resolve().parents[1] / "dist"
ORIGIN = "http://127.0.0.1:53219"
READER = "/books/b/chapters/c365"
USER = dict(id="u", username="User", role="user", settings={}, non_r18_enabled=True)
BOOK = dict(id="b", title="远山来信", author_name="云舟", status="ongoing", is_favorite=True,
            updated_at="2026-01-01", tag_names=[], category_names=[], shelf_group_ids=["g"])
SOURCE = dict(id="s", enabled=True, name="书源甲", owner_id="u")
CHAPTERS = [dict(id=f"c{n}", chapter_number=n, title=f"第{n}章 山路", book_id="b")
            for n in range(1, 521)]


class Library:
    def __init__(self):
        self.user = USER
        self.approvals = []
        self.requests = []
        self.saves = []
        self.proxy = dict(enabled=False, http_proxy="", https_proxy="")
        self.proxy_checks = []
        self.proxy_comparisons = []
        self.check_result = dict(status_code=200, elapsed_ms=125, error=None)
        self.errors = {}
        self.delay = {}
        self.sources = [SOURCE]
        self.cookies = []
        self.credentials = []
        self.login_actions = []
        self.import_rows = []
        self.import_payloads = []
        self.tasks = []
        self.crawls = []
        self.failed_sources = set()
        self.book = BOOK
        self.alternates = []
        self.cover_updates = []
        self.favorites = [BOOK]
        self.groups = []
        self.home = {"total": 0, "latest": [], "sections": []}
        self.browse = []
        self.searches = []
        self.search_hits = None
        self.index_stats = {}
        self.syncs = []
        self.events = [
            {"type": "start", "sources": 1},
            dict(type="source", source_id="s", source_name="书源甲", error="超时", results=[]),
            {"type": "done"},
        ]
        self.progress = dict(book_id="b", chapter_id="c365", position=62, book_title=BOOK["title"],
                             chapter_number=365, chapter_title="第365章 山路", latest_chapter_number=520)
        self.recent = [self.progress]
        self.content = ("一封信从远山寄来，路边的灯已经亮了。" * 5 + "\n") * 90

    async def serve(self, route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "127.0.0.1":
            return await route.abort()
        if url.path == "/illustration.svg":
            return await route.fulfill(content_type="image/svg+xml",
                                       body='<svg xmlns="http://www.w3.org/2000/svg" width="120" height="200"/>')
        if not url.path.startswith("/api/"):
            file = (DIST / url.path[1:]).resolve()
            if not file.is_relative_to(DIST) or not file.is_file():
                file = DIST / "index.html"
            return await route.fulfill(path=file)

        path = url.path[4:]
        self.requests.append(path)
        args = parse_qs(url.query)
        if path in self.delay:
            await asyncio.sleep(self.delay[path])
        if path in self.errors:
            return await route.fulfill(status=self.errors[path], json={"detail": "暂时不可用"})

        data = {
            "/auth/me": self.user, "/auth/login": {"user": self.user, "access_token": "fixture"},
            "/source-changes": self.approvals,
            "/books/manual": dict(book_id="saved", created_chapters=1, index_error=True),
            "/books/b": self.book, "/books/b/chapters": CHAPTERS, "/books/b/sources": {"sources": self.alternates},
            "/sources": self.sources, "/books/favorites": self.favorites,
            "/cookies": self.cookies, "/credentials": self.credentials,
            "/yuedu/import": {"sources": self.import_rows, "status": "imported"},
            "/crawl/tasks": self.tasks,
            "/books/home": self.home, "/bookshelf/groups": self.groups,
            "/categories": [dict(id="urban", name="都市")],
            "/bookmarks": [dict(id="m", chapter_id="c24", chapter_title="第24章 旧信", position=75)],
            "/progress/b": self.progress, "/progress": self.recent,
            "/bookshelf/favorites/b/groups": {"group_ids": ["g"]},
            "/sync/book": {"book_id": "b"},
            "/search/index/stats": self.index_stats,
        }.get(path, [])
        if path == "/yuedu/preview":
            assert "cookie" not in req.post_data_json
            data = dict(count=len(self.sources), sources=self.sources)
        elif path == "/yuedu/import":
            self.import_payloads.append(req.post_data_json)
            if req.post_data_json["scope"] == "global" and self.user["role"] == "user":
                data = dict(status="pending_approval", imported=2, total=2, skipped=0)
        elif path == "/credentials/account/manual-login/start" or path.startswith("/manual-login/"):
            self.login_actions.append((path.split("/")[-1], req.post_data_json))
            data = dict(session_id="window", origin="https://b.example.org",
                        screenshot="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' "
                                   "width='1280' height='800'%3E%3C/svg%3E")
            if path.endswith("/finish"):
                self.cookies[0]["expired_at"] = None
        elif path == "/cookies/test":
            assert req.post_data_json == {"source": "beta", "cookie_data": ""}
            data = dict(status="unknown", message="无法确认 Cookie 是否有效")
        elif path == "/admin/proxy":
            if req.method == "PUT":
                self.proxy = req.post_data_json
            data = self.proxy
        elif path == "/admin/proxy/test":
            self.proxy_checks.append(req.post_data_json)
            self.proxy_comparisons.append(args.get("compare") == ["true"])
            data = self.check_result
        elif path == "/progress" and req.method == "PUT":
            data = req.post_data_json
            self.saves.append(data)
            self.progress.update(data)
        elif path.startswith("/chapters/"):
            number = int(path.split("/")[2][1:])
            data = dict(id=f"c{number}", total_length=len(self.content), hash=f"v{number}")
            if not path.endswith("/meta"):
                start = int(args.get("offset", [0])[0])
                stop = start + int(args.get("limit", [200000])[0])
                data.update(CHAPTERS[number - 1])
                data.update(offset=start, next_offset=stop if stop < len(self.content) else None,
                            content=self.content[start:stop])
        elif path in ("/sync/local", "/sync/local/scan", "/sync/local/direct", "/sync/local/import"):
            self.syncs.append((path, req.post_data_json))
            data = dict(book_id="fixture", books=[
                dict(path="/demo/" + title, title=title, chapter_count=1) for title in ("早春", "晚秋")
            ])
        elif path == "/books/b/cover":
            self.cover_updates.append(req.post_data_json)
            data = {"cover": None}
        elif path == "/books/b/sync":
            self.syncs.append(args)
            data = {"created_chapters": 1, "skipped_chapters": 2}
        elif path == "/sync/book":
            self.syncs.append(req.post_data_json)
        elif path == "/sync/bookshelf":
            source = req.post_data_json["source_id"]
            self.syncs.append(source)
            if source in self.failed_sources:
                return await route.fulfill(status=503, json={"detail": "请求超时"})
            data = dict(total=5)
        elif path == "/crawl/tasks" and req.method == "POST":
            self.crawls.append(req.post_data_json)
            data = dict(id=str(len(self.tasks)), status="completed", **req.post_data_json)
            self.tasks.append(data)
        elif path.startswith("/crawl/tasks/"):
            data = next(t for t in self.tasks if t["id"] == path.split("/")[3])
        elif path == "/books/browse":
            start, size = int(args.get("offset", [0])[0]), int(args["limit"][0])
            data = dict(items=self.browse[start:start+size], offset=start, limit=size, total=len(self.browse))
        elif path == "/search/advanced":
            body = req.post_data_json
            self.searches.append(body)
            if self.search_hits is not None:
                return await route.fulfill(json=dict(total=len(self.search_hits), hits=self.search_hits))
            term = body["conditions"][0]["value"]
            if term == "旧":
                await asyncio.sleep(0.55)
            hits = [] if term == "空" else [dict(type="book", id="b", title=term + "结果")]
            data = dict(total=len(hits), hits=hits)
            if term.startswith("分页"):
                page = body["offset"] // 40 + 1
                data = dict(total=81, hits=[dict(type="book", id="b", title=f"{term}结果{page}")])
        elif path == "/sources/search/stream":
            return await route.fulfill(content_type="text/event-stream",
                                       body="".join(f"data: {json.dumps(e)}\n\n" for e in self.events))
        elif path == "/sources/s/search":
            data = dict(total=1, results=[dict(source_id="s", source_name="书源甲", name="空山",
                                               url="https://example.invalid/1", in_library=False)])
        await route.fulfill(json=data)


@asynccontextmanager
async def open_page(browser, library, path, *, desktop=False, logged_in=True):
    width = 1366 if desktop else 390
    context = await browser.new_context(viewport={"width": width, "height": 844},
                                        is_mobile=not desktop, has_touch=not desktop, service_workers="block")
    await context.route("**/*", library.serve)
    if logged_in:
        await context.add_init_script("localStorage.setItem('novelhub_token', 'fixture')")
    page = await context.new_page()
    page.set_default_timeout(5000)
    exceptions = []
    page.on("pageerror", lambda e: exceptions.append(str(e)))
    try:
        await page.goto(ORIGIN + path)
        yield page
        assert not exceptions, exceptions
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        await context.close()


async def desktop_exit(browser):
    for delay in (0, 1500):
        lib = Library()
        lib.delay["/progress"] = 0.3
        async with open_page(browser, lib, READER, desktop=True) as page:
            await page.locator(".reader-content").wait_for()
            await page.evaluate("scrollTo(0, (document.documentElement.scrollHeight-innerHeight)*.37)")
            await page.wait_for_timeout(delay)
            await page.locator("header button").first.click()
            await page.get_by_text("继续阅读").first.click()
            await expect(page.locator("header")).to_contain_text("37%")
            assert [s["position"] for s in lib.saves] == [37], lib.saves


async def reader_appearance(browser):
    for desktop in (False, True):
        async with open_page(browser, Library(), READER, desktop=desktop) as page:
            if desktop:
                await page.locator(".reader-content").wait_for()
                button, host = "header button", ".reader-appearance-popover"
            else:
                await page.locator(".page-meta").wait_for()
                await page.locator(".reader-quick-action").last.click()
                button, host = ".reader-action-btn", ".reader-bottom-panel"
            await page.locator(button).filter(has_text="阅读外观").click()
            panel = page.locator(f"{host} .appearance-panel")
            await expect(panel).to_be_visible()
            sliders = panel.locator("input[type=range]")
            await expect(sliders).to_have_count(3)
            size = int(await sliders.first.input_value())
            await sliders.first.press("ArrowRight")
            await expect(panel.locator("output").first).to_have_text(f"{size + 1} px")


async def reading(browser):
    lib = Library()
    lib.errors["/chapters/c366/content"] = 503
    async with open_page(browser, lib, READER) as page:
        await page.locator(".page-meta").wait_for()
        await page.locator(".reader-quick-action").last.click()
        await page.locator(".reader-action-btn").nth(3).click()
        await page.get_by_text("滚动", exact=True).click()
        await expect(page.locator(".scroll-page-meta")).to_have_text("62%")
        await page.locator(".reader-action-btn").first.click()
        await expect(page.locator("button[aria-current=page]")).to_be_in_viewport()
        await expect(page.locator("input[type=search]")).to_be_in_viewport()
        await page.get_by_text("末章", exact=True).click()
        await expect(page.get_by_text("第520章 山路", exact=True)).to_be_in_viewport()
        await page.get_by_text("当前章", exact=False).first.click()
        await page.locator("button[aria-current=page]").click()
        await page.locator(".reader-quick-action").last.click()
        await page.locator(".reader-chapter-btn").last.click()
        await expect(page.get_by_role("alert")).to_be_visible()
        assert [s["position"] for s in lib.saves] == [62], lib.saves
        await page.get_by_text("返回上次阅读处", exact=True).click()
        await expect(page.locator(".scroll-page-meta")).to_have_text("62%")
        assert all(s["chapter_id"] == "c365" for s in lib.saves)
        await page.locator(".reader-quick-action").last.click()
        await page.locator(".reader-chapter-btn").last.click()
        await expect(page.get_by_role("alert")).to_be_visible()
        lib.errors.clear()
        await page.get_by_text("重试", exact=True).click()
        await expect(page.locator(".scroll-page-meta")).to_have_text("0%")
        assert page.url.endswith("/c366")


async def long_chapter(browser):
    lib = Library()
    lib.content = ("风吹过山路，天色渐渐暗了下来。🌙\n" * 30000)[:400000]
    lib.progress["position"] = 80
    async with open_page(browser, lib, READER) as page:
        await page.locator(".page-meta").wait_for()
        await page.wait_for_function("document.querySelector('.page-body').textContent.length > 360000")
        await page.locator(".reader-quick-action").last.click()
        await expect(page.locator(".reader-progress")).to_have_value("80")
        await page.locator(".reader-top-action").last.click()
        await page.locator(".reader-quick-action").first.click()
        await page.locator("#book-chapters").wait_for()
        assert lib.saves[-1]["position"] == 80


async def details(browser):
    lib = Library()
    lib.delay["/progress/b"] = 0.7
    async with open_page(browser, lib, "/books/b") as page:
        await expect(page.get_by_text("正在读取进度…")).to_be_disabled()
        await expect(page.get_by_text("继续阅读")).to_contain_text("365")
        await page.locator("a[href$='?position=75']").click()
        await page.locator(".page-meta").wait_for()
        await page.locator(".reader-quick-action").last.click()
        await expect(page.locator(".reader-progress")).to_have_value("75")


async def detail_actions(browser):
    lib = Library()
    lib.user = dict(USER, role="admin")
    lib.book = dict(BOOK, source_id="s")
    lib.alternates = [dict(id="b", is_current=True), dict(id="other", source_name="备用书源")]
    async with open_page(browser, lib, "/books/b") as page:
        def button(label):
            return page.get_by_role("button", name=label, exact=True)

        for action in (page.get_by_role("button", name="备用书源"), button("恢复书源封面")):
            await button("选择封面").click()
            await action.click()
            await expect(button("恢复书源封面")).to_have_count(0)
        assert lib.cover_updates == [{"source_book_id": "other"}, {}]

        await button("编辑").click()
        await page.evaluate("""() => {
            window.alert = () => {}
            window.confirm = () => false
        }""")
        await button("重新抓取正文").click()
        await button("重新同步").click()
        await expect(button("重新同步")).to_be_enabled()
        assert lib.syncs == [{}]
        await page.evaluate("window.confirm = () => true")
        await button("重新抓取正文").click()
        await expect(button("重新同步")).to_be_enabled()
        assert lib.syncs == [{}, {"refetch_content": ["true"]}]


async def comic_page(browser):
    lib = Library()
    lib.content = "![](/illustration.svg)\n" * 240
    lib.progress["chapter_hash"] = "v365"
    async with open_page(browser, lib, READER) as page:
        await expect(page.locator(".page-meta")).to_have_text("149 / 240")
        await page.touchscreen.tap(340, 370)
        await expect(page.locator(".page-meta")).to_have_text("150 / 240")
        await page.locator(".reader-quick-action").first.click()
        await page.get_by_text("继续阅读").click()
        await expect(page.locator(".page-meta")).to_have_text("150 / 240")
        assert lib.saves[-1]["position"] == 62


async def session_recovery(browser):
    lib = Library()
    lib.errors["/auth/me"] = 503
    async with open_page(browser, lib, READER) as page:
        await page.get_by_role("alert").wait_for()
        assert lib.requests == ["/auth/me"]
        assert await page.evaluate("localStorage.getItem('novelhub_token')") == "fixture"
        lib.errors.clear()
        await page.get_by_text("重试", exact=True).click()
        await page.locator(".page-meta").wait_for()
        assert page.url.endswith(READER)
    expired = Library()
    expired.errors["/auth/me"] = 401
    async with open_page(browser, expired, READER) as page:
        await page.locator("#login-username").wait_for()
        assert await page.evaluate("localStorage.getItem('novelhub_token')") is None
        assert parse_qs(urlsplit(page.url).query)["redirect"] == [READER]
    async with open_page(browser, Library(), READER, logged_in=False) as page:
        await page.locator("#login-username").fill("test")
        await page.locator("#login-password").fill("fixture")
        await page.locator("form button[type=submit]").click()
        await page.locator(".page-meta").wait_for()
        assert page.url.endswith(READER)


async def search(browser):
    lib = Library()
    async with open_page(browser, lib, "/books") as page:
        box = page.locator("input[type=search]").first
        for term in ("旧", "新"):
            await box.fill(term)
            await box.press("Enter")
            await page.wait_for_url(lambda url: parse_qs(urlsplit(url).query).get("q") == [term])
            await page.wait_for_timeout(80)
        await page.wait_for_timeout(600)
        await expect(page.get_by_role("heading", name="新结果", exact=True)).to_be_visible()
        await page.locator("main header a[href^='/novels']").click()
        await expect(box).to_have_value("新")
        await expect(page.get_by_role("heading", name="新结果", exact=True)).to_be_visible()
        assert lib.requests.count("/search/advanced") == 3
        await box.fill("空")
        await box.press("Enter")
        await page.get_by_text("用「空」搜书源").click()
        await expect(page.get_by_text("· 超时")).to_be_visible()
        await page.get_by_text("重试", exact=True).click()
        await page.locator("main").get_by_text("同步", exact=True).click()
        await page.get_by_text("打开", exact=True).click()
        await page.locator("#book-chapters").wait_for()
        await page.go_back()
        await expect(page.get_by_text("空山", exact=True)).to_be_visible()
        await expect(box).to_have_value("空")
        assert lib.requests.count("/sources/search/stream") == 1


async def search_after_import(browser):
    lib = Library()
    async with open_page(browser, lib, "/books") as page:
        box = page.locator("input[type=search]").first
        await box.fill("空")
        await box.press("Enter")
        await expect(page.get_by_text("用「空」搜书源")).to_be_visible()
        await box.fill("新")
        await box.press("Enter")
        await expect(page.get_by_role("heading", name="新结果", exact=True)).to_be_visible()
        lib.search_hits = [dict(type="book", id="b", title="空山新雨", matched_fields=["title"])]
        await box.fill("空")
        await box.press("Enter")
        await expect(page.get_by_role("heading", name="空山新雨", exact=True)).to_be_visible()
        assert len(lib.searches) == 3


async def passage_preview(browser):
    for layout in ("paged", "scroll", "desktop"):
        lib = Library()
        lib.progress["chapter_id"] = "c24"
        lib.content = ("山路很长，满山松树。\n" * 150 + "第一只青鸟飞过山谷。\n"
                       + "西边的云很低。\n" * 80 + "第二只青鸟停在窗前。\n" + "又下雨了。\n" * 40)
        lib.search_hits = [dict(type="chapter", id="c365", book_id="b", title="第365章 山路",
                                book_title=BOOK["title"], snippet="第一只青鸟飞过", matched_fields=["content"])]
        async with open_page(browser, lib, "/books?q=青鸟&field=content", desktop=layout == "desktop") as page:
            if layout == "scroll":
                await page.evaluate("localStorage.setItem('novelhub_page_mode','scroll')")
            # Editing the search field without submitting must not change the hit.
            await page.locator("main input[type=search]").first.fill("山路")
            preview = page.get_by_text("查看正文位置", exact=False)
            await preview.click()
            mark = page.locator("mark.reader-match")
            await expect(mark).to_have_text("青鸟")
            await expect(mark).to_be_in_viewport()
            await expect(page.get_by_role("status")).to_have_text("1 / 2")
            await page.get_by_label("上一个匹配").click()
            await expect(mark.locator("..")).to_contain_text("第二只")
            await expect(mark).to_be_in_viewport()
            await page.wait_for_timeout(1300)
            await page.get_by_text("返回结果", exact=False).click()
            await expect(preview).to_be_visible()
            assert not lib.saves and len(lib.searches) == 1
            await preview.click()
            await page.get_by_label("下一个匹配").click()
            await page.get_by_text("从这里读", exact=True).click()
            await expect(mark).to_have_count(0)
            await expect(page.get_by_text("第二只青鸟停在窗前。", exact=True)).to_be_in_viewport()
            await page.wait_for_timeout(350)
            assert lib.saves[-1]["chapter_id"] == "c365" and lib.saves[-1]["position"] > 60, lib.saves
            assert "青鸟" not in page.url and not await page.evaluate("history.state.readerFind")


async def find_in_chapter(browser):
    for desktop in (False, True):
        lib = Library()
        lib.content = "灯下的纸条写着 <A.+>。\n" + lib.content + "远山 <a.+>。\n"
        async with open_page(browser, lib, READER, desktop=desktop) as page:
            button = page.get_by_role("button", name="在本章中查找")
            await button.wait_for()
            if desktop:
                await page.keyboard.press("Control+f")
            else:
                await button.click()
            field = page.get_by_role("searchbox")
            await expect(field).to_be_focused()
            await field.fill("不存在")
            await expect(page.get_by_role("status")).to_have_text("未找到")
            await field.fill("<a.+>")
            mark = page.locator("mark.reader-match")
            await expect(mark).to_have_text("<A.+>")
            await field.press("Enter")
            await expect(mark).to_have_text("<a.+>")
            await expect(mark).to_be_in_viewport()
            await field.press("Shift+Enter")
            await expect(mark).to_have_text("<A.+>")
            await page.keyboard.press("Escape")
            await expect(field).to_have_count(0)
            await expect(mark).to_have_count(0)
            await page.get_by_text("书籍详情", exact=False).first.click()
            await page.locator("#book-chapters").wait_for()
            assert lib.saves and all(item["position"] == 62 for item in lib.saves), lib.saves


async def find_in_late_chunk(browser):
    lib = Library()
    lib.content = "晚风中，山路很长。\n" * 22000 + "云端只有一封信。\n"
    lib.search_hits = [dict(type="book", id="b", title=BOOK["title"], matched_fields=["content"],
                            matched_chapter=dict(id="c365", book_id="b", title="山路", snippet="云端只有一封信。"))]
    async with open_page(browser, lib, "/books?q=一封信&field=content") as page:
        await page.get_by_text("查看正文位置", exact=False).click()
        mark = page.locator("mark.reader-match")
        await expect(mark).to_have_text("一封信", timeout=12000)
        # Chromium's IntersectionObserver reports zero for distant transformed
        # columns. Check what a tap on the highlighted word actually hits.
        await page.wait_for_function("""() => {
          const mark = document.querySelector('mark.reader-match')
          const r = mark.getBoundingClientRect()
          return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2) === mark
        }""")
        await page.go_back()
        await page.locator("main h3").wait_for()
        assert not lib.saves


async def shelf_and_import(browser):
    lib = Library()
    lib.delay["/progress"] = 0.8
    async with open_page(browser, lib, "/") as page:
        card = page.locator("main article").first
        await card.wait_for()
        y = (await card.bounding_box())["y"]
        await expect(page.get_by_text("本章 62%", exact=True)).to_be_visible()
        assert abs(y - (await card.bounding_box())["y"]) <= 1
        assert "/books/b" not in lib.requests
        lib.errors["/books/b/favorite"] = 503
        await card.locator("button[title]").last.click()
        await expect(page.get_by_role("alert").or_(page.get_by_role("status"))).to_contain_text("书架更新失败")
        await expect(card).to_be_visible()
        lib.errors.clear()
        await card.locator("button[title]").last.click()
        await page.get_by_text("撤销", exact=True).click()
        await expect(card).to_be_visible()
    for sources, dest in [([], "/settings?tab=yuedu"), ([SOURCE], "/sync?view=start")]:
        lib = Library()
        lib.sources = sources
        async with open_page(browser, lib, "/books") as page:
            await expect(page.locator(f"main a[href='{dest}']")).to_be_visible()
    async with open_page(browser, Library(), "/sync?view=start&source=s") as page:
        await expect(page.locator("input[value=s]")).to_be_checked()
    lib = Library()
    lib.errors["/sources"] = 503
    async with open_page(browser, lib, "/sync?view=start") as page:
        await expect(page.get_by_text("书源加载失败")).to_be_visible()
        lib.errors.clear()
        await page.get_by_text("重试", exact=True).click()
        await expect(page.locator("input[value=s]")).to_be_visible()


async def shelf_filters(browser):
    lib = Library()
    lib.recent = [dict(lib.progress, book_id="z", book_title="新书", latest_chapter_number=365)]
    lib.groups = [dict(id="g", name="待读", show=True, count=3)]
    lib.favorites = [
        dict(BOOK, id="a", title="灯火", author_name="高原", progress=None),
        dict(BOOK, progress=lib.progress, custom_tags=[dict(id="t", name="旅途", count=1)]),
        dict(BOOK, id="z", title="新书", progress=lib.recent[0]),
    ]
    async with open_page(browser, lib, "/") as page:
        rows = page.locator("article")
        await expect(rows).to_have_count(3)
        await expect(rows.nth(1)).to_contain_text("第365章 山路")
        await expect(rows.nth(1)).to_contain_text("更新至第 520 章")
        await page.get_by_label("书架排序").select_option("title")
        await page.get_by_text("管理书架", exact=True).click()
        await page.get_by_text("全选", exact=True).click()
        await expect(page.get_by_text("已选 3 本")).to_be_visible()
        box = page.locator("input[type=search]")
        await box.fill("旅途")
        await expect(rows).to_have_count(1)
        await expect(page.get_by_text("已选 1 本")).to_be_visible()
        await box.fill("")
        await page.get_by_text("完成管理").click()
        progress = page.locator("select[aria-label=阅读进度]")
        await progress.select_option("unread")
        await expect(rows).to_have_count(1)
        await expect(rows).to_contain_text("灯火")
        await progress.select_option("more")
        await box.fill("云舟")
        await expect(rows).to_have_count(1)
        await rows.locator("h3 a").click()
        await page.locator("#book-chapters").wait_for()
        await page.go_back()
        await expect(box).to_have_value("云舟")
        await expect(progress).to_have_value("more")
        await expect(page.get_by_label("书架排序")).to_have_value("title")
        await box.fill("不存在")
        await page.get_by_text("清除筛选").click()
        await expect(rows).to_have_count(3)


async def library_browse(browser):
    lib = Library()
    lib.browse = [dict(BOOK, id=str(i), title=f"第{i}本") for i in range(27)]
    lib.browse[18] = BOOK
    lib.home = dict(total=27, latest=[BOOK] + lib.browse[:5],
                    sections=[dict(category_id="urban", category_name="都市", total=1, books=[BOOK])])
    async with open_page(browser, lib, "/books") as page:
        cards = page.locator("article")
        await expect(cards).to_have_count(7)
        await expect(page.get_by_text("最新入库", exact=True)).to_have_count(1)
        await expect(cards.nth(5).locator("h3")).to_be_in_viewport()
        await cards.first.locator("button[aria-pressed]").click()
        await expect(cards.last.locator("button[aria-pressed]")).to_have_attribute("aria-pressed", "false")
        await page.get_by_text("全部书籍", exact=True).click()
        await expect(cards).to_have_count(24)
        title = cards.nth(18).locator("h3 a")
        await title.evaluate("el => el.scrollIntoView({block: 'center'})")
        y = await page.evaluate("scrollY")
        assert y > 500
        await title.click()
        await page.locator("#book-chapters").wait_for()
        await page.go_back()
        await expect(cards).to_have_count(24)
        await expect(title).to_be_in_viewport()
        assert abs(await page.evaluate("scrollY") - y) <= 2
        await page.get_by_text("下一页", exact=True).click()
        await expect(cards).to_have_count(3)
        await expect(cards.first.locator("h3")).to_have_text("第24本")
        assert await page.evaluate("scrollY") == 0
        await page.get_by_text("筛选 +").click()
        await page.locator("select[aria-label=分类]").select_option("都市")
        await page.locator("select[aria-label=书源]").select_option("s")
        await page.get_by_text("筛选 −").click()
        await page.get_by_label("移除筛选「都市」").click()
        await page.wait_for_url("**/books?source=s")
        await page.get_by_label("移除筛选「书源甲」").click()
        await page.wait_for_url("**/books?all=1")


async def advanced_search(browser):
    lib = Library()
    async with open_page(browser, lib, "/books") as page:
        await page.get_by_text("高级搜索", exact=True).click()
        box = page.locator("#library-advanced-search input[type=search]")
        await box.fill("分页甲")
        await box.press("Enter")
        await expect(page.get_by_role("heading", name="分页甲结果1")).to_be_visible()
        await page.get_by_text("下一页", exact=True).click()
        await expect(page.get_by_role("heading", name="分页甲结果2")).to_be_visible()
        await page.locator("main header a[href^='/novels']").click()
        await expect(page.get_by_role("heading", name="分页甲结果1")).to_be_visible()
        assert lib.searches[-1]["kind"] == "novel"
        await page.get_by_text("高级搜索", exact=True).click()
        await expect(box).to_have_value("分页甲")
        await box.fill("分页乙")
        await box.press("Enter")
        await expect(page.get_by_role("heading", name="分页乙结果1")).to_be_visible()
        await page.go_back()
        await expect(page.get_by_role("heading", name="分页甲结果1")).to_be_visible()
        await page.go_back()
        await expect(page.get_by_role("heading", name="分页甲结果2")).to_be_visible()
        assert [q["offset"] for q in lib.searches] == [0, 40, 0, 0]


async def source_results(browser):
    lib = Library()
    lib.sources += [dict(SOURCE, id=str(i), name=f"书源{i}") for i in range(36)]
    lib.browse = [BOOK]
    # The stream carries source_id only on the group. The server can also
    # skip enabled sources that have no search rules.
    lib.events[1] = dict(type="source", source_id="s", source_name="书源甲", elapsed_ms=200,
                         results=[dict(name="晴山", url="https://example.invalid/b", in_library=False,
                                       sync_hint="listing-metadata")])
    async with open_page(browser, lib, "/books") as page:
        await page.get_by_text("书源搜索", exact=True).click()
        await page.locator("select[aria-label=按书源浏览]").wait_for()
        assert "/books/browse" not in lib.requests
        await page.locator("select[aria-label=按书源浏览]").select_option("s")
        await expect(page.locator("article")).to_have_count(1)
        assert lib.requests.count("/books/browse") == 1
        box = page.locator("input[type=search]").first
        await box.fill("山")
        await box.press("Enter")
        await expect(page.get_by_text("晴山", exact=True)).to_be_visible()
        await expect(page.get_by_text("上次搜索未完成")).to_have_count(0)
        await page.locator("main").get_by_text("同步", exact=True).click()
        await page.get_by_text("打开", exact=True).click()
        await page.locator("#book-chapters").wait_for()
        assert lib.syncs == [dict(source_id="s", url="https://example.invalid/b", sync_hint="listing-metadata")]
        await page.go_back()
        await expect(page.get_by_text("晴山", exact=True)).to_be_visible()
        assert lib.requests.count("/sources/search/stream") == 1
        assert lib.requests.count("/books/browse") == 1
        lib.delay["/sources/search/stream"] = 0.6
        await box.fill("雨")
        await box.press("Enter")
        await page.get_by_text("停止搜索", exact=True).click()
        await expect(page.get_by_text("已停止搜索", exact=False)).to_be_visible()
        await page.locator("select:has(option[value=one])").select_option("one")
        await box.fill("空")
        await box.press("Enter")
        await expect(page.get_by_text("空山", exact=True)).to_be_visible()
        await page.wait_for_timeout(650)
        await expect(page.get_by_text("晴山", exact=True)).to_have_count(0)
    lib.delay.clear()
    lib.sources = [dict(SOURCE, owner_id=None)]
    async with open_page(browser, lib, "/books") as page:
        await page.get_by_text("书源搜索", exact=True).click()
        box = page.locator("input[type=search]").first
        await box.fill("山")
        await box.press("Enter")
        await expect(page.get_by_text("全站书源的新书需由管理员同步。")).to_be_visible()
        await expect(page.locator("main").get_by_text("同步", exact=True)).to_have_count(0)


async def directory_recovery(browser):
    lib = Library()
    lib.errors["/books/b/chapters"] = 503
    async with open_page(browser, lib, "/books/b") as page:
        await expect(page.locator("h1")).to_have_text(BOOK["title"])
        await expect(page.get_by_role("alert")).to_contain_text("目录加载失败")
        lib.errors.clear()
        await page.get_by_text("重试加载目录", exact=True).click()
        await expect(page.get_by_text("继续阅读", exact=False)).to_contain_text("365")
        await page.get_by_text("目录", exact=True).click()
        await expect(page.locator("#book-chapters input")).to_be_in_viewport()
        assert lib.requests.count("/books/b") == 1
        lib.errors["/books/b/chapters"] = 503
        await page.get_by_text("继续阅读", exact=False).click()
        await page.locator(".page-meta").wait_for()
        await page.locator(".reader-quick-action").last.click()
        await page.locator(".reader-action-btn").first.click()
        dialog = page.get_by_role("dialog")
        await expect(dialog).to_contain_text("目录加载失败")
        lib.errors.clear()
        await dialog.get_by_text("重试", exact=True).click()
        await dialog.get_by_text("倒序", exact=False).click()
        await expect(dialog.locator("button[aria-current=page]")).to_be_in_viewport()
        await dialog.get_by_text("末章", exact=True).click()
        await expect(dialog.get_by_text("第520章 山路", exact=True)).to_be_in_viewport()
        await dialog.get_by_text("首章", exact=True).click()
        await expect(dialog.get_by_text("第1章 山路", exact=True)).to_be_in_viewport()
        field = dialog.locator("input[type=search]")
        await field.fill("79")
        await field.press("Enter")
        await page.wait_for_url("**/chapters/c79")
        await page.locator(".reader-quick-action").nth(1).wait_for()
        await page.locator(".reader-quick-action").last.click()
        await page.locator(".reader-action-btn").first.click()
        await dialog.get_by_text("书签", exact=False).first.click()
        lib.errors["/bookmarks/m"] = 503
        await dialog.locator("button[title=删除]").click()
        await expect(dialog.get_by_role("alert")).to_contain_text("书签更新失败")
        await expect(dialog.get_by_text("第24章 旧信")).to_be_visible()
        await page.keyboard.press("Escape")
        await expect(dialog).to_be_hidden()


def source_library():
    lib = Library()
    lib.sources = [
        dict(SOURCE, id="alpha", name="西山书局", url="https://a.example.org/?param=hidden"),
        dict(SOURCE, id="beta", name="西山阅读", url="https://b.example.org"),
        dict(SOURCE, id="east", name="东湖藏书"),
        dict(SOURCE, id="off", name="停用书源", enabled=False),
        dict(SOURCE, id="shared", name="共享书源", owner_id=None),
    ]
    lib.cookies = [dict(id="expired", source="beta", expired_at="2020-10-10T22:00:00")]
    return lib


async def manage_sources(browser):
    lib = source_library()
    async with open_page(browser, lib, "/settings?tab=sources") as page:
        name = page.get_by_placeholder("显示名称")
        await expect(name).to_have_count(0)
        box = page.get_by_role("searchbox")
        await box.fill("hidden")
        await expect(page.get_by_text("没有符合条件的书源")).to_be_visible()
        await box.fill("西山 A.EXAMPLE")
        await expect(page.get_by_text("西山书局", exact=True)).to_be_visible()
        await expect(page.get_by_text("西山阅读", exact=True)).to_have_count(0)
        await page.get_by_text("编辑", exact=True).click()
        await expect(name).to_have_value("西山书局")
        await expect(name).to_be_focused()
        await page.get_by_text("取消", exact=True).click()
        await box.fill("")
        filter_by = page.get_by_label("筛选书源")
        await filter_by.select_option("global")
        await expect(page.get_by_label("同步这个书源")).to_have_count(0)
        await filter_by.select_option("disabled")
        await expect(page.get_by_label("同步这个书源")).to_have_count(0)
        await filter_by.select_option("expired")
        await page.get_by_text("Cookie / 账号密码", exact=True).click()
        await expect(page.locator("input[type=datetime-local]")).to_have_value("2020-10-10T22:00")
        await page.get_by_label("同步这个书源").click()
        await expect(page.locator("input[value=beta]")).to_be_checked()
        await expect(page.get_by_role("checkbox")).to_have_count(1)
        assert not lib.crawls


async def manual_login(browser):
    lib = source_library()
    lib.credentials = [dict(id="account", source="beta", username="reader")]
    async with open_page(browser, lib, "/settings?tab=sources") as page:
        await page.get_by_role("searchbox").fill("西山阅读")
        await page.get_by_text("Cookie / 账号密码", exact=True).click()
        start = page.get_by_role("button", name="手动登录")
        dialog = page.get_by_role("dialog")
        await start.click()
        await expect(dialog).to_contain_text("https://b.example.org")
        image = dialog.get_by_role("img")
        await image.click()
        await expect(dialog.locator("fieldset")).to_be_enabled()
        action, coords = lib.login_actions[-1]
        assert action == "click" and abs(coords["x"] - 640) < 5 and abs(coords["y"] - 400) < 5
        await dialog.get_by_text("放大").click()
        assert await image.evaluate("el => el.width") == 1280
        assert await dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        await dialog.get_by_text("适应窗口").click()
        text = dialog.get_by_label("发送到选中的输入框")
        await text.fill("输入内容")
        await text.press("Enter")
        await expect(text).to_have_value("")
        assert lib.login_actions[-1] == ("type", {"text": "输入内容"})
        for button in ("Enter", "下滚", "刷新"):
            await dialog.get_by_text(button, exact=True).click()
        await expect(dialog.locator("fieldset")).to_be_enabled()
        assert [step[0] for step in lib.login_actions[-3:]] == ["key", "scroll", "screenshot"]
        save = dialog.get_by_role("button", name="保存 Cookie")
        lib.errors["/manual-login/window/finish"] = 400
        await save.click()
        await expect(dialog.get_by_role("alert")).to_contain_text("暂时不可用")
        lib.errors.clear()
        await save.click()
        await expect(dialog).to_have_count(0)
        await expect(page.locator("input[type=datetime-local]")).to_have_value("")
        assert lib.login_actions[-1][0] == "finish"
        await page.get_by_role("button", name="测试 Cookie").click()
        await expect(page.get_by_text("无法确认 Cookie 是否有效")).to_be_visible()

        # Escape, and cancelling while start is in flight, release both browsers.
        await start.click()
        await expect(dialog.get_by_role("img")).to_be_visible()
        await expect(dialog.get_by_label("发送到选中的输入框")).to_have_value("")
        async with page.expect_request("**/manual-login/window/cancel"):
            await page.keyboard.press("Escape")
        await expect(dialog).to_have_count(0)
        lib.delay["/credentials/account/manual-login/start"] = 0.4
        async with page.expect_request("**/manual-login/window/cancel"):
            await start.click()
            await dialog.get_by_text("取消").click()
        await expect(dialog).to_have_count(0)


async def preview_and_submit_import(browser):
    lib = source_library()
    async with open_page(browser, lib, "/settings?tab=yuedu") as page:
        url = page.get_by_label("书源 URL", exact=True)
        preview = page.get_by_role("button", name="预览", exact=True)
        await expect(preview).to_be_disabled()
        await url.fill("https://repo.test/old")
        await page.locator("#yuedu-cookie").fill("sid=fixture")
        await expect(page.get_by_text("本次列表中的每个书源", exact=False)).to_be_visible()
        await preview.click()
        await expect(page.get_by_text("预览：5 个书源")).to_be_visible()
        await url.fill("https://repo.test/new")
        await expect(page.get_by_text("预览：5 个书源")).to_have_count(0)
        lib.delay["/yuedu/preview"] = 0.35
        await preview.click()
        await url.fill("https://repo.test/changed")
        await expect(preview).to_be_enabled()
        await page.wait_for_timeout(450)
        await expect(page.get_by_text("预览：5 个书源")).to_have_count(0)
        await expect(page.get_by_role("alert")).to_have_count(0)
        sync = page.get_by_role("button", name="导入并同步", exact=False)
        await expect(sync).to_be_visible()
        await page.get_by_label("同时从分类", exact=False).uncheck()
        await expect(sync).to_have_count(0)
        await page.get_by_label("同时从分类", exact=False).check()
        await page.get_by_label("保存范围").select_option("global")
        await expect(sync).to_have_count(0)
        await expect(page.locator("#yuedu-cookie")).to_have_count(0)
        await page.get_by_role("button", name="提交全站书源审批").click()
        await expect(page.get_by_text("已提交 2 个全站书源", exact=False)).to_be_visible()
        assert len(lib.import_payloads) == 1 and "cookie" not in lib.import_payloads[0]
        assert "/yuedu/import-task" not in lib.requests


async def batch_import(browser):
    lib = source_library()
    lib.import_rows = [dict(id="alpha", status="imported"), dict(id="beta", status="updated"),
                       dict(id="east", status="skipped"), dict(id="off", status="updated")]
    lib.errors["/sources"] = 503
    async with open_page(browser, lib, "/settings?tab=yuedu") as page:
        await page.get_by_placeholder("书源 URL", exact=True).fill("https://example.invalid/list")
        await page.get_by_role("button", name="导入个人书源", exact=True).click()
        await expect(page.get_by_role("alert")).to_contain_text("书源加载失败")
        lib.errors.clear()
        await page.get_by_text("重试", exact=True).click()
        await expect(page.get_by_label("筛选书源")).to_have_value("import")
        await expect(page.get_by_text("已跳过", exact=True)).to_have_count(1)
        await page.get_by_text("去同步新增和更新的书源", exact=False).click()
        await expect(page.locator("input:checked")).to_have_count(2)
        assert not lib.crawls and lib.requests.count("/yuedu/import") == 1
        limit = page.get_by_label("书源发现页数")
        submit = page.get_by_text("导入书籍", exact=True)
        for invalid in ("", "-1", "1.5"):
            await limit.fill(invalid)
            await expect(submit).to_be_disabled()
        await limit.fill("0")
        await expect(submit).to_be_enabled()
        await limit.fill("3")
        await submit.click()
        await page.wait_for_url("**/sync?view=tasks", timeout=5000)
        assert lib.crawls == [dict(source=s, max_pages=3) for s in ("alpha", "beta")]
        await page.get_by_role("searchbox").fill("BETA")
        await expect(page.get_by_text("西山阅读", exact=True)).to_be_visible()
        await expect(page.get_by_text("西山书局", exact=True)).to_have_count(0)
        await expect(page.get_by_text("清理历史", exact=True)).to_have_count(0)
        await page.get_by_label("按任务状态筛选").select_option("failed")
        await expect(page.get_by_text("没有符合条件的任务", exact=False)).to_be_visible()
        await page.get_by_text("清除筛选", exact=True).click()
        await expect(page.get_by_text("清理历史", exact=True)).to_be_visible()


async def sync_selection(browser):
    lib = source_library()
    lib.failed_sources.add("alpha")
    async with open_page(browser, lib, "/sync?view=start") as page:
        rows = page.get_by_role("checkbox")
        await expect(rows).to_have_count(3)
        await page.locator("input[value=east]").check()
        box = page.get_by_role("searchbox")
        await box.fill("西山")
        await page.get_by_text("全选结果").click()
        await expect(page.get_by_text("已选 3 个书源", exact=True)).to_be_visible()
        await page.get_by_text("反选", exact=True).click()
        await expect(page.get_by_text("已选 1 个书源", exact=True)).to_be_visible()
        await box.fill("alpha")
        await page.get_by_text("全选结果").click()
        await page.get_by_text("查看全部已选", exact=False).click()
        await expect(rows).to_have_count(2)
        await expect(page.locator("input[value=east]")).to_be_checked()
        sync = page.get_by_text("导入个人书架", exact=True)
        await sync.click()
        await expect(page.get_by_text("已保留失败的书源", exact=False)).to_be_visible()
        await expect(rows).to_have_count(1)
        await expect(page.locator("input[value=alpha]")).to_be_checked()
        lib.failed_sources.clear()
        await sync.click()
        await expect(page.get_by_text("书架同步完成", exact=False)).to_be_visible()
        assert lib.syncs == ["east", "alpha", "alpha"]


async def sync_poll_recovery(browser):
    lib = source_library()
    lib.tasks = [dict(id="run", source="alpha", status="running")]
    lib.errors["/crawl/tasks/run"] = 503
    async with open_page(browser, lib, "/sync") as page:
        warning = page.get_by_role("alert")
        await expect(warning).to_contain_text("进度刷新中断")
        lib.errors.clear()
        lib.tasks[0]["status"] = "completed"
        await warning.get_by_text("重试").click()
        await expect(warning).to_have_count(0)
        await expect(page.locator("main section").last).to_contain_text("已完成")
        assert lib.requests.count("/crawl/tasks/run") == 2 and not lib.crawls


async def rating_approval(browser):
    lib = Library()
    lib.user = dict(USER, role="admin")
    lib.approvals = [
        dict(id="r", action="confirm_r18", source_id="s", source_data={"title": "远山来信"}),
        dict(id="d", action="delete", source_id="old"),
    ]
    async with open_page(browser, lib, "/settings?tab=approvals") as page:
        await expect(page.get_by_text("R18 冲突确认", exact=True)).to_be_visible()
        await expect(page.get_by_text("远山来信", exact=True)).to_be_visible()
        await expect(page.get_by_text("删除书源：s", exact=True)).to_have_count(0)
        await expect(page.get_by_text("删除书源：old", exact=True)).to_be_visible()


async def existing_source_scope(browser):
    lib = Library()
    lib.user = dict(USER, role="admin")
    async with open_page(browser, lib, "/settings?tab=sources") as page:
        await page.get_by_text("编辑", exact=True).click()
        scope = page.get_by_label("保存范围")
        await scope.select_option("global")
        warning = page.get_by_text("也会进入全局书库", exact=False)
        await expect(warning).to_be_visible()
        await scope.select_option("personal")
        await expect(warning).to_have_count(0)


async def local_import_modes(browser):
    lib = Library()
    lib.user = dict(USER, role="admin")
    async with open_page(browser, lib, "/settings?tab=add") as page:
        async def click(label):
            button = page.get_by_role("button", name=label, exact=True)
            await button.click()
            await expect(button).to_be_enabled()

        await page.get_by_placeholder("/app/storage/imports/书名").fill("  /demo  ")
        await click("导入本地书籍")
        await expect(page.get_by_text("fixture", exact=False)).to_be_visible()
        await click("扫描目录")
        await page.get_by_role("checkbox", name="晚秋", exact=False).check()
        await click("仅读取不导入")
        await click("批量导入所选")
        await click("导入全部")
        base = dict(path="/demo", is_r18=None)
        chosen = dict(base, book_paths=["/demo/晚秋"])
        assert lib.syncs == [
            ("/sync/local", base),
            ("/sync/local/scan", dict(base, max_depth=3)),
            ("/sync/local/direct", chosen),
            ("/sync/local/import", chosen),
            ("/sync/local/import", dict(base, book_paths=["/demo/早春", "/demo/晚秋"])),
        ]


async def saved_import_index_warning(browser):
    lib = Library()
    lib.user = dict(USER, role="admin")
    async with open_page(browser, lib, "/settings?tab=add") as page:
        await page.get_by_placeholder("书名", exact=True).fill("远山")
        await page.get_by_placeholder("## 第一章", exact=False).fill("## 第一章\n手动导入的正文")
        await page.get_by_role("button", name="保存书籍").click()
        await expect(page.get_by_role("alert")).to_contain_text("无需重复导入")
        assert lib.requests.count("/books/manual") == 1


async def index_queue(browser):
    lib = Library()
    lib.user = dict(USER, role="admin")
    lib.index_stats = dict(
        books=dict(documents=500, pending_tasks=123, is_indexing=False,
                   oldest_enqueued_at="2026-12-30T12:09:36Z", last_update="2026-12-30T12:09:44Z"),
        chapters=dict(documents=9820, pending_tasks=45, is_indexing=True,
                      oldest_enqueued_at="2026-12-30T11:58:50Z", last_update=None),
    )
    async with open_page(browser, lib, "/settings?tab=index") as page:
        await expect(page.get_by_text("未完成任务 123", exact=True)).to_be_visible()
        await expect(page.get_by_text("未完成任务 45", exact=True)).to_be_visible()
        await expect(page.get_by_text("最早入队")).to_have_count(2)
        lib.index_stats["books"].update(pending_tasks=0, oldest_enqueued_at=None)
        await page.get_by_role("button", name="刷新", exact=True).click()
        await expect(page.get_by_text("未完成任务 0", exact=True)).to_be_visible()
        await expect(page.get_by_text("最早入队")).to_have_count(1)
        assert "/search/index/rebuild" not in lib.requests


async def proxy_settings(browser):
    lib = Library()
    lib.user = dict(USER, role="admin")
    lib.errors["/admin/proxy"] = 503
    async with open_page(browser, lib, "/settings?tab=proxy") as page:
        save = page.get_by_role("button", name="保存", exact=True)
        await expect(page.get_by_role("alert")).to_contain_text("暂时不可用")
        await expect(save).to_have_count(0)
        lib.errors.clear()
        await page.get_by_role("button", name="重试", exact=True).click()
        check = page.get_by_role("button", name="测试代理", exact=True)
        await expect(check).to_have_count(0)
        await page.get_by_role("switch", name="启用代理").check()
        await check.click()
        assert not lib.proxy_checks
        await save.click()
        await expect(page.get_by_role("alert")).to_contain_text("至少一个代理地址")
        assert lib.requests.count("/admin/proxy") == 2
        direct = page.get_by_label("代理失败时允许直连")
        await expect(direct).to_be_checked()
        await direct.uncheck()
        address = page.get_by_label("HTTPS 代理", exact=True)
        await address.fill("http://127.0.0.1:7890")
        lib.delay["/admin/proxy/test"] = 0.3
        await check.click()
        await expect(save).to_be_disabled()
        await expect(address).to_be_disabled()
        await expect(page.get_by_text("HTTP 200")).to_be_visible()
        await expect(page.get_by_text("125 ms", exact=False)).to_be_visible()
        assert len(lib.proxy_checks) == 1 and not lib.proxy["enabled"]
        assert lib.proxy_comparisons == [False]
        assert lib.proxy_checks[0]["https_proxy"] == "http://127.0.0.1:7890"
        await address.fill("http://127.0.0.1:7891")
        await expect(page.get_by_text("HTTP 200")).to_have_count(0)
        lib.check_result = dict(status_code=None, elapsed_ms=17, error="connect")
        await check.click()
        await expect(page.get_by_role("alert")).to_contain_text("后端容器")
        await address.fill("http://127.0.0.1:7890")
        lib.check_result = dict(status_code=403, elapsed_ms=51, error=None)
        await check.click()
        await expect(page.get_by_text("HTTP 403")).to_be_visible()
        await expect(page.get_by_text("已收到 HTTP 错误响应", exact=False)).to_be_visible()
        assert not lib.proxy["enabled"]
        lib.check_result = dict(status_code=None, elapsed_ms=321, error="tls", tls_reason="self_signed",
                                reference=dict(status_code=200, elapsed_ms=89, error=None))
        compare = page.get_by_role("button", name="对照测试", exact=True)
        await compare.click()
        await expect(save).to_be_disabled()
        await expect(page.get_by_text("HTTP 200")).to_be_visible()
        await expect(page.get_by_text("自签名证书", exact=False)).to_be_visible()
        await expect(page.get_by_text("对照站点可访问", exact=False)).to_be_visible()
        assert lib.proxy_comparisons[-1] and not lib.proxy["enabled"]
        await direct.check()
        await expect(page.get_by_text("HTTP 200")).to_have_count(0)
        await expect(page.get_by_text("自签名证书", exact=False)).to_have_count(0)
        await direct.uncheck()
        lib.errors["/admin/proxy"] = 503
        await save.click()
        await expect(page.get_by_role("alert")).to_contain_text("暂时不可用")
        await expect(address).to_have_value("http://127.0.0.1:7890")
        await expect(direct).not_to_be_checked()
        lib.errors.clear()
        await save.click()
        await expect(page.get_by_text("代理设置已保存")).to_be_visible()
        assert lib.proxy["enabled"] and not lib.proxy["allow_direct_fallback"]
        await page.reload()
        await expect(address).to_have_value("http://127.0.0.1:7890")
        await expect(direct).not_to_be_checked()


async def main():
    assert (DIST / "index.html").exists(), "Run npm run build first"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            for test in (desktop_exit, reader_appearance, reading, long_chapter, details, detail_actions, comic_page, session_recovery,
                         search, search_after_import, passage_preview, find_in_chapter, find_in_late_chunk,
                         shelf_and_import, shelf_filters, library_browse, advanced_search,
                         source_results, directory_recovery, manage_sources, manual_login, preview_and_submit_import,
                         batch_import, sync_selection,
                         sync_poll_recovery, rating_approval, existing_source_scope, local_import_modes, saved_import_index_warning,
                         index_queue, proxy_settings):
                await test(browser)
                print(f"PASS {test.__name__}")
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
