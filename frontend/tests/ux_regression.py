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
        self.requests = []
        self.saves = []
        self.errors = {}
        self.delay = {}
        self.sources = [SOURCE]
        self.progress = dict(book_id="b", chapter_id="c365", position=62, book_title=BOOK["title"],
                             chapter_number=365, chapter_title="第365章 山路", latest_chapter_number=520)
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
            "/auth/me": USER, "/auth/login": {"user": USER, "access_token": "fixture"},
            "/books/b": BOOK, "/books/b/chapters": CHAPTERS, "/books/b/sources": {"sources": []},
            "/sources": self.sources, "/books/favorites": [BOOK],
            "/books/home": {"total": 0, "latest": [], "sections": []},
            "/bookmarks": [dict(id="m", chapter_id="c24", chapter_title="第24章 旧信", position=75)],
            "/progress/b": self.progress, "/progress": [self.progress],
            "/bookshelf/favorites/b/groups": {"group_ids": ["g"]},
            "/sync/book": {"book_id": "b"},
        }.get(path, [])
        if path == "/progress" and req.method == "PUT":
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
        elif path == "/search/advanced":
            body = req.post_data_json
            term = body["conditions"][0]["value"]
            if term == "旧":
                await asyncio.sleep(0.55)
            hits = [] if term == "空" else [dict(type="book", id="b", title=term + "结果")]
            data = dict(total=len(hits), hits=hits)
        elif path == "/sources/search/stream":
            events = [{"type": "start", "total": 1},
                      dict(type="source", source_id="s", source_name="书源甲", error="超时", results=[]),
                      {"type": "done"}]
            return await route.fulfill(content_type="text/event-stream",
                                       body="".join(f"data: {json.dumps(e)}\n\n" for e in events))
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


async def main():
    assert (DIST / "index.html").exists(), "Run npm run build first"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            for test in (desktop_exit, reading, long_chapter, details, comic_page, session_recovery, search, shelf_and_import):
                await test(browser)
                print(f"PASS {test.__name__}")
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
