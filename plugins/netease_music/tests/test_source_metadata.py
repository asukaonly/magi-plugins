from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

PLUGINS_ROOT = str(Path(__file__).resolve().parents[2])
if PLUGINS_ROOT not in sys.path:
    sys.path.insert(0, PLUGINS_ROOT)


def _source_cls():
    return importlib.import_module("netease_music.source").NeteaseMusicTimelineSource


def test_build_output_includes_music_source_facets() -> None:
    source = _source_cls()()

    output = asyncio.run(
        source.build_output(
            {
                "id": "play-1",
                "track_id": "12345",
                "track_name": "Song A",
                "artist_id": "678",
                "artist_name": "Artist A",
                "album_id": "999",
                "album_name": "Album A",
                "play_duration_sec": 180,
                "track_alias": ["Alias A"],
                "update_time": 1_710_000_000.0,
            }
        )
    )

    assert output.recall.object_fields == ("track_id",)
    assert output.recall.relation == "distinct"
    assert "track_alias" in output.recall.detail_fields
    facets = output.domain_payload["source_facets"]
    assert {"name": "music.track", "text": "Song A"} in facets
    assert {"name": "music.track_alias", "text": "Alias A"} in facets
    assert {"name": "music.artist", "text": "Artist A"} in facets
    assert {"name": "music.album", "text": "Album A"} in facets
    assert {"name": "music.track_id", "text": "12345"} in facets
    assert not any(facet["name"] == "music.play_count" for facet in facets)
    assert {"name": "music.play_duration_sec", "numeric": 180} in facets


def test_extract_metadata_emits_listened_as_fact_hint() -> None:
    source = _source_cls()()
    meta = asyncio.run(
        source.extract_metadata(
            {
                "track_name": "Song A",
                "artist_name": "Artist A",
                "album_name": "Album A",
            }
        )
    )

    assert meta.relation_candidates == []
    assert meta.fact_hints == [
        {
            "subject_ref": "user:self",
            "subject_type": "user",
            "predicate": "LISTENED",
            "object_ref": "media:Song A",
            "object_type": "media",
            "fact_kind": "interaction_evidence",
            "origin_mode": "source_structured",
            "confidence": 1.0,
        }
    ]


def test_external_tags_are_opt_in_and_require_host_approval(monkeypatch):
    from unittest.mock import AsyncMock
    from netease_music import source as module

    source = _source_cls()(tag_strategy="lastfm", lastfm_api_key="placeholder")
    fetch = AsyncMock(return_value=["genre"])
    monkeypatch.setattr(source, "_fetch_lastfm_tags", fetch)
    item = {"track_name": "private", "artist_name": "artist"}
    asyncio.run(source.extract_metadata(item))
    fetch.assert_not_awaited()
    item["_allow_external_enrichment"] = True
    asyncio.run(source.extract_metadata(item))
    fetch.assert_awaited_once_with("artist", "private")
    assert module._LASTFM_API_URL.startswith("https://")
    monkeypatch.setattr(module, "_LASTFM_API_URL", "http://example.invalid/")
    assert asyncio.run(source._fetch_lastfm_tags_locked("artist", "private")) == []
