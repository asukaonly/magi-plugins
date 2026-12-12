from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType


def _load_source_module() -> ModuleType:
    plugin_dir = Path(__file__).resolve().parents[1]
    package_name = "git_activity_source_sync_under_test"
    if package_name not in sys.modules:
        package_spec = importlib.util.spec_from_file_location(
            package_name,
            plugin_dir / "__init__.py",
            submodule_search_locations=[str(plugin_dir)],
        )
        assert package_spec is not None and package_spec.loader is not None
        package = importlib.util.module_from_spec(package_spec)
        sys.modules[package_name] = package
        package_spec.loader.exec_module(package)

    spec = importlib.util.spec_from_file_location(
        f"{package_name}.source",
        plugin_dir / "source.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _RuntimePaths:
    def plugin_cache_dir(self, plugin_id: str) -> Path:
        return Path("/tmp") / plugin_id


class _Reader:
    def read_activities(self, *, limit: int, **kwargs):
        from git_activity_source_sync_under_test.types import GitActivity

        return [
            GitActivity(
                repo_path="/repo",
                activity_type="commit",
                old_sha="0" * 40,
                new_sha=str(idx) * 40,
                message=f"commit: change {idx}",
                author="Asuka <asuka@example.com>",
                timestamp=datetime.fromtimestamp(1_710_000_000 + idx, tz=timezone.utc),
                raw_line="",
            )
            for idx in range(1, limit + 1)
        ]


def test_git_activity_marks_has_more_when_repo_limit_is_full() -> None:
    mod = _load_source_module()
    mod.is_git_repo = lambda _path: True
    source = mod.GitActivitySource(repos=["/repo"])
    source._readers["/repo"] = _Reader()

    from magi_plugin_sdk.sources import SourceSyncContext

    result = asyncio.run(
        source.collect_items(
            SourceSyncContext(
        connection_id="test-connection",
                source_type="git_activity",
                manual=True,
                last_cursor=None,
                last_success_at=None,
                limit=2,
                runtime_paths=_RuntimePaths(),
                plugin_settings={"sources": {"git_activity": {"repos": ["/repo"]}}},
            )
        )
    )

    assert result.stats["raw_activity_count"] == 2
    assert result.stats["has_more"] is True


def test_equal_time_actions_do_not_repeat_or_claim_checkout_is_commit(tmp_path):
    from types import SimpleNamespace
    import pytest

    module = _load_source_module()
    folder = tmp_path / "project"
    log = folder / ".git" / "logs" / "HEAD"
    log.parent.mkdir(parents=True)
    log.write_text(
        "aaa bbb X <x@example.org> 1710000000 +0800\tcheckout: branch\n"
        "bbb ccc X <x@example.org> 1710000000 +0800\tcommit: chart\n"
        "ccc ddd X <x@example.org> 1710000001 +0800\tcheckout: next\n"
    )
    source = module.GitActivitySource(repos=[str(folder)])

    def collect(token=None, **settings):
        return asyncio.run(source.collect_items(SimpleNamespace(
            last_cursor=token, limit=1,
            plugin_settings={"sources": {"git_activity": {"initial_sync_policy": "full", **settings}}},
        )))

    selection = dict(initial_sync_policy="custom_range", initial_sync_start_ts=1710000000, initial_sync_end_ts=1710000001)
    first = collect(**selection)
    second = collect(first.next_cursor, **selection)
    assert first.changes[0].object_id != second.changes[0].object_id
    outputs = [asyncio.run(source.build_output(batch.changes[0].payload)) for batch in (first, second)]
    assert outputs[0].provenance["timeline_group"] == outputs[1].provenance["timeline_group"]
    assert outputs[0].provenance["timeline_group"]["gap_seconds"] > 0
    assert outputs[0].source_item_id == first.changes[0].object_id
    assert not asyncio.run(source.extract_metadata(first.changes[0].payload)).fact_hints
    assert asyncio.run(source.extract_metadata(second.changes[0].payload)).fact_hints[0]["predicate"] == "COMMITTED"
    assert not collect(second.next_cursor, **selection).changes
    with pytest.raises(FileNotFoundError):
        collect(second.next_cursor, repos=[str(folder), str(tmp_path / "missing")])
    last = collect(second.next_cursor)
    assert last.changes[0].occurred_at == 1710000001
    assert not collect(last.next_cursor).changes
    assert collect(last.next_cursor).next_cursor == last.next_cursor
