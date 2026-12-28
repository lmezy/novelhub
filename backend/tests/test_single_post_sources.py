"""Regression fixtures for forum, blog, book-detail and paged reading rules."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.crawler.base import RemoteChapter
from app.crawler.plugins.yuedu import YueduPlugin
from app.crawler.plugins.yuedu.post import Article, article_chapters
from app.models.chapter import Chapter
from app.services.storage import chapter_markdown, text_digest
from app.services.sync import SyncService

URL = "https://books.example/post/128"


def post_plugin(html, name, content, **rules):
    p = YueduPlugin({
        "bookSourceUrl": "https://books.example",
        "ruleBookInfo": {"name": name, "author": "@css:meta[name=author]@content"},
        "ruleToc": {
            "chapterList": '@js:[{"name":book.name, "url":baseUrl}]',
            "chapterName": "name", "chapterUrl": "url",
        },
        "ruleContent": {"content": content, **rules},
    })
    p._get = AsyncMock(return_value=html)
    return p


@pytest.mark.asyncio
async def test_forum_subject_and_post_credit_win_over_poster_jsonld():
    html = """
    <head><meta name="author" content="代发账号">
    <script type="application/ld+json">{"@type":"Article","author":{"name":"代发账号"}}</script></head>
    <h1 class="main-title">【远山来信】（8-9）作者：林海</h1>
    <div id="content-section"><pre>#原创<br>【远山来信】（8-9）<br>作者：林海<br>
    第八章 在路上<br>天边的云散了。<br>第九章 山村<br>走过石桥，看到了灯。</pre></div>
    <aside>作者：隔壁书</aside>"""
    p = post_plugin(html, "@css:.main-title@text", r"@css:#content-section pre@text##\n{3,}##\n\n")
    book = await p.fetch_book(URL)
    assert book.title == "【远山来信】（8-9）"
    assert book.author == "林海"
    a, b = book.chapters
    assert [a.title, b.title] == ["第八章 在路上", "第九章 山村"]
    assert a.source_chapter_id == URL
    assert "天边的云散了。" in await p.fetch_chapter_content(a)
    assert "第九章" not in await p.fetch_chapter_content(a)
    assert await p.fetch_chapter_content(b) == "走过石桥，看到了灯。"
    p._get.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("byline,author", [("作者：云杉<br>", "云杉"), ("", "Unknown")])
async def test_forum_credits_come_from_work_and_never_an_unlabelled_submitter(byline, author):
    html = f"""<meta name="author" content="代发账号">
    <h1 class="main-title">远山来信</h1>
    <div id="content-section"><pre>{byline}小镇的早晨，细雨绵绵。</pre></div>"""
    p = post_plugin(html, ".main-title@text", "@css:#content-section pre@text")
    book = await p.fetch_book(URL)
    assert book.author == author
    assert book.submitter == "代发账号"
    assert await p.fetch_chapter_content(book.chapters[0]) == "小镇的早晨，细雨绵绵。"


@pytest.mark.asyncio
async def test_forum_keeps_an_explicit_work_author_rule():
    html = """<meta name="author" content="代发账号">
    <meta property="og:novel:author" content="云杉">
    <h1 class="main-title">远山来信</h1>
    <div id="content-section"><pre>小镇的早晨，细雨绵绵。</pre></div>"""
    p = post_plugin(html, ".main-title@text", "@css:#content-section pre@text")
    p.config["ruleBookInfo"]["author"] = "@css:meta[property='og:novel:author']@content"
    book = await p.fetch_book(URL)
    assert book.author == "云杉"
    assert book.submitter != book.author


@pytest.mark.asyncio
async def test_blog_removes_byline_after_paragraph_breaks_and_excludes_footer():
    html = """<div id="content"><div class="post"><h3 class="post-title">河畔</h3>
      <div class="post-body entry-content"><p>作者：小桥</p><p>第一章</p><p>桥下流水。</p><p>第二章</p><p>岸边花开。</p>
      </div></div><div class="pager">上一页 目录 下一页</div><aside>其他推荐</aside></div>"""
    p = post_plugin(html, "h3@text", "class.post-body@html||class.entry-content@html||body@html",
                    replaceRegex=r"##作者[：:].*?\n|广告")
    book = await p.fetch_book(URL)
    assert book.author == "小桥"
    assert [c.title for c in book.chapters] == ["第一章", "第二章"]
    assert [await p.fetch_chapter_content(c) for c in book.chapters] == ["桥下流水。", "岸边花开。"]


@pytest.mark.asyncio
async def test_article_paragraph_rule_ignores_related_posts_and_splits_standalone_headings():
    html = """<article><header><h1 class="entry-title">山雀</h1></header>
      <div class="entry-content"><p>第一回 初见</p><p>早晨的山雀落在窗前。</p>
      <p>第二回 回家</p><p>它飞回树上。</p></div></article>
      <aside><div class="entry-content"><p>作者：错误作者</p><p>其他文章</p></div></aside>"""
    p = post_plugin(html, "@css:h1.entry-title@text", r"@css:.entry-content p@text##The post[\s\S]*$##")
    book = await p.fetch_book(URL)
    assert book.author == "Unknown"
    assert [await p.fetch_chapter_content(c) for c in book.chapters] == ["早晨的山雀落在窗前。", "它飞回树上。"]


@pytest.mark.asyncio
async def test_book_author_link_before_an_advertising_description():
    p = YueduPlugin({
        "bookSourceUrl": "https://books.example",
        "ruleBookInfo": {"name": "h1@text", "author": "a[href*='/author/']@text"},
        "ruleToc": {"chapterList": ".catalog a", "chapterName": "@text", "chapterUrl": "@href"},
    })
    p._get = AsyncMock(return_value="""
    <meta name="description" content="《远山》作者：小桥阅读 享受午后阳光的时光，推荐好书">
    <h1>远山</h1><h2><a href="/author/1">小桥</a></h2>
    <div class="catalog"><a href="/read/1/1.html">第1章\t 日出</a></div>""")
    book = await p.fetch_book(URL)
    assert book.author == "小桥"
    assert book.chapters[0].title == "第1章 日出"


def reader_page(text, link, label):
    return f"""<div id="chapter-content"><p>{text}</p>
    <div class="controls"><a href="prev.html">上一章(←)</a><a href="/">目录</a>
    <a href="{link}">{label}(→)</a></div></div>"""


@pytest.mark.asyncio
async def test_numbered_pages_without_a_source_pager_join_and_stop_at_next_chapter():
    url = "https://books.example/segment/1/42.html"
    p = YueduPlugin({"bookSourceUrl": "https://books.example", "ruleContent": {"content": "#chapter-content@text"}})
    p._get = AsyncMock(side_effect=[
        reader_page("雨停以后，翻到下一页。", "42_2.html", "下一页"),
        reader_page("他在山坡上看到了晚霞。", "43.html", "下一章"),
    ])
    ch = RemoteChapter(url, "初晴", url, 1, next_url="https://books.example/segment/1/43.html")
    assert await p.fetch_chapter_content(ch) == "雨停以后，翻到下一页。\n他在山坡上看到了晚霞。"
    assert p._get.await_count == 2
    assert p._get.await_args.args[0] == "https://books.example/segment/1/42_2.html"


@pytest.mark.asyncio
async def test_inferred_pagination_rejects_a_duplicate_final_page():
    url = "https://books.example/segment/1/42.html"
    p = YueduPlugin({"bookSourceUrl": "https://books.example", "ruleContent": {"content": "#chapter-content@text"}})
    p._get = AsyncMock(side_effect=[
        reader_page("第一段重复了。", "?page=2", "下一页"),
        reader_page("第一段重复了。", "43.html", "下一章"),
    ])
    with pytest.raises(ValueError, match="分页.*相同"):
        await p.fetch_chapter_content(RemoteChapter(url, "初晴", url, 1))
    assert p._get.await_count == 2


@pytest.mark.asyncio
async def test_legacy_pager_and_old_single_chapter_are_refreshed_without_replacing_the_row():
    p = post_plugin("""<article><h1 class="entry-title">山雀</h1><div class="entry-content">
                    <p>第一回</p><p>晨雾。</p><p>第二回</p><p>北风。</p></div></article>""",
                    "h1@text", "@css:.entry-content p@text")
    remote = await p.fetch_book(URL)
    old = Chapter(id="stored", book_id="b", source_chapter_id=URL, chapter_number=1,
                  content_path="legacy.md", title="山雀")
    db = AsyncMock()
    db.scalars.return_value = SimpleNamespace(all=lambda: [old])
    svc = SyncService(db)
    svc.storage.read_chapter = lambda _: "#山雀\n\n" + "往日的故事。" * 8 + "\n没有了(←)\n目录\n下一页(→)\n"
    assert svc._stale_chapter_reason(old) == "pager"
    svc.storage.read_chapter = lambda _: "#山雀\n\n" + "往日的故事。" * 8
    refresh = {}
    ready = await svc._reconcile_chapter_ids("b", remote.chapters, refresh_rows=refresh)
    assert not ready and refresh == {URL: "stored"}
    db.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_pager_is_retried_only_when_a_replacement_is_available():
    db = AsyncMock()
    old = Chapter(id="c", book_id="b", title="山路", chapter_number=1, source_chapter_id=URL, content_path="old.md")
    db.scalars.return_value = SimpleNamespace(all=lambda: [old])
    svc = SyncService(db)
    svc.storage.read_chapter = lambda _: chapter_markdown(old.title, "远山的积雪。" * 10 + "\n上一章(←)\n目录\n下一页(→)")
    refresh = {}
    different = "https://elsewhere.example/segment/3"
    other = RemoteChapter(different, "松林", different, 2)
    await svc._reconcile_chapter_ids("b", [other], refresh_rows=refresh)
    assert not refresh
    await svc._reconcile_chapter_ids("b", [RemoteChapter(URL, "山路", URL, 1)], refresh_rows=refresh)
    assert refresh == {URL: "c"}
    db.delete.assert_not_awaited()


def test_embedded_catalogue_must_match_every_body_heading():
    lines = ["目录", "第一章 晨雾", "第二章 晚风", "第一章　晨雾", "清晨。", "第二章 晚风", "傍晚。"]
    article = Article("山路", "", lines)
    chapters = article_chapters(article, URL, article.title)
    assert [c.title for c in chapters] == ["第一章 晨雾", "第二章 晚风"]
    assert [c.inline_content for c in chapters] == ["清晨。", "傍晚。"]
    lines[2] = "第三章 远山"
    same, = article_chapters(article, URL, article.title)
    assert same.inline_content == "\n".join(lines)


@pytest.mark.asyncio
async def test_clean_title_still_repairs_an_old_blog_footer_once():
    body = "山中小路一直通往远处。" * 6
    article = Article("山路", "", [body])
    remote = article_chapters(article, URL, article.title)
    old = Chapter(id="c", book_id="b", title="山路", chapter_number=1, source_chapter_id=URL, content_path="old.md")
    db = AsyncMock()
    db.scalars.return_value = SimpleNamespace(all=lambda: [old])
    svc = SyncService(db)
    for extra in ("\n上一页\n下一页\n侧栏推荐", ""):
        stored = chapter_markdown(old.title, body + extra)
        old.hash = text_digest(stored)
        svc.storage.read_chapter = lambda _: stored
        refresh = {}
        ready = await svc._reconcile_chapter_ids("b", remote, refresh_rows=refresh)
        assert (ready, refresh) == ((set(), {URL: "c"}) if extra else ({URL}, {}))


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    "https://other.example/segment/1/42_2.html", "43.html", "42_3.html", "42.html",
])
async def test_ambiguous_pager_cannot_mix_in_another_chapter_or_save_a_partial(target):
    url = "https://books.example/segment/1/42.html"
    p = YueduPlugin({"bookSourceUrl": "https://books.example", "ruleContent": {"content": "#chapter-content@text"}})
    p._get = AsyncMock(return_value=reader_page("早春的山路。", target, "下一页"))
    with pytest.raises(ValueError, match="分页"):
        await p.fetch_chapter_content(RemoteChapter(url, "初晴", url, 1))
    p._get.assert_awaited_once()
