"""Single-post rules must not turn the page's sidebar into book data."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.crawler.plugins.yuedu import YueduPlugin
from app.crawler.plugins.yuedu.post import use_article_body
from app.models.chapter import Chapter
from app.services.sync import SyncService

URL = "https://example.org/post/18.html"


def test_scoped_script_and_paginated_rules_keep_their_own_parser():
    rule = "@js:result.substring(result.search(/内容/))"
    assert use_article_body({"content": rule})
    assert not use_article_body({"content": rule, "nextContentUrl": "a.next@href"})
    assert not use_article_body({"content": rule, "replaceRegex": "广告"})
    assert not use_article_body({"content": "@js:let t = doc.select('p'); t.substring(t.search(/内容/))"})


def plugin_for(body, title="雾中来信", content=None):
    plugin = YueduPlugin({
        "bookSourceUrl": "https://example.org",
        "ruleBookInfo": {"name": "h2@text||h1@text", "author": ""},
        "ruleToc": {
            "chapterList": '@js:[{"name":book.name || "正文","url":baseUrl}]',
            "chapterName": "name", "chapterUrl": "url",
        },
        "ruleContent": {"content": content or "@js:result.substring(result.search(/我|他|她/))"},
    })
    html = f"""<html><head><title>{title} - 图书站</title></head><body>
      <div class="navigation"><a href="/post/17.html">作者：邻居 (3/13)</a></div>
      <div id="content"><div class="post" id="post-18"><h2>{title}</h2>
      <div class="entry">{body}<center><script>ad()</script></center>
      <p class="postmetadata alt">分類 <a href="/category/new">其他</a></p></div></div></div>
      <aside><h2>分站</h2><h2>分類</h2><h2>最新文章</h2>
      <a href="/post/19.html">作者：站长</a></aside></body></html>"""
    plugin._get = AsyncMock(return_value=html)
    return plugin


@pytest.mark.asyncio
async def test_post_byline_scoped_and_clean_body():
    plugin = plugin_for("<p>作者：云舟（笔名）</p><p>雪<strong>下</strong>了。<br>我看到了灯。</p><p>全文完</p>")
    book = await plugin.fetch_book(URL)
    assert book.author == "云舟（笔名）"
    assert book.title == "雾中来信"
    chapter, = book.chapters
    assert chapter.source_chapter_id == URL
    assert chapter.title == book.title
    assert await plugin.fetch_chapter_content(chapter) == "雪下了。\n我看到了灯。\n全文完"
    plugin._get.assert_awaited_once()


@pytest.mark.asyncio
async def test_post_title_author_and_embedded_chapters():
    plugin = plugin_for("<p>第八章 启程</p><p>远山初雪。</p><p>第九章　到达</p><p>天光微亮。</p>",
                        "雾中来信 (1-20) 作者：水杉 (4/15)")
    book = await plugin.fetch_book(URL)
    assert book.author == "水杉"
    assert book.title == "雾中来信 (1-20) (4/15)"
    assert [ch.title for ch in book.chapters] == ["第八章 启程", "第九章 到达"]
    assert [ch.chapter_number for ch in book.chapters] == [1, 2]
    assert book.chapters[0].source_chapter_id == URL
    assert len({c.source_chapter_id for c in book.chapters}) == 2
    assert [await plugin.fetch_chapter_content(c) for c in book.chapters] == ["远山初雪。", "天光微亮。"]
    plugin._get.assert_awaited_once()


@pytest.mark.asyncio
async def test_neighbours_are_not_authors_or_chapters():
    plugin = plugin_for("<p>风停在窗外。</p><p>第一回说起这件事，我也没听懂。</p>")
    book = await plugin.fetch_book(URL)
    assert book.author == "Unknown"
    chapter, = book.chapters
    assert chapter.title == "雾中来信"
    assert (await plugin.fetch_chapter_content(chapter)).startswith("风停在窗外。")


@pytest.mark.asyncio
async def test_explicit_clean_content_rule_stays_authoritative():
    plugin = plugin_for("<p>旧版本</p><div class='story'>正确正文</div>", content=".story@text")
    book = await plugin.fetch_book(URL)
    assert book.author == "Unknown"
    chapter, = book.chapters
    assert chapter.title == book.title
    assert await plugin.fetch_chapter_content(chapter) == "正确正文"


@pytest.mark.asyncio
async def test_article_preserves_illustrations_and_removes_repeated_title():
    plugin = plugin_for(
        "<p>《远山》 作者：云舟 (2/3)</p><p>雪落无声。</p><img data-src='/page.png' alt='雪景'>"
        "<div class='ad'><img src='/ad.png'></div><p>灯火渐明。</p>",
        "《远山》 作者：云舟 (2/3)",
    )
    book = await plugin.fetch_book(URL)
    assert book.title == "远山 (2/3)"
    assert book.author == "云舟"
    assert await plugin.fetch_chapter_content(book.chapters[0]) == (
        "雪落无声。\n![雪景](https://example.org/page.png)\n灯火渐明。"
    )


@pytest.mark.asyncio
async def test_single_chapter_refresh_cannot_truncate_a_legacy_post():
    plugin = plugin_for("<p>第一章</p><p>雨声。</p><p>第二章</p><p>回家。</p>")
    chapter = Chapter(id="c", book_id="b", title="远山\n分类", source_chapter_id=URL)
    db = AsyncMock()
    db.get.side_effect = [chapter, SimpleNamespace(source_id="s", source_book_id=URL)]
    service = SyncService(db)
    service._book_plugin = AsyncMock(return_value=(None, plugin))
    service._book_url = lambda *_: URL
    with pytest.raises(ValueError, match="重新同步整本书"):
        await service.resync_chapter("c")
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_dirty_post_is_renewed_in_place_even_when_file_has_text():
    book = await plugin_for("<p>原文第一段。</p>").fetch_book(URL)
    existing = Chapter(id="saved", book_id="b", source_chapter_id=URL,
                       chapter_number=1, title="雾中来信\n分站\n分類\n最新文章")
    db = AsyncMock()
    db.scalars.return_value = SimpleNamespace(all=lambda: [existing])
    service = SyncService(db)
    service._stale_chapter_reason = lambda *a, **k: ""
    refresh = {}
    ready = await service._reconcile_chapter_ids("b", book.chapters, refresh_rows=refresh)
    assert not ready and refresh == {URL: "saved"}
    db.delete.assert_not_awaited()
