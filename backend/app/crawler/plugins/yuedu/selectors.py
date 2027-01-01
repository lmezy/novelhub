"""Selector and path vocabularies for the YueDu (Legado) plugin.

Split out of ``plugins/yuedu/__init__.py``: these are the generic
CSS/link vocabularies the fallback parsers use when a book source
does not declare a rule for something.  Leaf module -- it imports
nothing from this package, so it can never create an import cycle.
"""

import re


# Common bookshelf URL patterns across Chinese novel sites
BOOKSHELF_PATH_CANDIDATES = [
    "/user/bookshelf",
    "/bookshelf",
    "/mybook",
    "/bookcase",
    "/user/favorites",
    "/favorites",
    "/user/collect",
    "/collect",
    "/mybooks",
    "/user/books",
    "/member/bookshelf",
    "/user/bookcase",
    "/user/shelf",
    "/home/bookcase",
    "/home/bookshelf",
    "/space/bookshelf",
    "/reader/bookshelf",
    "/book/shelf",
    "/ucenter/bookshelf",
]

# Common link text patterns that indicate a bookshelf link
BOOKSHELF_LINK_PATTERNS = [
    "书架", "我的书架", "bookshelf", "收藏", "我的收藏",
    "favorites", "my bookshelf", "bookcase", "书柜",
    "我的书柜", "追书", "我的追书", "个人书架", "我的收藏夹",
    "my favorites", "my bookcase", "favourites", "書架", "我的書架", "書櫃", "我的書櫃",
]

# CSS selectors that commonly identify book entries on bookshelf pages
SHELF_ITEM_SELECTORS = [
    "li.book-item", "li.book-entry", "li.shelf-item",
    "div.book-item", "div.book-entry", "div.shelf-item",
    "tr.book-row", "tr.shelf-row",
    "li.bookshelf-item", "div.bookshelf-item",
    "li[class*='book']", "div[class*='book']",
    "li[class*='shelf']", "div[class*='shelf']",
    # Very generic fallback: any li or div with an anchor inside
    "li:has(a[href])", "div.book-card",
    # Additional patterns for Chinese novel sites
    "div.panel-body li", "ul.list-group li",
    "div.card li", "div.panel li",
    "table.table tr", "ul.novel-list li",
    "div[class*='shelf'] a[href]",
]

# Anchor patterns within a shelf item
SHELF_LINK_SELECTORS = [
    "a.book-title", "a[class*='title']", "a[class*='name']",
    "h3 a", "h2 a", "h4 a",
    "a:first-child", "a",
]

# Author patterns within a shelf item
SHELF_AUTHOR_SELECTORS = [
    "span.author", "span[class*='author']", "span[class*='writer']",
    ".book-author", ".author-name", ".author", ".writer", "a[rel~=author]",
    "a[href*='/author/']", "a[href*='/writer/']", "span.by",
]

GENERIC_BOOK_TITLE_SELECTORS = [
    "h1",
    ".book-name",
    ".book_name",
    ".novel-title",
    ".bookTitle",
    ".info h1",
    ".bookinfo h1",
    ".book_info h1",
    "meta[property='og:title']",
    "meta[name='og:title']",
]

GENERIC_BOOK_AUTHOR_SELECTORS = [
    "meta[property='og:novel:author']",
    "meta[name='author']",
    ".book-author",
    ".author",
    ".writer",
    ".info .author",
    ".bookinfo .author",
    ".book_info .author",
]

GENERIC_BOOK_DESC_SELECTORS = [
    "meta[name='description']",
    ".book-intro",
    ".book_intro",
    ".book-desc",
    ".intro",
    ".desc",
    ".book-description",
    "#intro",
]

GENERIC_CHAPTER_SELECTORS = [
    "div.book_newchap a",
    ".book_newchap a",
    "#chapters a",
    ".chapter-list a",
    ".listmain a",
    "ul.chapter-list a",
    "div.listmain a",
    "li.chapter-item a",
    "dd.chapter a",
    ".book-catalog a",
    "#catalog a",
    "#list a",
    "#content a",
    "[class*='chapter'] a",
    "[class*='catalog'] a",
    "[class*='list'] a",
]

GENERIC_BOOK_COVER_SELECTORS = [
    "meta[property='og:novel:cover']",
    "meta[name='og:novel:cover']",
    "meta[property='og:image']",
    "meta[name='og:image']",
    "meta[itemprop='image']",
    "img[itemprop='image']",
    ".cover img",
    "img.book-cover",
    ".book-cover img",
    ".novel-cover img",
    ".book_info img",
    ".book-info img",
    ".bookinfo img",
    "#cover img",
    "img.cover",
    "img[class*='cover']",
]

TOC_LINK_TEXTS = {
    "查看所有章节",
    "查看全部章节",
    "全部章节",
    "章节列表",
    "章节目录",
    "查看目录",
    "所有章节",
    "目录",
}

TOC_LINK_PATH_RE = re.compile(
    r"/(?:other/chapters|chapters|booktoc|chapterlist|toc|book/chapters)(?:/|\.)",
    re.IGNORECASE,
)

# A *guessed* chapter list has to look like chapters.  Sites put recommendation
# blocks, "热搜词" links and ad pages on the same book page as the real TOC, and
# those link texts are prose, not chapter titles: 要撸小说's book page offered
# "致最终残留之物完整版哪里看" / "…by葬之镜百度网盘" links as "chapters"
# (242 stored that way across the library), each one another book's page.
# Titles that match this pattern are unambiguous chapters; see
# ``_parse_book_generic``, which only demands the match when nothing else ties a
# link to the book.
CHAPTER_TITLE_RE = re.compile(
    r"(?:第\s*[0-9０-９〇零一二三四五六七八九十百千两]+\s*[章节節回卷篇话話集])"
    r"|(?:^|[\s\[（(【])\s*[0-9０-９]{1,4}\s*[)）\]】.、:：]"
    r"|(?:^|[\s\[（(【])\s*[一二三四五六七八九十百千]{1,4}\s*[)）\]】、.]"
    r"|楔子|序章|序言|前言|引子|后记|後記|尾声|尾聲|终章|終章|番外|大结局|大結局"
    r"|chapter\s*[0-9]+|prologue|epilogue",
    re.IGNORECASE,
)

# Reader chrome a chapter page shows when its body did not load.  A "chapter"
# whose whole text is these phrases is the page's own navigation, not prose
# (御宅屋 chapters were stored as a single "投推荐票 上一章 → 章节目录 → 下一章
# 加入书签" line while the real body never arrived).
CHAPTER_CHROME_PHRASES = (
    "投推荐票",
    "推荐票",
    "加入书签",
    "章节目录",
    "返回目录",
    "上一章",
    "下一章",
    "上一页",
    "下一页",
    "本站网址",
    "请记住本站",
    "手机用户请",
    "章节列表",
)

CHAPTER_PATH_SEGMENTS = (
    "book",
    "read",
    "chapter",
    "chapters",
    "novel",
    "article",
    "content",
    "view",
    "show",
    "xiaoshuo",
    "txt",
    "files",
)

NAV_PATH_SEGMENTS = (
    "list",
    "lists",
    "sort",
    "rank",
    "top",
    "all",
    "order",
    "update",
    "finish",
    "wanben",
    "quanben",
    "allvisit",
    "lastupdate",
    "history",
    "bookcase",
    "bookshelf",
    "user",
    "users",
    "login",
    "register",
    "signup",
    "search",
    "category",
    "tag",
    "tags",
    "author",
    "about",
    "help",
    "faq",
    "contact",
    "index",
    "original",
    "other",
    "fenlei",
    "booklist",
)

# ``bookUrlPattern`` values that only name the site ("https://host:port/"):
# they match every URL on that host, so they cannot filter book links (Icu).
_HOST_ONLY_URL_PATTERN = re.compile(r"^https?://[^/?#]+/?$", re.I)

TOC_NOISE_TITLES = {
    "首页",
    "原创",
    "最新",
    "电子魅魔",
    "Ai性伴侣",
    "色情游戏",
    "查看所有章节",
    "查看全部章节",
    "全部章节",
    "章节列表",
    "章节目录",
    "目录",
    "返回书页",
    "直达底部",
    "简体站",
    "繁體站",
    "发布页",
    "上一章",
    "下一章",
    "返回目录",
    "开始阅读",
}

# Anchor texts that are pure navigation inside a post body.  A series index
# (合集帖) links to the other parts of the same work using the work's own title,
# so anything in this set can never be a part of the series.
SERIES_INDEX_SKIP_TEXTS = TOC_NOISE_TITLES | {
    "上一页",
    "下一页",
    "末页",
    "上一頁",
    "下一頁",
    "下页",
    "下頁",
    "末頁",
    "返回主帖",
    "返回主頁",
    "返回",
    "home",
    "next",
    "prev",
    "previous",
    "login",
}

# What is left of a part title once the work's own name is stripped is just a
# part marker ("（3）", "（4-6）", "第7章"), so it stays short.  A longer tail is a
# real title: the link is then a recommendation, not a part of this work.
SERIES_INDEX_PART_TAIL_MAX = 12

# How much of the work's own name every part link has to repeat before the
# cluster counts as one series.  Short shared prefixes ("第", "上") are noise.
SERIES_INDEX_PREFIX_MIN = 4

# Upper bound for one series-index expansion.  A page linking to more parts
# than this is an archive index, not the table of contents of one book.
SERIES_INDEX_MAX_PARTS = 200
