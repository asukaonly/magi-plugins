from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType

import pytest
from magi_plugin_sdk.sources import SourceSyncContext


def _load_source_class():
    plugin_dir = Path(__file__).resolve().parents[1]
    package_name = "chrome_history_source_under_test"
    package = ModuleType(package_name)
    package.__path__ = [str(plugin_dir)]  # type: ignore[attr-defined]
    sys.modules[package_name] = package

    spec = importlib.util.spec_from_file_location(
        f"{package_name}.source",
        plugin_dir / "source.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.ChromeHistoryTimelineSource


def test_chrome_history_output_uses_domain_promotion_key() -> None:
    source_cls = _load_source_class()
    source = source_cls()

    output = asyncio.run(
        source.build_output(
            {
                "visit_id": 42,
                "url": "https://example.com/docs",
                "canonical_url": "https://example.com/docs",
                "domain": "example.com",
                "title": "Example docs",
                "visit_time": 1_710_000_000.0,
                "merged_visit_count": 3,
            }
        )
    )

    assert output.recall.object_fields == ("canonical_url",)
    assert output.recall.relation == "reading"
    assert output.domain_payload["promotion_key"] == "example.com"


def test_chrome_history_output_includes_source_facets() -> None:
    source_cls = _load_source_class()
    source = source_cls()

    output = asyncio.run(
        source.build_output(
            {
                "visit_id": 42,
                "url": "https://example.com/docs",
                "canonical_url": "https://example.com/docs",
                "domain": "example.com",
                "title": "Example docs",
                "visit_time": 1_710_000_000.0,
                "merged_visit_count": 3,
            }
        )
    )

    facets = output.domain_payload["source_facets"]
    assert {"name": "browser.domain", "text": "example.com"} in facets
    assert {"name": "browser.title", "text": "Example docs"} in facets
    assert {"name": "browser.url", "text": "https://example.com/docs"} in facets
    assert {"name": "browser.visit_count", "numeric": 3} in facets


@pytest.mark.parametrize(("url", "domain", "site_name", "title"), [
    ("https://www.GitHub.com:443/repo?q=a#b", "github.com", "GitHub", "(46)  Why this change? - GitHub"),
    ("https://lotm.fandom.com/wiki/item", "lotm.fandom.com", "Fandom", "蠕动的饥饿 | 诡秘之主 Wiki | Fandom"),
    ("https://notgithub.com/post", "notgithub.com", "notgithub.com", "A film | GitHub"),
    ("https://developer.apple.com/news", "developer.apple.com", "developer.apple.com", ""),
    ("https://例子.测试/path", "xn--fsqu00a.xn--0zwm56d", "xn--fsqu00a.xn--0zwm56d", "欧阳修 - 知乎"),
])
def test_visit_emits_only_its_site_entity_and_preserves_the_page_title(
    url: str, domain: str, site_name: str, title: str,
) -> None:
    source = _load_source_class()()
    item = {"url": url, "domain": "wrong.example", "title": title, "visit_id": "42", "visit_time": 1.0}
    metadata = asyncio.run(source.extract_metadata(item))
    assert metadata.entities == [{
        "mention_text": site_name,
        "canonical_name_hint": domain,
        "entity_type": "software",
        "source_entity_key": f"site:{domain}",
        "resolved_entity_id": f"site:{domain}",
    }]
    if title:
        assert [hint["object_ref"] for hint in metadata.fact_hints] == [f"site:{domain}"]
        assert [(edge["object_id"], edge["object_type"]) for edge in metadata.relation_candidates] == [
            (f"site:{domain}", "software"),
        ]
        output = asyncio.run(source.build_output(item))
        assert output.narration.title == title
        assert title in [block.value for block in output.content_blocks]


@pytest.mark.parametrize("url", [
    "chrome://settings/privacy", "chrome-extension://abcdef/index.html",
    "file:///tmp/page.html", "about:blank", "https://bad host.example/path", "https://[broken",
])
def test_internal_or_invalid_urls_cannot_supply_a_site_entity(url: str) -> None:
    source = _load_source_class()()
    item = {"url": url, "domain": "github.com", "title": "Original title | GitHub"}
    metadata = asyncio.run(source.extract_metadata(item))
    assert metadata.entities == []
    assert metadata.fact_hints == []
    assert metadata.relation_candidates == []


def test_domain_only_metadata_requires_a_clean_hostname() -> None:
    source = _load_source_class()()
    for value in ("", "YouTube", "GitHub | Fandom", "example.com/path", "example.com?token=x", "bad..example"):
        metadata = asyncio.run(source.extract_metadata({"domain": value, "title": "Story - YouTube"}))
        assert metadata.entities == metadata.fact_hints == metadata.relation_candidates == []
    metadata = asyncio.run(source.extract_metadata({"domain": "WWW.Example.COM.", "title": "Story - YouTube"}))
    assert [entity["canonical_name_hint"] for entity in metadata.entities] == ["example.com"]


class _RuntimePaths:
    pass


class _Reader:
    def __init__(self) -> None:
        self.kwargs = {}

    def read_visits(self, *, limit: int, **kwargs):
        self.kwargs = {"limit": limit, **kwargs}
        return [
            {
                "visit_id": str(index),
                "last_visit_id": str(index),
                "visit_time": 1_710_000_000.0 + index,
                "canonical_url": f"https://example.com/{index}",
                "url": f"https://example.com/{index}",
                "domain": "example.com",
                "title": f"Page {index}",
                "merged_visit_count": 1,
            }
            for index in range(1, limit + 1)
        ]


class _ClearableReader(_Reader):
    def __init__(self) -> None:
        super().__init__()
        self.cleared_root: Path | None = None

    def clear_temp_copies(self, temp_root: Path) -> None:
        self.cleared_root = temp_root


class _PluginRuntimePaths:
    def __init__(self, root: Path) -> None:
        self.root = root

    def plugin_cache_dir(self, plugin_id: str) -> Path:
        return self.root / plugin_id


def test_chrome_history_custom_range_uses_local_day_bounds_and_continues() -> None:
    source_cls = _load_source_class()
    reader = _Reader()
    source = source_cls(reader=reader)

    result = asyncio.run(
        source.collect_items(
            SourceSyncContext(
        connection_id="test-connection",
                source_type="chrome_history",
                manual=True,
                last_cursor=None,
                last_success_at=None,
                limit=2,
                runtime_paths=_RuntimePaths(),
                plugin_settings={
                    "sources": {
                        "chrome_history": {
                            "initial_sync_policy": "custom_range",
                            "initial_sync_start_date": "2026-06-01",
                            "initial_sync_end_date": "2026-06-30",
                        }
                    }
                },
            )
        )
    )

    assert reader.kwargs["initial_lookback_hours"] is None
    assert datetime.fromtimestamp(reader.kwargs["initial_start_time"]).date().isoformat() == "2026-06-01"
    assert datetime.fromtimestamp(reader.kwargs["initial_end_time"]).date().isoformat() == "2026-07-01"
    assert result.next_cursor == "2"
    assert result.stats["has_more"] is True


def test_chrome_history_clear_uses_the_plugin_owned_temp_directory(
    tmp_path: Path,
) -> None:
    from magi_plugin_sdk import UserContentClearContext, UserContentClearRequest

    source_cls = _load_source_class()
    reader = _ClearableReader()
    source = source_cls(reader=reader)

    asyncio.run(
        source.clear_user_content(
            UserContentClearContext(
                request=UserContentClearRequest(clear_generation=3),
                runtime_paths=_PluginRuntimePaths(tmp_path),
                plugin_id="chrome-history",
                source_id="timeline.chrome_history",
                plugin_settings={},
            )
        )
    )

    assert reader.cleared_root == (
        tmp_path
        / "chrome-history"
        / "temporary-database-copies"
        / "browser-history"
    )
