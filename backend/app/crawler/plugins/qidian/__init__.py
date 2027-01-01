from app.crawler.plugins.browser import BrowserPlugin
from .config import QidianConfig
from .crawler import QidianCrawler
from .parser import QidianParser


class QidianPlugin(BrowserPlugin):
    name = "qidian"
    crawler_type = QidianCrawler
    shelf_items = ".book-img-text li, .shelf-book-item"
    shelf_title = "h4, .book-title, a[data-bid]"

    def __init__(self):
        super().__init__(QidianConfig(), QidianParser())
