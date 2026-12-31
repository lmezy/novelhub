"""Auto-categorization service -- maps novel tags to predefined categories.

Default mapping rules cover common Chinese novel genres. Admins can
customize categories and rules through the API.
"""

from uuid import uuid4

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from app.models import Book, BookTag, Category, Tag
from app.models.app_setting import AppSetting
from app.repositories.category import DISABLED_DEFAULT_PREFIX, CategoryRepository


DEFAULT_CATEGORY_RULES: dict[str, list[str]] = {
    "玄幻": ["玄幻", "异界", "魔法", "斗气", "修真", "修炼"],
    "都市": ["都市", "现代", "校园", "职场", "商战", "现实", "生活"],
    "言情": ["言情", "爱情", "恋爱", "婚恋", "甜宠", "纯爱", "耽美", "百合"],
    "科幻": ["科幻", "星际", "机甲", "未来", "末日", "进化", "变异"],
    "历史": ["历史", "古代", "架空", "宫廷", "战争", "三国"],
    "悬疑": ["悬疑", "推理", "侦探", "恐怖", "灵异", "惊悚", "犯罪"],
    "武侠": ["武侠", "江湖", "门派", "武功", "仙侠", "修仙", "剑道"],
    "游戏": ["游戏", "网游", "电竞", "虚拟", "全息", "竞技"],
    "轻小说": ["轻小说", "二次元", "动漫", "同人", "综漫"],
    "漫画": ["漫画", "漫畫"],
    "写真": ["写真", "寫真", "套图", "套圖"],
    "图集": ["图集", "圖集", "图包", "圖包"],
    "奇幻": ["奇幻", "魔幻", "西幻", "领主", "种田", "冒险"],
    "调教": ["调教", "训诫", "调校"],
    "反差": ["反差", "反差萌", "白丝", "黑丝"],
    "凌辱": ["凌辱", "羞辱", "侮辱"],
    "乱伦": ["乱伦", "母子", "父女", "兄妹", "姐弟"],
    "母系": ["母系", "母亲", "妈妈", "熟女"],
    "肉文": ["肉文", "黄文", "色文", "H文", "肉戏"],
    "露出": ["露出", "暴露"],
    "绿帽": ["绿帽", "NTR", "ntr", "出轨"],
    "其他": [],
}

R18_CATEGORY_NAMES = {
    "调教",
    "反差",
    "凌辱",
    "乱伦",
    "母系",
    "肉文",
    "露出",
    "绿帽",
}

PRIMARY_CATEGORY_NAMES = set(DEFAULT_CATEGORY_RULES) - R18_CATEGORY_NAMES - {"其他"}

# Normalize only the characters used by the category vocabulary. The original
# spelling stays on the book and in the tag list.
_GENRE_CHARS = str.maketrans(
    "異鬥氣煉現園職場戰實愛戀寵純際機來進變歷宮爭國懸偵靈驚俠門劍遊戲網電競虛擬輕說動綜畫寫圖領種險調訓誡絲淩亂倫親媽黃綠軌",
    "异斗气炼现园职场战实爱恋宠纯际机来进变历宫争国悬侦灵惊侠门剑游戏网电竞虚拟轻说动综画写图领种险调训诫丝凌乱伦亲妈黄绿轨",
)
KIND_BEARING_CATEGORIES = {"漫画", "写真", "图集"}


def _genre_text(value: str) -> str:
    return str(value or "").strip().lower().translate(_GENRE_CHARS)


# A single shared keyword such as 穿越 cannot distinguish history from light novels.
_GENRE_KEYWORDS = {
    name: {_genre_text(word) for word in words}
    for name, words in DEFAULT_CATEGORY_RULES.items()
}


def classify_category_names(
    tags: list[str],
    *,
    title: str = "",
    description: str = "",
    is_r18: bool = False,
) -> list[str]:
    """Prefer genre labels. Use prose only to fill a missing primary genre."""
    labels = {_genre_text(tag) for tag in tags if tag}
    scores: dict[str, int] = {}
    facets = []
    for category, needles in _GENRE_KEYWORDS.items():
        if category == "其他" or (category in R18_CATEGORY_NAMES and not is_r18):
            continue
        # One label is one vote, even for aliases or overlapping keywords.
        # In 现代言情 the genre name 言情 is stronger than the setting 现代.
        score = 0
        for label in labels:
            if label in (category, category + "小说"):
                score += 18
            elif category in label:
                score += 12
            elif label.removesuffix("小说") in needles:
                score += 8
            elif any(needle in label for needle in needles):
                score += 4
        if score:
            if category in R18_CATEGORY_NAMES:
                facets.append(category)
            else:
                scores[category] = score

    # A passing mention of a relative or an action in a synopsis does not
    # establish an adult facet. Medium labels also always require a tag.
    if not scores:
        prose = _genre_text(title) + " " + _genre_text(description)
        for category, keywords in _GENRE_KEYWORDS.items():
            if category not in PRIMARY_CATEGORY_NAMES or category in KIND_BEARING_CATEGORIES:
                continue
            hits = {k for k in keywords if k not in ("生活", "现实", "未来") and k in prose}
            if len(hits) >= 2 or category + "小说" in prose or (category == "轻小说" and category in prose):
                scores[category] = len(hits) + 1

    # Preserve the rule order for ties. Only two comparably strong genres
    # warrant a double assignment.
    primary = sorted(scores, key=scores.get, reverse=True)
    if primary:
        threshold = max(8, scores[primary[0]] * 0.70)
        primary = primary[:1] + [name for name in primary[1:2] if scores[name] >= threshold]
    return primary + facets or ["其他"]


class AutoCategorizationService:
    """Automatically assigns categories to books based on their tags."""

    @staticmethod
    async def ensure_default_categories(db: AsyncSession) -> None:
        """Create default categories if they don't exist."""
        colors = {
            "玄幻": "#8B0000", "都市": "#006400", "言情": "#FF69B4",
            "科幻": "#00008B", "历史": "#8B4513", "悬疑": "#4B0082",
            "武侠": "#B8860B", "游戏": "#008080", "轻小说": "#FF4500",
            "漫画": "#D2691E", "写真": "#C71585", "图集": "#2E8B57",
            "奇幻": "#2E8B57", "其他": "#808080",
            "调教": "#8B0000", "反差": "#C71585", "凌辱": "#800000",
            "乱伦": "#A52A2A", "母系": "#D2691E", "肉文": "#B22222",
            "露出": "#DC143C", "绿帽": "#006400",
        }
        # Read active and explicitly removed defaults in one snapshot.
        names = await db.scalars(select(Category.name).union(
            select(func.substr(AppSetting.key, len(DISABLED_DEFAULT_PREFIX) + 1))
            .where(AppSetting.key.startswith(DISABLED_DEFAULT_PREFIX, autoescape=True))
        ))
        existing = set(names)
        missing = [
            {
                "id": str(uuid4()),
                "name": name,
                "description": f"Auto-generated: {name} novels",
                "color": colors.get(name),
                "is_r18": name in R18_CATEGORY_NAMES,
            }
            for name in DEFAULT_CATEGORY_RULES
            if name not in existing
        ]
        if missing:
            insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
            await db.execute(insert(Category).values(missing).on_conflict_do_nothing(index_elements=[Category.name]))
            await db.commit()

    @staticmethod
    async def categorize_book(db: AsyncSession, book_id: str, *, reset_manual: bool = False) -> list[str]:
        """Auto-categorize a single book based on its tags. Returns assigned category names."""
        await AutoCategorizationService.ensure_default_categories(db)
        book = await db.get(Book, book_id)
        if book is None:
            return []
        repo = CategoryRepository(db)
        await db.refresh(book, attribute_names=["categories_manually_set"], with_for_update=True)
        current = await repo.get_book_categories(book_id, include_r18=book.is_r18)
        current_names = [category.name for category in current]
        if book.categories_manually_set and not reset_manual:
            await db.commit()
            return current_names

        tags = await db.scalars(
            select(Tag).join(BookTag).where(BookTag.book_id == book_id)
        )
        tag_texts = [t.name for t in tags]
        matched_categories = classify_category_names(
            tag_texts,
            title=book.title or "",
            description=book.description or "",
            is_r18=book.is_r18,
        )

        candidates = await db.scalars(select(Category).where(Category.name.in_(matched_categories)))
        available = {category.name: category.id for category in candidates if book.is_r18 or not category.is_r18}
        assigned = [name for name in matched_categories if name in available]
        book.categories_manually_set = False
        if set(assigned) == set(current_names):
            await db.commit()
            return assigned
        await repo.set_book_categories(book_id, [available[name] for name in assigned])
        logger.debug("Auto-categorized book {} as {}", book_id, assigned)
        return assigned

    @staticmethod
    async def categorize_all_books(db: AsyncSession) -> dict:
        """Auto-categorize all uncategorized books in the library."""
        await AutoCategorizationService.ensure_default_categories(db)
        books = (await db.scalars(select(Book))).unique().all()
        results = {"total": 0, "categorized": 0, "details": []}
        for book in books:
            results["total"] += 1
            cats = await AutoCategorizationService.categorize_book(db, book.id)
            if cats:
                results["categorized"] += 1
                results["details"].append({"book_id": book.id, "title": book.title, "categories": cats})
        return results
