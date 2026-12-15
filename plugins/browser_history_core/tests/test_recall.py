"""Only concrete pages with a real visit may produce recurring URL keys."""

from browser_history_core.recall import localized_summary, page_recall


def test_page_identity_and_reading_scope():
    for url in ("https://example.com/", "file:///docs", "https://x:y@example.com/docs", "https://["):
        assert not page_recall(url, "v1").object_fields
    assert not page_recall("https://example.com/a/b", None).object_fields
    assert page_recall("https://example.com/en/", "v2").relation == "landing"
    assert page_recall("https://example.com/search?q=a", "v3").relation == "page"
    hint = page_recall("https://example.com/docs", "v4")
    assert hint.scope_field == "profile" and hint.object_fields == ("canonical_url",)
    assert hint.relation == "reading" and hint.fold_label == "浏览"


def test_summary_lines_reflect_only_the_sample():
    assert not localized_summary([])
    assert localized_summary([{"domain": "a.example"}, {"domain": "b.example"}]) == [
        "浏览活动主要集中在 a.example", "高频访问还包括 b.example",
    ]
