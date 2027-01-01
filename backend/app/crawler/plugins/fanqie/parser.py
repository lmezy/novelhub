import re

from app.crawler.plugins.browser import BrowserBookParser
from .config import FanqieConfig


class FanqieParser(BrowserBookParser):
    SELECTORS = {
        "book_title": "h1, .info-name, .book-name, .title",
        "book_author": ".author-name, .writer, .author, .info-writer a",
        "book_description": ".description, .book-desc, .intro, .info-desc",
        "book_status": ".tag, .info-status, .status",
        "book_tags": ".tag-item, .tag, .category-tag",
        "chapter_list": ".chapter-item, .catalog-item, .chapter-list a, .catalog a",
        "chapter_content": ".chapter-content, .article, .content, .reader-content",
    }

    BASE_URL = FanqieConfig.base_url
    BOOK_PATTERN = r"/page/(\d+)"
    CHAPTER_TITLE = "h1, h2, h3, .chapter-title, .title"
    FINISHED = (*BrowserBookParser.FINISHED, "finished")

    def _fallback_id(self, url: str) -> str:
        return super()._fallback_id(url.rstrip("/"))

    def _chapter_ref(self, item):
        link = item if item.name == "a" else item.select_one("a")
        href = link.get("href", "") if link else ""
        if not href.strip():
            return None
        match = re.search(r"/(\d+)", href)
        return link, match.group(1) if match else href.rstrip("/").split("/")[-1]
