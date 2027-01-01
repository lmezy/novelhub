"""Book metadata from Legado detail cards, listings and stored source tags."""
import json
from pathlib import Path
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


@pytest.mark.asyncio
async def test_detail_init_keeps_all_three_fields_on_the_selected_card():
    book = await fetch_card("""
      <section><b class="pen">邻书署名</b><i class="topic">游戏</i><img src="/other.jpg"></section>
      <section id="main"><b class="pen">作者：小雨 著</b>
        <i class="topic">都市</i><i class="theme">成长</i>
        <img src="/static/loading.gif" data-original="../images/8.jpg"></section>
    """, init="@css:#main", author=".pen@text", kind="@css:.topic@text&&@css:.theme@text",
                            coverUrl="img@src")
    assert book.author == "小雨"
    assert book.tags == ["都市", "成长"]
    assert book.cover_url == "https://example.test/images/8.jpg"


@pytest.mark.asyncio
async def test_cover_and_credit_ignore_related_cards_and_use_structured_book_data():
    book = await fetch_card("""
      <meta property="og:image" content="/images/logo.png">
      <aside><img class="cover" src="/covers/other.jpg"></aside>
      <script type="application/ld+json">{"@graph":[
        {"@type":"Book","name":"别书","image":"/cover/9.jpg"},
        {"@type":["Book","CreativeWork"],"name":"远山","author":{"name":"南风"},
         "keywords":["远山","悬疑","冒险"],"image":[{"url":"//cdn.test/static/8.webp"}]}
      ]}</script>
    """, coverUrl="img@src")
    assert book.author == "南风"
    assert book.tags == ["悬疑", "冒险"]
    assert book.cover_url == "https://cdn.test/static/8.webp"


@pytest.mark.asyncio
async def test_detail_metadata_in_adjacent_cells_and_lazy_cover():
    book = await fetch_card("""
      <meta property="og:image" content="/img/nopic.jpg">
      <table><tr><th>作 者</th><td>江南 著</td><th>分類：</th><td>推理</td></tr></table>
      <div><b>标签：</b><a>悬疑</a><a>密室</a><span>状态：连载中</span></div>
      <div class="cover"><img data-lazy-src="/img/8.jpg" src="data:image/gif;base64,abc"></div>
      <div class="related"><img src="/covers/other.jpg"></div>
    """)
    assert book.author == "江南"
    assert book.tags == ["推理", "悬疑", "密室"]
    assert book.cover_url == "https://example.test/img/8.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize("init", ["$.data", "@json:$.data"])
async def test_json_init_preserves_typed_author_and_tags(init):
    plugin = YueduPlugin({
        "bookSourceUrl": "https://example.test",
        "ruleBookInfo": {"init": init, "name": "$.title", "author": "$.authors",
                         "kind": "$.tags", "coverUrl": "$.pic"},
        "ruleToc": {"chapterList": "$.toc", "chapterName": "$.title", "chapterUrl": "$.url"},
    })
    plugin._get = AsyncMock(return_value="""{
      "data":{"title":"远山","authors":[{"authorName":"林海"}],
              "tags":[{"tagName":"探险"},{"name":"悬疑"}],"pic":"../static/8.jpg"},
      "toc":[{"title":"第一章","url":"/book/8/1"}]}""")
    book = await plugin.fetch_book("https://example.test/book/8")
    assert (book.title, book.author, book.tags) == ("远山", "林海", ["探险", "悬疑"])
    assert book.cover_url == "https://example.test/static/8.jpg"


@pytest.mark.asyncio
async def test_explore_cover_uses_catalog_base_and_retains_card_metadata():
    plugin = YueduPlugin({
        "bookSourceUrl": "https://example.test",
        "ruleExplore": {"bookList": "li", "name": "a@text", "bookUrl": "a@href",
                        "author": "b@text", "kind": "i@text", "coverUrl": "img@src"},
    })
    plugin._get = AsyncMock(return_value="""
      <li><img src="/loading.gif" data-src="images/8.jpg"><a href="/book/8">远山</a>
        <b>作者：小雨</b><i>冒险</i><i>都市</i></li>""")
    book, = await plugin.discover_books(url="https://example.test/sort/index.html")
    assert (book.author, book.tags) == ("小雨", ["冒险", "都市"])
    assert book.cover_url == "https://example.test/sort/images/8.jpg"


def test_shelf_and_generic_list_fallback_do_not_mix_card_metadata():
    plugin = YueduPlugin({"bookSourceUrl": "https://example.test"})
    html = """
      <li class="book-item"><a href="/book/8">远山</a><span class="tag">悬疑</span>
        <a href="/author/1">江南 著</a><img src="/img/8.jpg"></li>
      <li class="book-item"><a href="/book/9">近海</a><span class="tag">都市</span></li>"""
    first, second = plugin._parse_bookshelf_html(html)
    assert (first.author, first.tags, first.cover_url) == ("江南", ["悬疑"], "https://example.test/img/8.jpg")
    assert (second.author, second.tags, second.cover_url) == ("Unknown", ["都市"], None)
    result = plugin._fallback_search_items(html, "https://example.test/books")[0]
    assert (result["author"], result["kind"], result["coverUrl"]) == ("江南", "悬疑", first.cover_url)
    assert plugin._explore_items_from_html(html, "https://example.test/books")[0]["coverUrl"] == first.cover_url


@pytest.mark.parametrize(("source", "html", "tags"), [
    ("uaa", """
        <h1 class="nd-t1">远山</h1><a class="nd-author__lk">南风</a>
        <div class="nd-cover"><img src="/static/loading.gif" data-src="/img/8.jpg"></div>
        <a class="nd-pill--cat">都市</a><i class="nd-tag--live">推理</i>""", ["都市", "推理"]),
    ("xiguaks", """
        <h1>远山</h1><section class="flex items-start"><img src="/img/8.jpg">
        <a href="/category/3">科幻</a><a href="/author/2">南风</a></section>""", ["科幻"]),
    ("chunsebooks", """
        <h1 class="book-title">远山</h1><div class="book-detail">
        <a class="cover"><img src="/img/8.jpg"></a>
        <a href="/author/4">南风</a><a class="tag">科幻</a></div>""", ["科幻"]),
], ids=["combined-css", "category-before-author", "missing-author-meta"])
def test_bundled_detail_rules_on_synthetic_cards(source, html, tags):
    config = json.loads((Path(__file__).parents[2] / "sources" / f"{source}.json").read_text("utf-8-sig"))
    if isinstance(config, list):
        config = config[0]
    plugin = YueduPlugin({"bookSourceUrl": "https://example.test", "ruleBookInfo": config["ruleBookInfo"]})
    info = plugin.engine.parse_book_info(html)
    card = plugin._parse_book_generic(html, "https://example.test/book/8", info)
    assert card["author"] == "南风"
    assert card["tags"] == tags
    assert card["cover"] == "https://example.test/img/8.jpg"


@pytest.mark.asyncio
async def test_item_properties_are_work_metadata_and_only_page_account_is_weak():
    book = await fetch_card("""
      <meta name="author" content="编辑账号">
      <span itemprop="author"><span itemprop="name">云杉</span></span>
      <div itemprop="genre">历史</div><div class="tags">#冒险 #传奇</div>
      <img itemprop="image" data-src="//cdn.test/img/8.jpg">
    """)
    assert (book.author, book.tags) == ("云杉", ["历史", "冒险", "传奇"])
    assert not book.author_is_fallback
    page = await fetch_card('<meta name="author" content="编辑账号">')
    assert page.author_is_fallback


@pytest.mark.asyncio
async def test_cover_options_only_follow_a_real_image_outside_noise():
    options = '{"headers":{"Referer":"https://example.test/book/8"}}'
    book = await fetch_card("""
      <aside><img src="/covers/9.jpg"></aside>
      <img src="/images/logo.png"><img src="null"><img src="/static/banner-1.png"><img src="/images/8.jpg">
    """, coverUrl="img@src##$##" + options)
    assert book.cover_url == "https://example.test/images/8.jpg," + options


def test_multiple_books_under_one_wrapper_do_not_share_an_author_or_cover():
    plugin = YueduPlugin({"bookSourceUrl": "https://example.test"})
    first, second = plugin._parse_bookshelf_html("""
        <div class="books"><a href="/book/8">远山</a>
          <a href="/book/9"><img src="/img/9.jpg">近海</a>
          <span class="author">水手</span><span class="tag">都市</span></div>""")
    assert (first.author, first.tags, first.cover_url) == ("Unknown", [], None)
    assert second.cover_url == "https://example.test/img/9.jpg"
