from app.services.auto_categorize import classify_category_names


def test_categories_prefer_source_tags_over_synopsis_noise():
    result = classify_category_names(
        ["奇幻", "后宫", "异世界"],
        title="异世界冒险",
        description="主角来到现代都市，开始新的生活。",
        is_r18=True,
    )

    assert result[0] == "奇幻"
    assert "都市" not in result


def test_categories_keep_explicit_r18_facets():
    result = classify_category_names(
        ["都市", "调教", "反差"],
        is_r18=True,
    )

    assert result == ["都市", "调教", "反差"]


def test_ordinary_prose_is_not_genre_or_facet_evidence():
    assert classify_category_names(
        [], title="旧街", description="母亲露出微笑，生活恢复了平静。", is_r18=True,
    ) == ["其他"]
    assert classify_category_names(
        ["歷史小說"], title="游戏人生", description="母亲露出微笑，现代都市生活。", is_r18=True,
    ) == ["历史"]
    assert classify_category_names(["仙俠", "冒險"], is_r18=False)[0] == "武侠"
    assert classify_category_names(["調教", "懸疑"], is_r18=False) == ["悬疑"]
    assert classify_category_names(["調教", "懸疑"], is_r18=True) == ["悬疑", "调教"]


def test_genre_is_not_inferred_twice_from_a_single_shared_keyword():
    assert classify_category_names(["穿越"]) == ["其他"]
    assert classify_category_names(["都市", "穿越", "穿越"]) == ["都市"]
    assert classify_category_names(["穿越", "架空", "三国"]) == ["历史"]
    assert classify_category_names([], description="一部星际机甲题材的故事。") == ["科幻"]
    assert classify_category_names(["現代言情"]) == ["言情"]
    assert classify_category_names(["都市言情"]) == ["都市", "言情"]
    assert classify_category_names([], title="漫画店的故事", description="图集和写真") == ["其他"]
