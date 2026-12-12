"""Keep each photo as evidence. Session grouping belongs to the timeline."""

from __future__ import annotations

from magi_plugin_sdk.runtime import SourceChange, SourceChangeBatch, SourceCoverage, SourceCoverageScope

import asyncio
import hashlib
import json
import time as _time
from pathlib import Path
from typing import Any

from magi_plugin_sdk import UserContentClearContext
from magi_plugin_sdk.sources import (
    ContentBlock,
    L2BatchPolicy,
    Source,
    SourceMemoryPolicy,
    SourceOutput,
    SourceOutputMetadata,
    SourceSyncContext,
)

from .geocoder import batch_lookup as _geo_batch_lookup, format_location
from .apple_photos_reader import (
    DEFAULT_PHOTOS_LIBRARY_PATH,
    ApplePhotosReader,
)
from .file_index import FileIndexCache
from .locale_data import get_locale_map
from .normalizers import (
    build_session_entity_hints,
    build_session_fact_hints,
    build_session_relation_candidates,
    build_session_retrieval_terms,
    build_session_source_facets,
)
from .reader import PhotoLibraryReader
from .progress import capture_bounds, decode_progress, in_scope, photo_position
from .sessions import aggregate_sessions


class PhotoLibraryTimelineSource(Source):
    """Enforce capture-time selection before preparing each photo for display."""

    source_id = "timeline.photo_library"
    display_name = "Photo Library"
    source_type = "photo_library"
    polling_mode = "interval"
    default_interval = 60
    update_key_fields = ("asset_local_id", "first_capture_ts")
    relation_edge_whitelist = ("OWNS", "VISITED")
    supports_pull_sync = True

    memory_policy = SourceMemoryPolicy(
        retention_class="compressible",
        cognition_eligible=True,
        importance_bias=0.6,
    )

    def __init__(
        self,
        *,
        source_paths: list[str] | None = None,
        source_mode: str = "directory",
        photos_library_path: str = DEFAULT_PHOTOS_LIBRARY_PATH,
        max_items_per_sync: int = 200,
        analysis_features: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
        reader: PhotoLibraryReader | None = None,
        apple_reader: ApplePhotosReader | None = None,
        source_id: str | None = None,
        source_type: str | None = None,
        display_name: str | None = None,
    ) -> None:
        super().__init__()
        if source_id:
            self.source_id = source_id
        if source_type:
            self.source_type = source_type
        if display_name:
            self.display_name = display_name
        self.source_paths = source_paths or []
        self.source_mode = source_mode
        self.photos_library_path = photos_library_path
        self.max_items_per_sync = max_items_per_sync
        self.analysis_features = analysis_features or ["exif"]
        self.exclude_patterns = exclude_patterns or []
        self._reader = reader or PhotoLibraryReader()
        self._apple_reader = apple_reader or ApplePhotosReader()
        self._operation_lock = asyncio.Lock()

    async def clear_user_content(self, context: UserContentClearContext) -> None:
        """Delete the local photo metadata index without touching source state."""

        async with self._operation_lock:
            current_index = getattr(self._reader, "_file_index", None)
            if isinstance(current_index, FileIndexCache):
                await asyncio.to_thread(current_index.close)
            self._reader._file_index = None

            cache_dir = context.runtime_paths.plugin_cache_dir(context.plugin_id)
            await asyncio.to_thread(FileIndexCache(cache_dir).clear_user_content)

    # ------------------------------------------------------------------
    # Identity & dedup
    # ------------------------------------------------------------------

    def source_item_version_fingerprint(self, item: dict[str, Any]) -> str:
        # Recopying a file with a different mtime is not a new capture.
        return super().source_item_version_fingerprint({
            key: value for key, value in item.items() if key != "max_modified_at"
        })


    # ------------------------------------------------------------------
    # L2 batching
    # ------------------------------------------------------------------

    def l2_batch_policy(self, output: SourceOutput) -> L2BatchPolicy | None:
        """Group session events by year-month for higher-level synthesis."""
        ts = output.occurred_at or output.captured_at or _time.time()
        try:
            month = _time.strftime("%Y%m", _time.localtime(ts))
        except (OSError, OverflowError, ValueError):
            month = "unknown"
        owner = f"{self.source_type}:{month}"
        return L2BatchPolicy(
            owner=owner,
            catch_up_owner=f"{self.source_type}:catchup",
            max_events=15,
            min_ready_events=2,
            max_wait_seconds=600,
        )

    # ------------------------------------------------------------------
    # Pull-sync
    # ------------------------------------------------------------------

    async def collect_items(self, context: SourceSyncContext) -> SourceChangeBatch:
        async with self._operation_lock:
            return await self._collect_items(context)

    async def _collect_items(self, context: SourceSyncContext) -> SourceChangeBatch:
        source_settings = (
            context.plugin_settings.get("sources", {}).get(self.source_type, {})
            if isinstance(context.plugin_settings.get("sources", {}), dict)
            else {}
        )
        source_mode = self.source_mode
        if source_settings.get("source_mode", source_mode) != source_mode:
            raise ValueError("Photo source mode does not match this connection")
        progress = decode_progress(context.last_cursor)
        now_ts = _time.time()
        start, end = capture_bounds(source_settings, progress, now_ts)
        backfill = progress["mode"] == "backfill"
        newest_first = source_mode == "apple_photos" and backfill
        after = tuple(progress["after"]) if "after" in progress else None
        min_modified_at = float(progress.get("modified_since", 0))
        limit = max(1, min(self.max_items_per_sync, context.limit))
        scan_options = {
            "limit": limit,
            "min_modified_at": min_modified_at,
            "after": after,
            "capture_after": start,
            "capture_before": end,
        }
        analysis_features = source_settings.get("analysis_features", self.analysis_features)
        scans = []
        if source_mode == "apple_photos":
            path = source_settings.get("photos_library_path", self.photos_library_path)
            result = await asyncio.to_thread(
                self._apple_reader.scan_library, path,
                order_by="capture_timestamp" if newest_first else "modified_at",
                descending=newest_first, **scan_options,
            )
            scans.append((None, result))
        else:
            paths = source_settings.get("source_paths", self.source_paths)
            if not isinstance(paths, list) or not paths or not all(
                isinstance(path, str) and path.strip() for path in paths
            ):
                raise ValueError("Select photo directories before syncing")
            # Never populate an EXIF cache before host authorization.
            for path in dict.fromkeys(paths):
                root = Path(path).expanduser().resolve()
                result = await asyncio.to_thread(
                    self._reader.scan_directory, str(root),
                    exclude_patterns=source_settings.get("exclude_patterns", self.exclude_patterns),
                    analysis_features=analysis_features, **scan_options,
                )
                scans.append((root, result))

        photos = {}
        has_more = False
        total_scanned = 0
        for root, result in scans:
            if result.errors:
                raise OSError("Some photo assets could not be read")
            total_scanned += result.total_scanned
            has_more |= result.has_more
            for photo in result.items:
                if root is not None and root not in Path(photo["path"]).resolve().parents:
                    raise PermissionError("Photo is outside the selected directories")
                key = photo_position(photo, newest_first=newest_first)
                if (after is None or key > after) and in_scope(photo, start, end):
                    photos[key] = photo
        has_more |= len(photos) > limit
        keys = sorted(photos)[:limit]
        if has_more and not keys:
            raise RuntimeError("Photo scan made no progress")
        all_photos = [photos[key] for key in keys]

        # Reverse-geocode only accepted assets on the current page.
        if "geocode" in analysis_features and all_photos:
            cache_dir = context.runtime_paths.plugin_cache_dir(self.plugin_id)
            locale_map = get_locale_map(str(context.plugin_settings.get("locale", "")))
            coords = [
                (float(p["latitude"]), float(p["longitude"]))
                for p in all_photos
                if p.get("latitude") is not None and p.get("longitude") is not None
            ]
            indices = [
                i
                for i, p in enumerate(all_photos)
                if p.get("latitude") is not None and p.get("longitude") is not None
            ]
            if coords:
                geo_results = await asyncio.to_thread(_geo_batch_lookup, coords, cache_dir)
                for idx, geo in zip(indices, geo_results):
                    has_source_location = bool(
                        str(all_photos[idx].get("location_name") or "").strip()
                    )
                    if geo is not None and not has_source_location:
                        all_photos[idx]["location_name"] = format_location(
                            geo, locale_map=locale_map
                        )
                        all_photos[idx]["location_source"] = "geocode"
                        all_photos[idx]["location_country"] = geo.country_code

        changes = []
        high = float(progress.get("high", min_modified_at))
        for photo in all_photos:
            timestamp = float(photo["capture_timestamp"])
            sessions, _ = aggregate_sessions(
                [photo], now_ts=max(now_ts, timestamp), settle_window_seconds=0,
            )
            item = sessions[0]
            item.update({
                "asset_local_id": photo["asset_local_id"],
                "capture_time_source": photo.get("capture_time_source", "unknown"),
                "member_paths": [photo["path"]],
            })
            changes.append(SourceChange(
                object_id=self.source_item_identity(item),
                version=self.source_item_version_fingerprint(item),
                occurred_at=timestamp,
                payload=item,
            ))
            high = max(high, float(photo["modified_at"]))

        # Never move the incremental lower bound until all pages in this
        # scan have drained, including ties in sibling source directories.
        next_progress = {
            "version": 2,
            "mode": progress["mode"] if has_more else "incremental",
            "modified_since": min_modified_at if has_more else high,
            "start": start,
        }
        if has_more:
            next_progress.update({"after": keys[-1], "high": high})

        return SourceChangeBatch(
            changes=changes,
            next_cursor=json.dumps(next_progress, separators=(",", ":"), sort_keys=True),
            watermark_ts=high or context.last_success_at,
            complete=not has_more,
            coverage=SourceCoverage(
                checked_at=now_ts,
                scope=SourceCoverageScope(start=start, end=end),
                completeness="partial",
                gaps=["eligible_local_assets_only"] + (["more_photos"] if has_more else []),
            ),
            stats={
                "count": len(changes), "photos_seen": len(all_photos),
                "total_scanned": total_scanned, "errors": 0,
                "source_mode": source_mode, "has_more": has_more,
                "cursor_kind": "opaque", "sync_phase": progress["mode"],
            },
        )

    # ------------------------------------------------------------------
    # Output building
    # ------------------------------------------------------------------

    async def fetch_item(self, item: dict[str, Any]) -> dict[str, Any]:
        return dict(item)

    async def build_output(self, item: dict[str, Any]) -> SourceOutput:
        device = str(item.get("device_name") or "").strip()
        location = str(item.get("location_name") or "").strip()
        date = str(item.get("date") or "")
        weekday_index = int(
            item.get("weekday_index") if item.get("weekday_index") is not None else -1
        )
        time_of_day_key = str(item.get("time_of_day") or "")
        photo_count = int(item.get("photo_count") or 0)

        weekday_label = self.t(f"weekday.{weekday_index}") if 0 <= weekday_index <= 6 else ""
        time_of_day_label = self.t(f"time_of_day.{time_of_day_key}") if time_of_day_key else ""

        title_bits = [date]
        if weekday_label:
            title_bits.append(weekday_label)
        if time_of_day_label:
            title_bits.append(time_of_day_label)
        if location:
            title_bits.append(location)
        if device:
            title_bits.append(device)
        title = " \u00b7 ".join(title_bits)

        place_label = location or self.t("summary.place_unknown")
        photo_count_label = self.t(
            "summary.photo_count_one" if photo_count == 1 else "summary.photo_count_many",
            count=photo_count,
        )
        when_label = self.t(
            "summary.when",
            weekday=weekday_label,
            time_of_day=time_of_day_label,
            date=date,
        ).strip()
        summary_key = "summary.session_with_device" if device else "summary.session_no_device"
        summary = self.t(
            summary_key,
            when=when_label,
            count=photo_count,
            photo_count=photo_count_label,
            place=place_label,
            device=device,
        ).strip()

        first_ts = float(item.get("first_capture_ts") or 0.0)
        last_ts = float(item.get("last_capture_ts") or 0.0)
        if first_ts and last_ts and last_ts > first_ts:
            try:
                start_str = _time.strftime("%H:%M", _time.localtime(first_ts))
                end_str = _time.strftime("%H:%M", _time.localtime(last_ts))
                summary = self.t(
                    "summary.with_time_range",
                    summary=summary,
                    start=start_str,
                    end=end_str,
                )
            except (OSError, OverflowError, ValueError):
                pass

        # Hero thumbnails: first / middle / last representative.
        reps: list[dict[str, Any]] = list(item.get("representative_photos") or [])
        content_blocks: list[ContentBlock] = []
        hero_indices = (
            [0, len(reps) // 2, len(reps) - 1] if len(reps) >= 3 else list(range(len(reps)))
        )
        seen_paths: set[str] = set()
        for idx in hero_indices:
            path = str(reps[idx].get("path", "")) if 0 <= idx < len(reps) else ""
            if path and path not in seen_paths:
                content_blocks.append(ContentBlock(kind="image", value=path))
                seen_paths.add(path)

        provenance: dict[str, Any] = {
            "source_id": self.source_id,
            "session_key": str(item.get("session_key") or ""),
            "timeline_group": {
                "key": hashlib.sha256(item["session_key"].encode()).hexdigest(),
                "gap_seconds": 90000,
            },
            "capture_time_source": item.get("capture_time_source", "unknown"),
            "date": date,
            "weekday_index": weekday_index if 0 <= weekday_index <= 6 else None,
            "time_of_day": time_of_day_key,
            "device_name": device,
            "device_slug": str(item.get("device_slug") or ""),
            "location_name": location,
            "location_source": str(item.get("location_source") or ""),
            "apple_photos_place_name": str(item.get("apple_photos_place_name") or ""),
            "apple_photos_place_address": str(item.get("apple_photos_place_address") or ""),
            "latitude": item.get("latitude"),
            "longitude": item.get("longitude"),
            "photo_count": photo_count,
            "burst_total": int(item.get("burst_total") or 0),
            "first_capture_ts": first_ts,
            "last_capture_ts": last_ts,
        }

        tags = build_session_retrieval_terms(item)

        domain_payload = {
            "representative_photos": reps,
            "source_facets": build_session_source_facets(item),
        }

        return self._build_output(
            source_item_id=self.source_item_identity(item),
            activity=self._build_activity(
                source=self._build_activity_facet(
                    code="photos",
                    i18n_key="activity.source.photos",
                    fallback="Photos",
                    embedding_fallback="照片",
                ),
                action=self._build_activity_facet(
                    code="capture",
                    i18n_key="activity.action.capture",
                    fallback="Capture",
                    embedding_fallback="拍摄",
                ),
                object=self._build_activity_facet(
                    code="photo",
                    i18n_key="activity.object.photo",
                    fallback="Photo",
                    embedding_fallback="照片",
                ),
                qualifiers={"session_type": "photo_session"},
            ),
            narration=self._build_narration(title=title, body=summary),
            occurred_at=first_ts,
            raw_payload_ref=None,
            content_blocks=content_blocks,
            tags=tags,
            provenance=provenance,
            domain_payload=domain_payload,
        )

    async def extract_metadata(self, item: dict[str, Any]) -> SourceOutputMetadata:
        tags = build_session_retrieval_terms(item)
        return SourceOutputMetadata(
            entities=build_session_entity_hints(item),
            tags=tags,
            fact_hints=build_session_fact_hints(item),
            relation_candidates=build_session_relation_candidates(item),
        )
