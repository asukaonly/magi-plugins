"""Photo session source contracts, exercised with the public plugin SDK."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from sdk_test_support import bind_test_plugin, load_plugin
from magi_plugin_sdk.sources import SourceSyncContext
from photo_library_core.reader import ScanResult
from photo_library_core.source import PhotoLibraryTimelineSource


def _source(**kwargs) -> PhotoLibraryTimelineSource:
    plugin = bind_test_plugin(
        load_plugin(Path(__file__).resolve().parents[1] / "plugin.toml")
    )
    source = PhotoLibraryTimelineSource(source_type="photo_library_directory", **kwargs)
    source.bind_plugin_context(
        connection=plugin.connection,
        context=plugin.context,
        plugin_dir=plugin.plugin_dir,
    )
    return source


@pytest.fixture
def runtime_paths(tmp_path: Path):
    return SimpleNamespace(
        plugin_cache_dir=lambda source_type: tmp_path / "cache" / source_type
    )


def _session_item(**overrides) -> dict:
    base = {
        "asset_local_id": "asset:1",
        "session_key": "session:2024-03-09:canon-eos-r5:35.66,139.75",
        "date": "2024-03-09",
        "weekday_index": 5,
        "time_of_day": "afternoon",
        "device_slug": "canon-eos-r5",
        "device_name": "Canon EOS R5",
        "location_name": "Tokyo Tower",
        "latitude": 35.6586,
        "longitude": 139.7454,
        "geo_cell": "35.66,139.75",
        "photo_count": 3,
        "burst_total": 0,
        "first_capture_ts": 1710000000.0,
        "last_capture_ts": 1710003600.0,
        "max_modified_at": 1710003600.0,
        "representative_photos": [
            {
                "path": "/photos/sunset-1.jpg",
                "asset_local_id": "photo-1",
                "capture_ts": 1710000000.0,
                "latitude": 35.6586,
                "longitude": 139.7454,
            },
            {
                "path": "/photos/sunset-2.jpg",
                "asset_local_id": "photo-2",
                "capture_ts": 1710001800.0,
                "latitude": 35.6586,
                "longitude": 139.7454,
            },
            {
                "path": "/photos/sunset-3.jpg",
                "asset_local_id": "photo-3",
                "capture_ts": 1710003600.0,
                "latitude": 35.6586,
                "longitude": 139.7454,
            },
        ],
    }
    base.update(overrides)
    return base


def _raw_photo(path: str, **overrides) -> dict:
    base = {
        "asset_local_id": "raw-photo-1",
        "path": path,
        "filename": Path(path).name,
        "extension": Path(path).suffix,
        "file_size": 100,
        "file_hash": "hash-1",
        "modified_at": 1710000000.0,
        "capture_timestamp": 1710000000.0,
        "camera_make": "Canon",
        "camera_model": "EOS R5",
        "lens_model": "",
        "focal_length": "",
        "aperture": "",
        "exposure_time": "",
        "iso": "",
        "image_width": 0,
        "image_height": 0,
        "orientation": 1,
        "latitude": None,
        "longitude": None,
        "altitude": None,
    }
    base.update(overrides)
    return base


class _FakeReader:
    def __init__(self, items: list[dict] | None = None, errors: int = 0):
        self._items = items or []
        self._errors = errors

    def scan_directory(
        self,
        source_path,
        *,
        limit=500,
        min_modified_at=0.0,
        exclude_patterns=None,
        analysis_features=None,
        **kwargs,
    ):
        filtered = [
            item
            for item in self._items
            if float(item.get("modified_at", 0.0)) > min_modified_at
        ][:limit]
        return ScanResult(
            items=filtered,
            total_scanned=len(self._items),
            errors=self._errors,
        )


class TestSourceIdentity:
    def test_identity_separates_assets_within_one_session(self):
        source = _source(source_paths=["/photos"])
        item = _session_item()
        original = source.source_item_identity(item)
        assert original != source.source_item_identity(_session_item(asset_local_id="asset:2"))
        assert original != source.source_item_identity(_session_item(first_capture_ts=42))
        assert original == source.source_item_identity(_session_item(session_key="different-group"))

    def test_identity_rejects_missing_assets(self):
        with pytest.raises(ValueError):
            _source().source_item_identity({})

    def test_version_fingerprint_changes_with_session_key(self):
        source = _source(source_paths=["/photos"])
        item_a = _session_item(
            session_key="session:2024-03-09:canon-eos-r5:35.66,139.75"
        )
        item_b = _session_item(session_key="session:2024-03-10:sony-a7r-v:nogps")
        assert source.source_item_version_fingerprint(
            item_a
        ) != source.source_item_version_fingerprint(item_b)


@pytest.mark.asyncio
async def test_fetch_item_returns_a_copy_without_scope_enforcement(tmp_path: Path):
    photo = tmp_path / "outside.jpg"
    photo.write_bytes(b"img")
    source = _source()

    source_item = {"asset_local_id": "photo-1", "path": str(photo)}
    fetched = await source.fetch_item(source_item)

    assert fetched == source_item
    assert fetched is not source_item


@pytest.mark.asyncio
async def test_build_output_for_photo_session():
    source = _source(source_paths=["/photos"])
    output = await source.build_output(_session_item())

    assert output.source_type == "photo_library_directory"
    assert output.source_item_id == source.source_item_identity(_session_item())
    assert output.provenance["timeline_group"]["gap_seconds"] == 90000
    assert output.activity.source.code == "photos"
    assert output.activity.action.code == "capture"
    assert output.activity.object is not None and output.activity.object.code == "photo"
    assert output.activity.qualifiers == {"session_type": "photo_session"}
    assert output.narration.title is not None
    assert "2024-03-09" in output.narration.title
    assert "Tokyo Tower" in output.narration.title
    assert "Canon EOS R5" in output.narration.title
    assert output.narration.body
    assert "Tokyo Tower" in output.narration.body
    assert "Canon EOS R5" in output.narration.body
    assert output.occurred_at == 1710000000.0
    assert [block.kind for block in output.content_blocks] == [
        "image",
        "image",
        "image",
    ]
    assert output.domain_payload["media_object"] == {"kind": "image", "location": "Tokyo Tower"}
    assert "/photos/" not in str(output.to_dict())
    assert output.tags == ["photo_library", "session", "geo", "Tokyo Tower", "东京"]
    assert output.provenance["device_name"] == "Canon EOS R5"
    assert output.provenance["photo_count"] == 3
    assert (
        output.domain_payload["representative_photos"][0]["asset_local_id"] == "photo-1"
    )


@pytest.mark.asyncio
async def test_build_output_without_device_or_location():
    source = _source(source_paths=["/photos"])
    output = await source.build_output(
        _session_item(
            device_name="",
            device_slug="",
            location_name="",
            latitude=None,
            longitude=None,
            geo_cell="nogps",
        )
    )

    assert output.narration.title is not None
    assert "Canon EOS R5" not in output.narration.title
    assert "Tokyo Tower" not in output.narration.title
    assert output.narration.body
    assert output.tags == ["photo_library", "session"]


@pytest.mark.asyncio
async def test_extract_metadata_for_session_entities_and_relations():
    source = _source(source_paths=["/photos"])
    meta = await source.extract_metadata(_session_item())

    entity_types = {entity["entity_type"] for entity in meta.entities}
    assert entity_types == {"hardware", "place"}
    assert meta.tags == ["photo_library", "session", "geo", "Tokyo Tower", "东京"]
    predicates = {candidate["predicate"] for candidate in meta.relation_candidates}
    assert predicates == {"OWNS", "VISITED"}


@pytest.mark.asyncio
async def test_extract_metadata_for_minimal_session():
    source = _source(source_paths=["/photos"])
    meta = await source.extract_metadata(
        _session_item(
            device_name="",
            device_slug="",
            location_name="",
            latitude=None,
            longitude=None,
            geo_cell="nogps",
        )
    )

    assert meta.entities == []
    assert meta.tags == ["photo_library", "session"]
    assert meta.relation_candidates == []


@pytest.mark.asyncio
async def test_l2_batch_policy_groups_sessions_by_month():
    source = _source(source_paths=["/photos"])
    output = await source.build_output(
        _session_item(first_capture_ts=1710000000.0, last_capture_ts=1710003600.0)
    )

    policy = source.l2_batch_policy(output)

    assert policy is not None
    assert policy.owner == "photo_library_directory:202403"
    assert policy.catch_up_owner == "photo_library_directory:catchup"


@pytest.mark.asyncio
async def test_collect_items_returns_settled_sessions(tmp_path: Path, runtime_paths):
    photos_dir = tmp_path / "photos"
    photos_dir.mkdir()
    photo = photos_dir / "test.jpg"
    photo.write_bytes(b"\xff" * 100)

    reader = _FakeReader(items=[_raw_photo(str(photo))])
    source = _source(
        source_paths=[str(photos_dir)], reader=reader, analysis_features=[]
    )

    ctx = SourceSyncContext(
        connection_id="test-connection",
        source_type="photo_library_directory",
        manual=False,
        last_cursor=None,
        last_success_at=0.0,
        limit=100,
        runtime_paths=runtime_paths,
        plugin_settings={
            "sources": {
                "photo_library_directory": {
                    "source_paths": [str(photos_dir)],
                    "analysis_features": [],
                    "initial_sync_policy": "full",
                }
            }
        },
    )
    result = await source.collect_items(ctx)

    assert len(result.changes) == 1
    assert result.changes[0].payload["photo_count"] == 1
    assert result.changes[0].payload["device_name"] == "Canon EOS R5"
    assert result.changes[0].object_id == source.source_item_identity(
        result.changes[0].payload
    )
    assert result.changes[0].version == source.source_item_version_fingerprint(
        result.changes[0].payload
    )
    assert result.stats["count"] == 1
    assert json.loads(result.next_cursor)["modified_since"] == 1710000000.0


@pytest.mark.asyncio
async def test_collect_items_requires_source_paths(runtime_paths):
    source = _source()
    ctx = SourceSyncContext(
        connection_id="test-connection",
        source_type="photo_library_directory",
        manual=False,
        last_cursor=None,
        last_success_at=0.0,
        limit=100,
        runtime_paths=runtime_paths,
        plugin_settings={},
    )

    with pytest.raises(ValueError, match="Select photo directories"):
        await source.collect_items(ctx)


@pytest.mark.asyncio
async def test_collect_items_uses_cursor_for_incremental_sync(
    tmp_path: Path, runtime_paths
):
    photos_dir = tmp_path / "photos"
    photos_dir.mkdir()
    old_photo = photos_dir / "old.jpg"
    new_photo = photos_dir / "new.jpg"
    old_photo.write_bytes(b"\xff" * 50)
    new_photo.write_bytes(b"\x00" * 50)

    reader = _FakeReader(
        items=[
            _raw_photo(
                str(old_photo),
                asset_local_id="old1",
                file_hash="old1",
                modified_at=1000.0,
                capture_timestamp=1000.0,
            ),
            _raw_photo(
                str(new_photo),
                asset_local_id="new1",
                file_hash="new1",
                modified_at=2000.0,
                capture_timestamp=2000.0,
            ),
        ]
    )
    source = _source(
        source_paths=[str(photos_dir)], reader=reader, analysis_features=[]
    )

    ctx = SourceSyncContext(
        connection_id="test-connection",
        source_type="photo_library_directory",
        manual=False,
        last_cursor=json.dumps({"version": 2, "mode": "incremental", "modified_since": 1500}),
        last_success_at=1500.0,
        limit=100,
        runtime_paths=runtime_paths,
        plugin_settings={
            "sources": {
                "photo_library_directory": {
                    "source_paths": [str(photos_dir)],
                    "analysis_features": [],
                    "initial_sync_policy": "full",
                }
            }
        },
    )
    result = await source.collect_items(ctx)

    assert len(result.changes) == 1
    assert result.changes[0].payload["first_capture_ts"] == 2000.0
    assert result.stats["photos_seen"] == 1
    assert json.loads(result.next_cursor)["modified_since"] == 2000.0


@pytest.mark.asyncio
async def test_collect_items_multi_path_keeps_distinct_sessions(
    tmp_path: Path, runtime_paths
):
    dir_a = tmp_path / "photos_a"
    dir_b = tmp_path / "photos_b"
    dir_a.mkdir()
    dir_b.mkdir()
    photo_a = dir_a / "a.jpg"
    photo_b = dir_b / "b.jpg"
    photo_a.write_bytes(b"\xff" * 50)
    photo_b.write_bytes(b"\xff" * 50)

    items_a = [
        _raw_photo(
            str(photo_a),
            asset_local_id="ha",
            file_hash="ha",
            modified_at=1710000000.0,
            capture_timestamp=1710000000.0,
            camera_make="Canon",
            camera_model="EOS R5",
        )
    ]
    items_b = [
        _raw_photo(
            str(photo_b),
            asset_local_id="hb",
            file_hash="hb",
            modified_at=1710007200.0,
            capture_timestamp=1710007200.0,
            camera_make="Sony",
            camera_model="A7R V",
        )
    ]

    class _MultiPathReader:
        def scan_directory(
            self,
            source_path,
            *,
            limit=500,
            min_modified_at=0.0,
            exclude_patterns=None,
            analysis_features=None,
            **kwargs,
        ):
            if source_path == str(dir_a):
                return ScanResult(items=items_a, total_scanned=1)
            if source_path == str(dir_b):
                return ScanResult(items=items_b, total_scanned=1)
            return ScanResult()

    source = _source(
        source_paths=[str(dir_a), str(dir_b)],
        reader=_MultiPathReader(),
        analysis_features=[],
    )
    ctx = SourceSyncContext(
        connection_id="test-connection",
        source_type="photo_library_directory",
        manual=False,
        last_cursor=None,
        last_success_at=0.0,
        limit=100,
        runtime_paths=runtime_paths,
        plugin_settings={
            "sources": {
                "photo_library_directory": {
                    "source_paths": [str(dir_a), str(dir_b)],
                    "analysis_features": [],
                    "initial_sync_policy": "full",
                }
            }
        },
    )
    result = await source.collect_items(ctx)

    assert len(result.changes) == 2
    assert {change.payload["device_name"] for change in result.changes} == {
        "Canon EOS R5",
        "Sony A7R V",
    }


@pytest.mark.asyncio
async def test_collect_items_exclude_patterns_passed_to_reader(
    tmp_path: Path, runtime_paths
):
    photos = tmp_path / "photos"
    photos.mkdir()
    (photos / "img.jpg").write_bytes(b"\xff" * 50)

    captured_kwargs = {}

    class _CapturingReader:
        def scan_directory(self, source_path, **kwargs):
            captured_kwargs.update(kwargs)
            return ScanResult(items=[], total_scanned=0)

    source = _source(
        source_paths=[str(photos)],
        reader=_CapturingReader(),
        analysis_features=[],
    )
    ctx = SourceSyncContext(
        connection_id="test-connection",
        source_type="photo_library_directory",
        manual=False,
        last_cursor=None,
        last_success_at=0.0,
        limit=100,
        runtime_paths=runtime_paths,
        plugin_settings={
            "sources": {
                "photo_library_directory": {
                    "source_paths": [str(photos)],
                    "exclude_patterns": ["thumbnails", ".cache"],
                    "analysis_features": [],
                    "initial_sync_policy": "full",
                }
            }
        },
    )

    await source.collect_items(ctx)

    assert captured_kwargs.get("exclude_patterns") == ["thumbnails", ".cache"]

def _scan_context(runtime_paths, directory: Path, **settings):
    return SourceSyncContext(
        connection_id="test-connection",
        source_type="photo_library_directory",
        manual=False,
        last_cursor=None,
        last_success_at=None,
        limit=200,
        runtime_paths=runtime_paths,
        plugin_settings={"sources": {"photo_library_directory": {
            "source_paths": [str(directory)], **settings,
        }}},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("recent", [True, False])
async def test_equal_mtime_pagination_keeps_every_asset_once(
    tmp_path: Path, runtime_paths, monkeypatch, recent: bool,
):
    directory = tmp_path / "photos"
    directory.mkdir()
    when = time.time() - (60 if recent else 90_000)
    for index in range(201):
        path = directory / f"{index}.jpg"
        path.write_bytes(str(index).encode())
        os.utime(path, (when, when))

    monkeypatch.setattr("photo_library_core.reader.extract_exif", lambda path: {
        "datetime_original": "2024:02:01 11:23:01", "latitude": 31, "longitude": 121,
    })

    source = _source()
    context = _scan_context(runtime_paths, directory, initial_sync_policy="full")
    first = await source.collect_items(context)
    assert len(first.changes) == 200 and not first.complete
    assert str(directory) not in first.next_cursor
    context.last_cursor = first.next_cursor
    second = await source.collect_items(context)
    assert second.next_cursor != first.next_cursor
    assert len(second.changes) == 1 and second.complete
    changes = first.changes + second.changes
    assert len({change.object_id for change in changes}) == 201
    assert len({change.payload["session_key"] for change in changes}) == 1
    assert all(len(change.payload["member_paths"]) == 1 for change in changes)
    assert all(change.occurred_at == change.payload["first_capture_ts"] for change in changes)

    context.last_cursor = second.next_cursor
    empty = await source.collect_items(context)
    assert empty.complete and empty.changes == [] and empty.next_cursor == context.last_cursor
    assert not list(tmp_path.rglob("file_index.db*"))


@pytest.mark.asyncio
async def test_capture_bounds_exclude_missing_exif_and_outside_directory(
    tmp_path: Path, runtime_paths, monkeypatch,
):
    directory = tmp_path / "photos"
    directory.mkdir()
    start = time.mktime(time.strptime("2024-02-01", "%Y-%m-%d"))
    end = time.mktime(time.strptime("2024-02-02", "%Y-%m-%d"))
    timestamps = {
        "before": "2024:01:31 23:59:59",
        "start": "2024:02:01 00:00:00",
        "end": "2024:02:02 00:00:00",
        "unknown": "",
        "modified_only": "",
    }
    for key in timestamps:
        path = directory / f"{key}.jpg"
        path.write_bytes(key.encode())
        os.utime(path, (start+100, start+100))
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"outside")
    try:
        (directory / "link.jpg").symlink_to(outside)
    except OSError:
        pass

    def extract(path: Path):
        assert path.resolve().parent == directory
        return {
            "datetime_original": timestamps[path.stem],
            "datetime": "2024:02:01 11:00:00" if path.stem == "modified_only" else "",
            "latitude": 31, "longitude": 121,
        }

    monkeypatch.setattr("photo_library_core.reader.extract_exif", extract)
    context = _scan_context(
        runtime_paths, directory,
        initial_sync_policy="custom_range", initial_sync_start_ts=start, initial_sync_end_ts=end,
    )
    batch = await _source().collect_items(context)
    assert [change.occurred_at for change in batch.changes] == [start]
    assert batch.changes[0].payload["member_paths"] == [str(directory / "start.jpg")]
    assert batch.coverage.scope.start == start and batch.coverage.scope.end == end
    # Touching an unchanged photo must not reuse the same version for
    # different raw bytes. The host checks the entire SourceChange digest.
    os.utime(directory / "start.jpg", (start + 200, start + 200))
    context.last_cursor = batch.next_cursor
    replay = await _source().collect_items(context)
    assert replay.changes == batch.changes
    assert replay.next_cursor != batch.next_cursor


@pytest.mark.asyncio
async def test_scan_error_or_removed_source_does_not_return_success(tmp_path, runtime_paths):
    source = _source(reader=_FakeReader(errors=1), source_paths=[str(tmp_path)])
    ctx = _scan_context(runtime_paths, tmp_path)
    with pytest.raises(OSError, match="assets"):
        await source.collect_items(ctx)
    ctx.plugin_settings["sources"][ctx.source_type]["source_paths"] = []
    with pytest.raises(ValueError, match="Select photo directories"):
        await source.collect_items(ctx)


@pytest.mark.asyncio
async def test_first_sync_limits_every_selected_folder_and_keeps_new_only_baseline(tmp_path, runtime_paths):
    from datetime import date, datetime, timedelta

    start = datetime.combine(date.today() - timedelta(days=6), datetime.min.time()).timestamp()
    now = time.time()
    items = [
        _raw_photo(
            str(tmp_path / f"{index}.jpg"), asset_local_id=str(index),
            capture_timestamp=timestamp, modified_at=now - 60, capture_time_source=origin,
        ) for index, (timestamp, origin) in enumerate([
            (start - 1, "exif"), (start, "exif"), (now - 60, "exif"), (now - 60, "modified"),
        ])
    ]
    source = _source(reader=_FakeReader(items))
    default = await source.collect_items(_scan_context(runtime_paths, tmp_path))
    assert [change.occurred_at for change in sorted(default.changes, key=lambda change: change.occurred_at)] == [start, now - 60]
    assert default.coverage.scope.start == start

    new_only = _scan_context(runtime_paths, tmp_path, initial_sync_policy="from_now")
    first = await source.collect_items(new_only)
    assert not first.changes and first.next_cursor
    new_only.last_cursor = first.next_cursor
    second = await source.collect_items(new_only)
    assert first.coverage.scope.start == second.coverage.scope.start

    full = await source.collect_items(_scan_context(runtime_paths, tmp_path, initial_sync_policy="full"))
    assert len(full.changes) == 4
