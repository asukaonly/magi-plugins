from __future__ import annotations

import asyncio
import importlib.util
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType


def _load_plugin_module(module_name: str) -> ModuleType:
    plugin_dir = Path(__file__).resolve().parents[1]
    package_name = "chrome_history_reader_under_test"
    if package_name not in sys.modules:
        package = ModuleType(package_name)
        package.__path__ = [str(plugin_dir)]  # type: ignore[attr-defined]
        sys.modules[package_name] = package
    qualified_name = f"{package_name}.{module_name}"
    if qualified_name in sys.modules:
        return sys.modules[qualified_name]
    spec = importlib.util.spec_from_file_location(qualified_name, plugin_dir / f"{module_name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualified_name] = module
    spec.loader.exec_module(module)
    return module


def _build_history_database(root: Path) -> None:
    profile_dir = root / "Default"
    profile_dir.mkdir(parents=True)
    database_path = profile_dir / "History"
    normalizers = _load_plugin_module("normalizers")
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER)"
        )
        connection.execute(
            "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, from_visit INTEGER, transition INTEGER)"
        )
        visit_dates = [
            datetime(2026, 5, 31, 23, 59),
            datetime(2026, 6, 1, 0, 0),
            datetime(2026, 6, 30, 23, 59),
            datetime(2026, 7, 1, 0, 0),
        ]
        for index, visited_at in enumerate(visit_dates, start=1):
            connection.execute(
                "INSERT INTO urls (id, url, title, visit_count) VALUES (?, ?, ?, ?)",
                (index, f"https://example{index}.com/", f"Page {index}", 1),
            )
            connection.execute(
                "INSERT INTO visits (id, url, visit_time, from_visit, transition) VALUES (?, ?, ?, 0, ?)",
                (
                    index,
                    index,
                    normalizers.unix_seconds_to_chrome_time(visited_at.timestamp()),
                    0x20000000,
                ),
            )
        connection.commit()
    finally:
        connection.close()


def test_custom_date_range_is_inclusive_and_stays_bounded_on_continuation(tmp_path: Path) -> None:
    _build_history_database(tmp_path)
    reader_module = _load_plugin_module("chrome_reader")
    reader = reader_module.ChromeHistoryReader(temp_root=tmp_path / "private-copies")
    start_at = datetime(2026, 6, 1).timestamp()
    end_at = datetime(2026, 7, 1).timestamp()

    initial = reader.read_visits(
        source_path=str(tmp_path),
        profile="Default",
        limit=10,
        last_cursor=None,
        initial_lookback_hours=None,
        initial_start_time=start_at,
        initial_end_time=end_at,
        merge_window_seconds=0,
    )
    continued = reader.read_visits(
        source_path=str(tmp_path),
        profile="Default",
        limit=10,
        last_cursor="2",
        initial_lookback_hours=None,
        initial_start_time=start_at,
        initial_end_time=end_at,
        merge_window_seconds=0,
    )

    assert [item["visit_id"] for item in initial] == ["2", "3"]
    assert [item["visit_id"] for item in continued] == ["3"]


def test_read_sweeps_crash_residuals_and_preserves_the_source_database(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "source"
    _build_history_database(source_root)
    source_database = source_root / "Default" / "History"
    source_bytes = source_database.read_bytes()
    temp_root = tmp_path / "temporary-database-copies"
    crashed_copy = temp_root / "copy-crashed"
    crashed_copy.mkdir(parents=True)
    (crashed_copy / "History").write_bytes(b"private browser history")
    external_file = tmp_path / "external.db"
    external_file.write_bytes(b"must survive")
    (crashed_copy / "external-link").symlink_to(external_file)
    reader_module = _load_plugin_module("chrome_reader")
    reader = reader_module.ChromeHistoryReader(temp_root=temp_root)

    items = reader.read_visits(
        source_path=str(source_root),
        profile="Default",
        limit=10,
        initial_lookback_hours=None,
        merge_window_seconds=0,
    )

    assert len(items) == 4
    assert source_database.read_bytes() == source_bytes
    assert external_file.read_bytes() == b"must survive"
    assert list(temp_root.iterdir()) == []


def test_collected_internal_visit_preserves_title_without_creating_a_web_site(tmp_path: Path) -> None:
    _build_history_database(tmp_path)
    title = "(6 封私信) 设置 | Fandom"
    with sqlite3.connect(tmp_path / "Default" / "History") as db:
        db.execute("UPDATE urls SET url = ?, title = ? WHERE id = 1", ("chrome://settings/privacy", title))

    reader = _load_plugin_module("chrome_reader").ChromeHistoryReader(temp_root=tmp_path / "copies")
    visits = reader.read_visits(source_path=str(tmp_path), initial_lookback_hours=None)
    item = next(visit for visit in visits if visit["visit_id"] == "1")
    assert item["canonical_url"] == "chrome://settings/privacy"
    source = _load_plugin_module("source").ChromeHistoryTimelineSource(reader=reader)
    metadata = asyncio.run(source.extract_metadata(item))
    assert metadata.entities == metadata.fact_hints == metadata.relation_candidates == []
    output = asyncio.run(source.build_output(item))
    assert output.provenance["timeline_group"] == {
        "key": item["burst_merge_key"], "gap_seconds": 1800,
    }
    assert output.narration.title == title
    assert title in [block.value for block in output.content_blocks]


def test_lookback_uses_wall_clock_not_the_latest_visit(tmp_path, monkeypatch):
    _build_history_database(tmp_path)
    module = _load_plugin_module("chrome_reader")
    monkeypatch.setattr(module.time, "time", lambda: datetime(2026, 10, 1).timestamp())
    reader = module.ChromeHistoryReader(temp_root=tmp_path / "copies")
    assert reader.read_visits(source_path=str(tmp_path), initial_lookback_hours=168) == []


def test_visit_identities_survive_regrouping_and_from_now_empty(tmp_path):
    from types import SimpleNamespace

    _build_history_database(tmp_path)
    db = sqlite3.connect(tmp_path / "Default" / "History")
    db.execute("DELETE FROM visits")
    db.commit()
    paths = SimpleNamespace(plugin_cache_dir=lambda _: tmp_path / "cache")
    source = _load_plugin_module("source").ChromeHistoryTimelineSource(source_path=str(tmp_path))

    def collect(token, limit=20, policy="from_now"):
        return asyncio.run(source.collect_items(SimpleNamespace(
            runtime_paths=paths, last_cursor=token, last_success_at=None, limit=limit,
            plugin_settings={"sources": {"chrome_history": {"initial_sync_policy": policy}}},
        )))

    first = collect(None)
    assert first.next_cursor == "0"
    for index, minute in enumerate([0, 5, 120], start=1):
        ts = datetime(2026, 6, 1).timestamp() + minute * 60
        db.execute("INSERT INTO visits VALUES (?, 1, ?, 0, ?)",
                   (index, _load_plugin_module("normalizers").unix_seconds_to_chrome_time(ts), 0x20000000))
    db.commit()
    left = collect(first.next_cursor, limit=1)
    right = collect(left.next_cursor)
    db.execute("UPDATE urls SET visit_count=40 WHERE id=1")
    db.commit()
    db.close()
    all_visits = collect(None, policy="full")
    assert len(all_visits.changes) == 3
    assert [(c.object_id, c.version) for c in left.changes + right.changes] == [
        (c.object_id, c.version) for c in all_visits.changes
    ]
    assert len({c.payload["burst_merge_key"] for c in left.changes + right.changes}) == 1


def test_from_now_collects_visits_after_admission_before_first_pull(tmp_path):
    from types import SimpleNamespace

    _build_history_database(tmp_path)
    stamp = datetime(2026, 7, 1).timestamp() + 0.000001
    native = 11644473600 * 1_000_000 + int(datetime(2026, 7, 1).timestamp()) * 1_000_000 + 1
    with sqlite3.connect(tmp_path / "Default" / "History") as db:
        db.execute("INSERT INTO visits VALUES (5, 1, ?, 0, ?)", (native, 0x20000000))
    source = _load_plugin_module("source").ChromeHistoryTimelineSource(source_path=str(tmp_path))
    result = asyncio.run(source.collect_items(SimpleNamespace(
        runtime_paths=SimpleNamespace(plugin_cache_dir=lambda _: tmp_path / "cache"),
        last_cursor=None, last_success_at=None, limit=20,
        plugin_settings={"sources": {"chrome_history": {
            "initial_sync_policy": "from_now", "initial_sync_start_ts": stamp,
        }}},
    )))
    visit, = result.changes
    assert visit.occurred_at == stamp
    assert visit.payload["visit_id"] == "5"
