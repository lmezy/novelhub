from app.crawler.plugins.browser import BrowserCrawler
from .config import QidianConfig


class QidianCrawler(BrowserCrawler):
    book_path = "/book/{}/"
    book_selector = ".book-info, .book-detail-wrap"
    chapter_selector = ".read-content, .main-text"

    def __init__(self, config: QidianConfig | None = None):
        super().__init__(config or QidianConfig())
