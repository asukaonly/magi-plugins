"""Read the current, authorized photo without copying it into host storage."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from magi_plugin_sdk.fs import UnsafeManagedPathError, read_managed_bytes
from magi_plugin_sdk.objects import MAX_OBJECT_BYTES, ObjectData, ReleaseResult, SourceObjectRef

from .apple_photos_reader import APPLE_PHOTOS_ASSET_PREFIX, ApplePhotosReader, ApplePhotosReaderError
from .reader import _matches_any_pattern, photo_identity

if TYPE_CHECKING:
    from .source import PhotoLibraryTimelineSource


def _image_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1"):
        return "image/heic"
    return None


class PhotoObjectStore:
    """One source owns all location, identity, and retention decisions."""

    def __init__(self, source: PhotoLibraryTimelineSource, reader: ApplePhotosReader) -> None:
        self._reader = reader
        self._source = source

    async def release(self, ref: SourceObjectRef) -> ReleaseResult:
        """No private copy exists. Only the Photos app or user removes originals."""
        return "retained"

    async def read(self, ref: SourceObjectRef) -> ObjectData | None:
        try:
            return await asyncio.to_thread(self._read, ref)
        except (OSError, ApplePhotosReaderError, UnsafeManagedPathError, ValueError):
            return None

    def _read(self, ref: SourceObjectRef) -> ObjectData | None:
        source = self._source
        item = ref["evidence"]
        if (ref["object_id"] != source.source_item_identity(item)
                or ref["version"] != source.source_item_version_fingerprint(item)):
            return None
        asset_id = item.get("asset_local_id")
        if not isinstance(asset_id, str) or not asset_id:
            return None
        if source.source_mode == "apple_photos":
            if not asset_id.startswith(APPLE_PHOTOS_ASSET_PREFIX):
                return None
            resolved, _ = self._reader.resolve_asset_refs([asset_id], source.photos_library_path)
            if len(resolved) != 1 or resolved[0]["asset_local_id"] != asset_id:
                return None
            if resolved[0]["capture_timestamp"] != item.get("first_capture_ts"):
                return None
            path = Path(resolved[0]["path"])
        elif source.source_mode == "directory":
            members = item.get("member_paths")
            if not isinstance(members, list) or len(members) != 1 or not isinstance(members[0], str):
                return None
            path = Path(members[0])
            if not self._selected(path):
                return None
        else:
            return None
        if not path.is_absolute() or path.is_symlink():
            return None
        data = read_managed_bytes(path, max_bytes=MAX_OBJECT_BYTES)
        if not data or not (media_type := _image_type(data)):
            return None
        if source.source_mode == "directory":
            # Match the scan identity using exactly the bytes being returned.
            if photo_identity(data, len(data)) != asset_id:
                return None
        return data, media_type

    def _selected(self, path: Path) -> bool:
        if not path.is_absolute() or path.resolve() != path:
            return False
        for raw in self._source.source_paths:
            root = Path(raw).expanduser().resolve()
            if root in path.parents:
                relative = path.relative_to(root)
                if not any(
                    _matches_any_pattern(str(member), self._source.exclude_patterns)
                    for member in (relative, *relative.parents) if member != Path(".")
                ):
                    return True
        return False
