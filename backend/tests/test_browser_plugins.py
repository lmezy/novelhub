"""Exercise the built-in browser plugins with local pages and a fake browser."""

from unittest.mock import AsyncMock, Mock

import pytest

from app.crawler.plugins.fanqie import FanqiePlugin
from app.crawler.plugins.qidian import QidianPlugin


@pytest.fixture(params=[FanqiePlugin, QidianPlugin])
def plugin(request):
    return request.param()


@pytest.mark.asyncio
async def test_book_and_chapter_requests(plugin):
    fanqie = plugin.name == "fanqie"
    base = plugin.config.base_url
    path = "/page/123" if fanqie else "/book/123/"
    metadata = (
        '<h1>书名</h1><span class="author-name">作者</span><div class="tag">finished</div>'
        '<div class="catalog"><a>无链接</a><a href="/read/42">第一章</a></div>'
        if fanqie else
        '<h1><em>书名</em></h1><a class="writer">作者</a><p class="book-status">wanben</p>'
        '<ul id="j-catalogWrap"><li></li><li><a href="/read/42.html">第一章</a></li></ul>'
    )
    container = "article" if fanqie else "read-content"
    content = f'<div class="{container}"><script>alert(1)</script><p>第一段测试正文</p></div>'
    plugin.set_cookie("sid=1")
    crawler = await plugin._ensure_crawler()
    assert crawler._cookie == "sid=1"
    crawler._pw = browser = Mock(get_with_retry=AsyncMock(side_effect=[metadata, content]), stop=AsyncMock())

    book = await plugin.fetch_book(base + path + "?from=test")
    assert (book.title, book.author, book.status, book.source_book_id) == ("书名", "作者", "completed", "123")
    first, = book.chapters
    assert (first.source_chapter_id, first.title, first.chapter_number) == ("42", "第一章", 2)
    assert await plugin.fetch_chapter_content(first) == "第一段测试正文"
    book_call, chapter_call = browser.get_with_retry.await_args_list
    assert book_call.args == (base + path,)
    assert chapter_call.args == (base + ("/read/42" if fanqie else "/read/42.html"),)
    assert book_call.kwargs["wait_selector"] == (
        ".page-book, .book-info, .info" if fanqie else ".book-info, .book-detail-wrap"
    )
    assert chapter_call.kwargs["wait_selector"] == (
        ".chapter-content, .article, .content" if fanqie else ".read-content, .main-text"
    )
    with pytest.raises(ValueError, match="Could not extract book ID"):
        await plugin.fetch_book(base + "/invalid")
    await plugin.close()
    browser.stop.assert_awaited_once()
    assert plugin.crawler is None


@pytest.mark.asyncio
async def test_shelf_login_and_site_specific_fallbacks(plugin):
    fanqie = plugin.name == "fanqie"
    css = "shelf-item" if fanqie else "shelf-book-item"
    heading = "h3" if fanqie else "h4"
    shelf = f'<div class="{css}"><a href="/books/9/">link</a><{heading}>我的书</{heading}></div>'
    crawler = await plugin._ensure_crawler()
    crawler.get_with_retry = AsyncMock(return_value=shelf)
    item, = await plugin.fetch_bookshelf("sid=2")
    crawler.get_with_retry.assert_awaited_once_with(plugin.config.base_url + "/shelf")
    assert crawler._cookie == "sid=2"
    assert (item.source_book_id, item.title, item.url) == ("9", "我的书", plugin.config.base_url + "/books/9/")
    book = plugin.parser.parse_book('<span class="tag-blue">finished</span>', "/unknown/")
    assert book.source_book_id == ("unknown" if fanqie else "")
    assert book.status == "ongoing"
    assert plugin.parser.parse_chapter_content("") == ("Untitled", "")
    assert plugin.parser._abs("//cdn/image.jpg") == "https://cdn/image.jpg"
