import re

from app.crawler.plugins.browser import BrowserBookParser
from .config import QidianConfig


class QidianParser(BrowserBookParser):
    SELECTORS = {
        "book_title": "h1 em, .book-info h1 em, .book-name",
        "book_author": "a.writer, .book-info .writer",
        "book_description": "div.book-intro p, .intro, .book-desc",
        "book_status": "p.book-status, .tag-blue",
        "book_tags": "a.tag, span.tag-item, .tag-wrap a",
        "chapter_list": "#j-catalogWrap li, .catalog-content-wrap li",
        "chapter_link": "a",
        "chapter_content": "div.read-content, div#chapter-content",
    }

    BASE_URL = QidianConfig.base_url
    BOOK_PATTERN = r"/book/(\d+)"
    CHAPTER_TITLE = "h3.j_chapterName, .chapter-name, h2"

    def _chapter_ref(self, item):
        link = item.select_one(self.SELECTORS["chapter_link"])
        if not link:
            return None
        href = link.get("href", "")
        match = re.search(r"/(\d+)[./]?", href)
        return link, match.group(1) if match else href.rstrip("/").split("/")[-1].split(".")[0]
