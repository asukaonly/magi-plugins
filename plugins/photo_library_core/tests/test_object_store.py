from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from magi_plugin_sdk.worker_catalog import WorkerCatalog
from sdk_test_support import bind_test_plugin, load_plugin

from photo_library_core.apple_photos_reader import ApplePhotosReader
from photo_library_core.reader import _file_hash_quick
from photo_library_core.source import PhotoLibraryTimelineSource


def _ref(source, asset_id, path):
    payload = {
        "asset_local_id": asset_id,
        "first_capture_ts": 1710000000.0,
        "member_paths": [str(path)],
    }
    return {
        "object_id": source.source_item_identity(payload),
        "version": source.source_item_version_fingerprint(payload),
        "evidence": payload,
    }


@pytest.mark.parametrize("plugin_id", ["apple-photos", "local-photos"])
def test_real_photo_sources_register_worker_store(plugin_id):
    root = Path(__file__).resolve().parents[2]
    plugin = bind_test_plugin(load_plugin(root / plugin_id / "plugin.toml"))
    catalog = WorkerCatalog(plugin)
    entry, = catalog.describe()["get_sources"]
    assert entry["object_store"] == "object-store:0"
    assert callable(catalog.method(entry["object_store"], "stream"))


@pytest.mark.asyncio
async def test_apple_photo_resolves_live_uuid_ignores_journal_path_and_keeps_original(tmp_path):
    current = tmp_path / "current.jpg"
    data = b"\xff\xd8\xffphoto"
    current.write_bytes(data)
    photo = SimpleNamespace(
        uuid="UUID", path=str(current), date=datetime.fromtimestamp(1710000000, timezone.utc),
    )
    lookups = []

    def query(**kwargs):
        lookups.append(kwargs["uuid"])
        return [photo]

    reader = ApplePhotosReader(photosdb_factory=lambda _: SimpleNamespace(photos=query))
    source = PhotoLibraryTimelineSource(source_mode="apple_photos", apple_reader=reader)
    ref = _ref(source, "apple-photos:UUID", tmp_path / "stale.jpg")
    assert await source.object_store.read(ref) == (data, "image/jpeg")
    assert lookups == [["UUID"]]
    photo.hidden = True
    assert await source.object_store.read(ref) is None
    photo.hidden = False
    photo.intrash = True
    assert await source.object_store.read(ref) is None
    assert await source.object_store.release(ref) == "retained"
    assert current.read_bytes() == data


@pytest.mark.asyncio
async def test_directory_store_checks_selection_exclusions_and_current_contents(tmp_path):
    root = tmp_path.resolve() / "photos"
    root.mkdir()
    current = root / "day.jpg"
    data = b"\xff\xd8\xffphoto"
    current.write_bytes(data)
    source = PhotoLibraryTimelineSource(source_paths=[str(root)])
    ref = _ref(source, _file_hash_quick(current), current)
    assert await source.object_store.read(ref) == (data, "image/jpeg")
    assert await source.object_store.read({**ref, "version": "wrong"}) is None
    source.exclude_patterns.append("day.*")
    assert await source.object_store.read(ref) is None
    source.exclude_patterns.clear()
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(data)
    assert await source.object_store.read(_ref(source, _file_hash_quick(outside), outside)) is None
    current.write_bytes(b"\xff\xd8\xffreplaced")
    assert await source.object_store.read(ref) is None
    assert await source.object_store.release(ref) == "retained"
    assert current.exists()
