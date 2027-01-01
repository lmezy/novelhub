from app.crawler.plugins.browser import BrowserCrawler
from .config import FanqieConfig


class FanqieCrawler(BrowserCrawler):
    book_path = "/page/{}"
    book_selector = ".page-book, .book-info, .info"
    chapter_selector = ".chapter-content, .article, .content"

    def __init__(self, config: FanqieConfig | None = None):
        super().__init__(config or FanqieConfig())
