from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path


def _load_source_module():
    plugin_dir = Path(__file__).resolve().parents[1]
    package_name = "system_media_metadata_under_test"
    spec = importlib.util.spec_from_file_location(
        package_name,
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    assert spec is not None and spec.loader is not None
    package = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = package
    spec.loader.exec_module(package)

    source_spec = importlib.util.spec_from_file_location(
        f"{package_name}.source",
        plugin_dir / "source.py",
    )
    assert source_spec is not None and source_spec.loader is not None
    module = importlib.util.module_from_spec(source_spec)
    sys.modules[source_spec.name] = module
    source_spec.loader.exec_module(module)
    return module


def test_system_media_policy_allows_l2_music_extraction() -> None:
    mod = _load_source_module()
    source = mod.SystemMediaTimelineSource()

    assert source.memory_policy.cognition_eligible is True


def test_system_media_output_includes_music_source_facets() -> None:
    mod = _load_source_module()
    source = mod.SystemMediaTimelineSource()

    output = asyncio.run(
        source.build_output(
            {
                "started_at": "2026-05-17T03:00:00+00:00",
                "ended_at": "2026-05-17T03:03:00+00:00",
                "title": "Song A",
                "artist": "Artist A",
                "album": "Album A",
                "duration_seconds": 180,
                "app_name": "Music",
                "app_id": "com.apple.Music",
            }
        )
    )

    facets = output.domain_payload["source_facets"]
    assert {"name": "music.track", "text": "Song A"} in facets
    assert {"name": "music.artist", "text": "Artist A"} in facets
    assert {"name": "music.album", "text": "Album A"} in facets
    assert {"name": "music.app", "text": "Music"} in facets
    assert {"name": "music.play_count", "numeric": 1} in facets
    assert {"name": "music.play_duration_sec", "numeric": 180} in facets


def test_extract_metadata_emits_listened_fact_hint() -> None:
    mod = _load_source_module()
    source = mod.SystemMediaTimelineSource()

    meta = asyncio.run(
        source.extract_metadata(
            {
                "started_at": "2026-05-17T03:00:00+00:00",
                "title": "Song A",
                "artist": "Artist A",
                "album": "Album A",
                "duration_seconds": 180,
                "app_name": "Music",
            }
        )
    )

    assert meta.entities == [
        {
            "mention_text": "Song A",
            "entity_type": "media",
            "canonical_name_hint": "Song A",
        },
        {
            "mention_text": "Artist A",
            "entity_type": "person",
            "canonical_name_hint": "Artist A",
        },
        {
            "mention_text": "Album A",
            "entity_type": "media",
            "canonical_name_hint": "Album A",
        },
    ]
    assert meta.fact_hints == [
        {
            "subject_ref": "user:self",
            "subject_type": "user",
            "predicate": "LISTENED",
            "object_ref": "media:Song A",
            "object_type": "media",
            "fact_kind": "interaction_evidence",
            "origin_mode": "source_structured",
            "confidence": 0.9,
            "observed_at": 1778986800.0,
            "attributes": {
                "artist": "Artist A",
                "album": "Album A",
                "app_name": "Music",
                "duration_seconds": 180,
            },
        }
    ]


def test_live_sample_without_application_id_is_still_ingestible(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock, Mock

    from magi_plugin_sdk.sources import ScopedSourceRuntimePaths, SourceSyncContext

    mod = _load_source_module()
    from system_media_metadata_under_test.models import MediaState

    source = mod.SystemMediaTimelineSource()
    start = datetime.now(timezone.utc)
    source._now = Mock(side_effect=[start + timedelta(minutes=n) for n in (0, 1, 2)])
    monkeypatch.setattr(mod, "get_current_media", AsyncMock(side_effect=[
        MediaState(title=title, playback_status="playing") for title in ("A", "A", "B")
    ]))
    context = SourceSyncContext(
        connection_id="local", source_type="system_media", manual=False, limit=20,
        last_cursor=None, last_success_at=None,
        runtime_paths=ScopedSourceRuntimePaths("local", "system-media", tmp_path),
    )

    async def collect():
        for _ in range(3):
            batch = await source.collect_items(context)
        change, = batch.changes
        output = await source.build_output(change.payload)
        assert output.source_item_id == change.object_id
        assert change.occurred_at == start.timestamp()
        assert change.payload["app_id"] == ""
        assert change.object_id != source.source_item_identity({**change.payload, "app_id": "player"})

    asyncio.run(collect())
