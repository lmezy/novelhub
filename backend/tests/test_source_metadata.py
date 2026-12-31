"""Book metadata from Legado detail cards, listings and stored source tags."""
from unittest.mock import AsyncMock

import pytest

from app.crawler.plugins.yuedu import YueduPlugin
from app.services.sync import SyncService


async def fetch_card(html, **rules):
    plugin = YueduPlugin({
        "bookSourceUrl": "https://example.test",
        "ruleBookInfo": {"name": ".title@text", **rules},
        "ruleToc": {"chapterList": ".chapters a", "chapterName": "@text", "chapterUrl": "@href"},
    })
    plugin._get = AsyncMock(return_value=html + """
      <h1 class="title">远山</h1>
      <div class="chapters"><a href="/book/8/1">第一章</a></div>""")
    return await plugin.fetch_book("https://example.test/book/8")


@pytest.mark.asyncio
async def test_category_menu_and_related_books_do_not_describe_the_current_work():
    # The page has a category menu with no <nav>. The rule can also match it.
    menu = "".join(f'<li><a href="/category/{i}">{label}</a></li>'
                   for i, label in enumerate(("言情", "都市", "玄幻", "游戏", "轻小说")))
    book = await fetch_card(f"""
      <meta name="keywords" content="远山在线阅读,远山最新章节,江南,全文免费阅读,追踪">
      <div class="sort"><ul>{menu}</ul></div>
      <aside><div>作者：邻书作者</div><a href="/tag/1">漫画</a></aside>
      <div class="detail">
        <div>作 者：<h2><a href="/author/2">江南</a></h2></div>
        <div>类别：悬疑小说</div>
        <div>最新：第一章</div>
        <div>更新时间：2026-09-09</div>
      </div>
      <div class="related-books"><div class="tags"><a>武侠</a></div>标签：穿越</div>
      <div class="comments"><div>标签：修仙</div></div>
    """, kind="a[href*='/category/']@text")
    assert book.author == "江南"
    assert set(book.tags) == {"悬疑小说", "追踪"}


@pytest.mark.asyncio
async def test_rule_author_wins_over_site_account_and_seo_but_not_recommendations():
    book = await fetch_card("""
      <meta name="author" content="管理员">
      <meta property="article:author" content="https://example.test/team">
      <meta name="description" content="作者：白日行舟最新章节全文免费阅读。">
      <aside><a class="writer">邻居</a></aside>
      <div class="info"><a class="writer">白日行舟 著</a></div>
      <div class="recommend"><a class="writer">小王</a></div>
      <div class="tags"><a>科幻</a><a>星际</a></div>
    """, author=".writer@text")
    assert book.author == "白日行舟"
    assert book.tags == ["科幻", "星际"]


@pytest.mark.asyncio
async def test_labelled_fields_stop_at_the_next_field_and_keep_a_short_pen_name():
    book = await fetch_card("""
      <meta name="author" content="投稿人">
      <div class="info">作者：竹 著　分類：武俠／仙俠　狀態：連載中　字數：12.3萬字</div>
      <div>標籤：＃冒險 #江湖 更新時間：2026-12-11</div>
    """, author=".info@text", kind=".info@text")
    assert book.author == "竹"
    assert book.tags == ["武俠", "仙俠", "冒險", "江湖"]


@pytest.mark.asyncio
async def test_structured_work_author_and_category_without_a_matching_rule():
    book = await fetch_card("""
      <meta property="og:novel:author" content="暂无">
      <meta property="og:novel:category" content="歷史">
      <meta name="author" content="站点账号">
      <script type="application/ld+json">{"@graph":[
        {"@type":"WebSite","author":{"name":"站点编辑"}},
        {"@type":"Book","name":"别的书","author":{"name":"别的作者"}},
        {"@type":"Book","name":"远山","author":[{"@type":"Person","name":"木林"}],"genre":["架空","歷史"]}
      ]}</script>
      <div class="tag-cloud"><a href="/tag/2">科幻</a></div>
    """)
    assert book.author == "木林"
    assert book.tags == ["歷史", "架空"]


@pytest.mark.asyncio
async def test_empty_credit_does_not_absorb_sidebars_and_keywords_keep_real_tags():
    book = await fetch_card("""
      <meta name="keywords" content="远山,作者：暂无,推理,BL,bl,1v1,18+">
      <div class="author">作者：</div>
      <aside><span class="author">错误署名</span></aside>
      <div class="tags"><span>懸疑</span><span>已完結</span></div>
    """, author=".author@text")
    assert book.author == "Unknown"
    assert book.tags == ["懸疑", "推理", "BL", "1v1", "18+"]


@pytest.mark.asyncio
async def test_adjacent_author_link_and_unlabelled_statistics():
    book = await fetch_card("""
      <div><span>作者：</span> <a href="/writer/8">shy li（著）</a></div>
      <div class="meta">科幻 / 重生 12.3万字 连载中</div>
    """, kind=".meta@text")
    assert book.author == "shy li"
    assert book.tags == ["科幻", "重生"]


@pytest.mark.asyncio
async def test_explore_uses_item_fields_before_the_listing_name():
    plugin = YueduPlugin({"bookSourceUrl": "https://example.test"})
    plugin.fetch_explore = AsyncMock(return_value=[{
        "bookUrl": "/book/8", "name": "远山", "author": "作 者：夏风 著\n更多",
        "kind": "分類：科幻 / 時空　作者：夏风　字數：6萬字", "exploreKind": "都市",
    }])
    book, = await plugin.discover_books()
    assert book.author == "夏风"
    assert book.tags == ["科幻", "時空"]


def test_sync_cleans_legacy_source_tags_without_losing_short_or_compound_genres():
    tags = SyncService._clean_sync_tags([
        "作者：小桥", "《远山》在线阅读", "远山全文免费阅读", "小桥 著", "书库",
        "10.3万字", "2026-11-19", "連載中", "日排行榜", "https://example.test", "null",
        "分类：都市 作者：其他人", "#推理#悬疑", "BL", "bl", "1v1", "137P", "小桥流水", "A/B/O",
    ], "远山", "小桥")
    assert tags == ["都市", "推理", "悬疑", "bl", "1v1", "137p", "小桥流水", "a/b/o"]
    assert SyncService._local_tags(["2026", "计划/一", "远山"], "远山", "小桥") == ["2026", "计划/一"]
