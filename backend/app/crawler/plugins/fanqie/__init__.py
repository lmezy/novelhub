from app.crawler.plugins.browser import BrowserPlugin
from .config import FanqieConfig
from .crawler import FanqieCrawler
from .parser import FanqieParser


class FanqiePlugin(BrowserPlugin):
    name = "fanqie"
    crawler_type = FanqieCrawler
    shelf_items = ".shelf-item, .book-item, .book-card"
    shelf_title = ".title, .book-title, h3"

    def __init__(self):
        super().__init__(FanqieConfig(), FanqieParser())
