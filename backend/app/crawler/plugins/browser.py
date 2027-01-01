"""Shared behavior of the built-in Playwright plugins.

Each site defines its URL format, selectors and ID extraction. Browser state
and cookies belong to a single plugin instance.
"""

import re

from bs4 import BeautifulSoup, Tag

from app.crawler.base import RemoteBook, RemoteChapter, RemoteShelfBook
from app.crawler.playwright_crawler import PlaywrightCrawler


class BrowserBookParser:
    SELECTORS: dict[str, str]
    BOOK_PATTERN: str
    BASE_URL: str
    CHAPTER_TITLE: str
    FINISHED = ("wanjie", "wanben", "completed")

    def _fallback_id(self, url: str) -> str:
        return url.split("/")[-1]

    def _chapter_ref(self, item: Tag) -> tuple[Tag, str] | None:
        raise NotImplementedError

    def parse_book(self, html: str, url: str) -> RemoteBook:
        soup = BeautifulSoup(html, "lxml")
        s = self.SELECTORS
        title = self._text(soup, s["book_title"]) or "Unknown"
        author = self._text(soup, s["book_author"]) or "Unknown"
        desc = self._text(soup, s["book_description"])
        st = self._text(soup, s["book_status"]) or "ongoing"
        status = "completed" if any(w in st for w in self.FINISHED) else "ongoing"
        match = re.search(self.BOOK_PATTERN, url)
        book_id = match.group(1) if match else self._fallback_id(url)
        chapters = []
        for number, item in enumerate(soup.select(s["chapter_list"]), 1):
            ref = self._chapter_ref(item)
            if ref:
                link, chapter_id = ref
                chapters.append(RemoteChapter(
                    source_chapter_id=chapter_id,
                    title=link.get_text(strip=True),
                    url=self._abs(link.get("href", "")),
                    chapter_number=number,
                ))
        tags = self._tags(soup)
        return RemoteBook(source_book_id=book_id, title=title, author=author,
                          description=desc, status=status, chapters=chapters, tags=tags)

    def parse_chapter_content(self, html: str):
        soup = BeautifulSoup(html, "lxml")
        ce = soup.select_one(self.SELECTORS["chapter_content"])
        if ce is None:
            return "Untitled", ""
        for t in ce.find_all(["script", "style", "ins"]):
            t.decompose()
        paras = [p.get_text(strip=True) for p in ce.find_all(["p", "div"])
                 if len(p.get_text(strip=True)) > 5]
        if not paras:
            text = ce.get_text("\n", strip=True)
            paras = [p for p in text.split("\n") if p.strip()]
        te = soup.select_one(self.CHAPTER_TITLE)
        title = te.get_text(strip=True) if te else "Untitled"
        return title, "\n".join(paras)

    def _text(self, soup, sel):
        el = soup.select_one(sel)
        return el.get_text(strip=True) if el else None

    def _tags(self, soup):
        els = soup.select(self.SELECTORS["book_tags"])
        return list({el.get_text(strip=True) for el in els if el.get_text(strip=True)})

    @classmethod
    def _abs(cls, href, base=None):
        if base is None:
            base = cls.BASE_URL
        if href.startswith("http"):
            return href
        if href.startswith("//"):
            return "https:" + href
        return base + href if href.startswith("/") else base + "/" + href


class BrowserCrawler:
    book_path: str
    book_selector: str
    chapter_selector: str

    def __init__(self, config):
        self.config = config
        self._pw: PlaywrightCrawler | None = None
        self._cookie = ""

    async def _ensure_browser(self) -> PlaywrightCrawler:
        if self._pw is None:
            self._pw = PlaywrightCrawler(
                headless=self.config.headless,
                rate_limit=self.config.rate_limit,
                timeout=self.config.timeout,
            )
            await self._pw.start()
            if self._cookie:
                self._pw.set_cookie(self._cookie)
        return self._pw

    async def get_book_page(self, book_id: str) -> str:
        url = self.config.base_url + self.book_path.format(book_id)
        return await self.get_with_retry(url, self.book_selector)

    async def get_chapter_content(self, chapter_url: str) -> str:
        url = chapter_url if chapter_url.startswith("http") else self.config.base_url + chapter_url
        return await self.get_with_retry(url, self.chapter_selector)

    async def get_with_retry(self, url: str, wait_selector: str | None = None) -> str:
        """Generic page fetch with retry."""
        pw = await self._ensure_browser()
        return await pw.get_with_retry(url, wait_selector=wait_selector)

    def set_cookie(self, cookie: str) -> None:
        self._cookie = cookie
        if self._pw:
            self._pw.set_cookie(cookie)

    async def close(self) -> None:
        if self._pw:
            await self._pw.stop()
            self._pw = None


class BrowserPlugin:
    crawler_type: type[BrowserCrawler]
    shelf_items: str
    shelf_title: str

    def __init__(self, config, parser: BrowserBookParser):
        self.config = config
        self.parser = parser
        self.crawler: BrowserCrawler | None = None
        self._cookie = ""

    async def _ensure_crawler(self) -> BrowserCrawler:
        if self.crawler is None:
            self.crawler = self.crawler_type(config=self.config)
            if self._cookie:
                self.crawler.set_cookie(self._cookie)
        return self.crawler

    async def fetch_book(self, url: str) -> RemoteBook:
        crawler = await self._ensure_crawler()
        bid = re.search(self.parser.BOOK_PATTERN, url)
        if not bid:
            raise ValueError(f"Could not extract book ID from URL: {url}")
        book_id = bid.group(1)
        html = await crawler.get_book_page(book_id)
        return self.parser.parse_book(html, url)

    async def fetch_chapter_content(self, chapter: RemoteChapter) -> str:
        """Fetch and parse chapter content."""
        crawler = await self._ensure_crawler()
        html = await crawler.get_chapter_content(chapter.url)
        return self.parser.parse_chapter_content(html)[1]

    async def fetch_bookshelf(self, cookie: str) -> list[RemoteShelfBook]:
        self.set_cookie(cookie)
        crawler = await self._ensure_crawler()
        url = f"{self.config.base_url}/shelf"
        html = await crawler.get_with_retry(url)
        soup = BeautifulSoup(html, "lxml")
        books = []
        for item in soup.select(self.shelf_items):
            link = item.select_one("a")
            if not link:
                continue
            title_el = item.select_one(self.shelf_title)
            title = title_el.get_text(strip=True) if title_el else link.get_text(strip=True)
            href = link.get("href", "")
            books.append(RemoteShelfBook(
                source_book_id=href.rstrip("/").split("/")[-1],
                title=title,
                author="",
                url=href if href.startswith("http") else f"{self.config.base_url}{href}",
            ))
        return books

    async def update_book(self, url: str) -> RemoteBook | None:
        return await self.fetch_book(url)

    def set_cookie(self, cookie: str) -> None:
        self._cookie = cookie
        if self.crawler:
            self.crawler.set_cookie(cookie)

    async def close(self) -> None:
        if self.crawler:
            await self.crawler.close()
            self.crawler = None

    async def discover_books(self, url: str | None = None, page: int = 1) -> list[RemoteShelfBook]:
        """Catalog discovery is provided by the yuedu plugin."""
        return []

    async def auto_login(self, username: str, password: str) -> str | None:
        """Use the same proxy as the rest of the browser requests."""
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            return None
        try:
            from app.services.proxy_config import playwright_context_kwargs

            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True, args=["--no-sandbox"])
                context = await browser.new_context(**playwright_context_kwargs())
                page = await context.new_page()
                await page.goto(f"{self.config.base_url}/login", wait_until="networkidle", timeout=30000)
                await page.fill('input[name="username"], input[type="text"]', username)
                await page.fill('input[name="password"], input[type="password"]', password)
                await page.click('button[type="submit"], input[type="submit"]')
                await page.wait_for_timeout(3000)
                cookies = await page.context.cookies()
                await browser.close()
                if cookies:
                    cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                    self.set_cookie(cookie_str)
                    return cookie_str
        except Exception:
            pass
        return None
