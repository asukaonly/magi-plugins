"""GitHub Activity source behavior."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

from magi_plugin_sdk.sources import SourceSyncContext


def _load_module(name: str):
    plugin_dir = Path(__file__).resolve().parents[1]
    package_name = "github_activity_under_test"
    package_spec = importlib.util.spec_from_file_location(
        package_name,
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    package = importlib.util.module_from_spec(package_spec)
    sys.modules[package_name] = package
    package_spec.loader.exec_module(package)
    module_spec = importlib.util.spec_from_file_location(
        f"{package_name}.{name}",
        plugin_dir / f"{name}.py",
    )
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    return module


class _RuntimePaths:
    def plugin_cache_dir(self, plugin_id: str) -> Path:
        return Path("/tmp") / plugin_id


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, int]] = []

    def collect_repository_events(self, repository: str, *, since_iso: str | None, limit: int):
        self.calls.append((repository, since_iso, limit))
        return [
            {
                "source_item_id": f"github:{repository}:pull_request:7",
                "repository": repository,
                "event_kind": "pull_request",
                "title": "Add GitHub sync",
                "summary": "PR #7 opened by asuka: Add GitHub sync",
                "state": "open",
                "actor": "asuka",
                "occurred_at": "2026-06-18T01:02:03Z",
                "url": f"https://github.com/{repository}/pull/7",
                "number": 7,
            }
        ]


class _FullClient:
    def collect_repository_events(self, repository: str, *, since_iso: str | None, limit: int):
        return [
            {
                "source_item_id": f"github:{repository}:pull_request:{idx}",
                "repository": repository,
                "event_kind": "pull_request",
                "title": f"Change {idx}",
                "summary": f"PR #{idx}",
                "state": "open",
                "actor": "asuka",
                "occurred_at": f"2026-06-18T01:02:0{idx}Z",
                "url": f"https://github.com/{repository}/pull/{idx}",
                "number": idx,
            }
            for idx in range(1, limit + 1)
        ]


def test_collect_items_uses_selected_repositories_and_returns_cursor() -> None:
    source_mod = _load_module("source")
    fake_client = _FakeClient()
    source = source_mod.GitHubActivitySource(
        access_token="token",
        repositories=["acme/app", "https://github.com/acme/lib"],
        client_factory=lambda token: fake_client,
    )
    context = SourceSyncContext(
        connection_id="test-connection",
        source_type="github_activity",
        manual=True,
        last_cursor=None,
        last_success_at=None,
        limit=10,
        runtime_paths=_RuntimePaths(),
        plugin_settings={},
    )

    result = asyncio.run(source.collect_items(context))

    assert [call[0] for call in fake_client.calls] == ["acme/app", "acme/lib"]
    assert len([change.payload for change in result.changes]) == 2
    assert result.next_cursor is not None
    assert result.stats["repositories_processed"] == 2


def test_collect_items_marks_has_more_when_limit_is_full() -> None:
    source_mod = _load_module("source")
    source = source_mod.GitHubActivitySource(
        access_token="token",
        repositories=["acme/app"],
        client_factory=lambda token: _FullClient(),
    )
    context = SourceSyncContext(
        connection_id="test-connection",
        source_type="github_activity",
        manual=True,
        last_cursor=None,
        last_success_at=None,
        limit=3,
        runtime_paths=_RuntimePaths(),
        plugin_settings={},
    )

    result = asyncio.run(source.collect_items(context))

    assert len([change.payload for change in result.changes]) == 3
    assert result.stats["has_more"] is True


def test_build_output_and_metadata_preserve_project_and_interaction_signal() -> None:
    source_mod = _load_module("source")
    source = source_mod.GitHubActivitySource(access_token="token", repositories=[])
    item = {
        "source_item_id": "github:acme/app:pull_request:7",
        "repository": "acme/app",
        "event_kind": "pull_request",
        "title": "Add GitHub sync",
        "summary": "PR #7 opened by asuka: Add GitHub sync",
        "state": "open",
        "actor": "asuka",
        "occurred_at": "2026-06-18T01:02:03Z",
        "url": "https://github.com/acme/app/pull/7",
        "number": 7,
    }

    output = asyncio.run(source.build_output(item))
    metadata = asyncio.run(source.extract_metadata(item))

    assert output.recall.object_fields == ("repository", "number")
    assert output.recall.namespace == "pr"
    assert asyncio.run(source.build_output({**item, "event_kind": "issue"})).recall.namespace == "issue"
    assert asyncio.run(source.build_output({**item, "event_kind": "pull_request_review"})).recall == output.recall
    assert not asyncio.run(source.build_output({**item, "event_kind": "commit"})).recall.object_fields
    assert output.source_type == "github_activity"
    assert output.activity.action.code == "pull_request"
    assert output.activity.qualifiers["repository"] == "acme/app"
    assert output.narration.title == "acme/app: Add GitHub sync"
    assert output.provenance["url"].endswith("/pull/7")
    assert metadata.entities == [
        {"mention_text": "acme/app", "entity_type": "software", "canonical_name_hint": "acme/app"}
    ]
    assert metadata.fact_hints[0]["predicate"] == "WORKS_WITH"
    assert metadata.fact_hints[0]["object_ref"] == "software:acme/app"


def test_extract_metadata_uses_supported_l2_predicates_for_activity_kinds() -> None:
    source_mod = _load_module("source")
    source = source_mod.GitHubActivitySource(access_token="token", repositories=[])

    expected = {
        "pull_request": "WORKS_WITH",
        "pull_request_review": "WORKS_WITH",
        "issue": "WORKS_WITH",
        "check_run": "WORKS_WITH",
        "commit": "COMMITTED",
        "unknown": "WORKS_WITH",
    }

    for event_kind, predicate in expected.items():
        metadata = asyncio.run(
            source.extract_metadata(
                {
                    "source_item_id": f"github:acme/app:{event_kind}:1",
                    "repository": "acme/app",
                    "event_kind": event_kind,
                    "title": "Activity",
                    "summary": "Activity",
                    "state": "open",
                    "actor": "asuka",
                    "occurred_at": "2026-06-18T01:02:03Z",
                }
            )
        )

        assert metadata.fact_hints[0]["predicate"] == predicate

    assert set(source_mod.GitHubActivitySource.relation_edge_whitelist) == {"WORKS_WITH", "COMMITTED"}
