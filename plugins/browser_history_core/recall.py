"""Declare browser evidence and localized summary features during capture."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from magi_plugin_sdk.sources import SourceRecall


def page_recall(url: str, visit_id: object) -> SourceRecall:
    """Avoid grouping home pages, credentials, invalid URLs or unverified visits."""
    relation = "landing"
    fields: tuple[str, ...] = ()
    try:
        page = urlsplit(url)
        if (page.scheme in ("http", "https") and page.hostname and page.username is None
                and page.password is None and page.path.strip("/")):
            if visit_id:
                fields = ("canonical_url",)
            if page.query:
                relation = "page"
            elif len(page.path.strip("/")) > 2:
                relation = "reading"
    except ValueError:
        pass
    return SourceRecall(
        detail_fields=("domain",), include_title=True, object_kind="url",
        object_fields=fields, scope_field="profile", relation=relation,
        fold_label="浏览", label_zh="浏览记录", label_en="Browsing history",
    )


def localized_summary(domains: list[dict[str, Any]]) -> list[str]:
    """Describe the same sample as the structured domain counts."""
    names = [str(item["domain"]) for item in domains if item.get("domain")]
    if not names:
        return []
    lines = [f"浏览活动主要集中在 {names[0]}"]
    if len(names) > 1:
        lines.append(f"高频访问还包括 {'、'.join(names[1:5])}")
    return lines
