"""Timeline source for cross-platform media playback sessions."""

from __future__ import annotations

from magi_plugin_sdk.runtime import SourceChange, SourceChangeBatch, SourceCoverage

import asyncio
from datetime import datetime, timezone
from typing import Any

from magi_plugin_sdk import UserContentClearContext
from magi_plugin_sdk.sources import (
    ContentBlock,
    Source,
    SourceMemoryPolicy,
    SourceOutput,
    SourceRecall,
    SourceOutputMetadata,
    SourceSyncContext,
)

from .reader import get_current_media
from .state import MediaSessionStateStore


class SystemMediaTimelineSource(Source):
    """Poll OS media state and flush completed listening sessions."""

    source_id = "timeline.system_media"
    display_name = "System Media"
    source_type = "system_media"
    memory_event_type = "MEDIA_LISTEN_SESSION"
    polling_mode = "interval"
    default_interval = 15
    update_key_fields = ("started_at", "app_id", "title")
    supports_pull_sync = True
    supports_state_flush = True

    memory_policy = SourceMemoryPolicy(
        memory_domain="external_activity",
        ingest_target="l1_only",
        cognition_eligible=True,
        tom_depth="none",
        retention_class="compressible",
        importance_bias=0.4,
        author_type="external",
        content_type="observation",
    )

    def __init__(self, *, state_store: MediaSessionStateStore | None = None) -> None:
        super().__init__()
        self._state_store = state_store or MediaSessionStateStore()
        self._operation_lock = asyncio.Lock()

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def source_item_identity(self, item: dict[str, Any]) -> str:
        # A Windows session can omit the app id even with valid playback
        # samples. Keep the missing-id namespace distinct from real app ids.
        if not str(item.get("app_id") or "").strip():
            item = {**item, "app_id": {"app_name": item.get("app_name") or None}}
        return super().source_item_identity(item)


    async def extract_metadata(self, item: dict[str, Any]) -> SourceOutputMetadata:
        title = str(item.get("title") or "").strip()
        artist = str(item.get("artist") or "").strip()
        album = str(item.get("album") or "").strip()
        if not title:
            return SourceOutputMetadata()

        entities: list[dict[str, Any]] = [
            {
                "mention_text": title,
                "entity_type": "media",
                "canonical_name_hint": title,
            }
        ]
        if artist:
            entities.append(
                {
                    "mention_text": artist,
                    "entity_type": "person",
                    "canonical_name_hint": artist,
                }
            )
        if album:
            entities.append(
                {
                    "mention_text": album,
                    "entity_type": "media",
                    "canonical_name_hint": album,
                }
            )

        attributes: dict[str, Any] = {}
        if artist:
            attributes["artist"] = artist
        if album:
            attributes["album"] = album
        app_name = str(item.get("app_name") or item.get("app_id") or "").strip()
        if app_name:
            attributes["app_name"] = app_name
        attributes["duration_seconds"] = int(item.get("duration_seconds") or 0)

        fact_hint: dict[str, Any] = {
            "subject_ref": "user:self",
            "subject_type": "user",
            "predicate": "LISTENED",
            "object_ref": f"media:{title}",
            "object_type": "media",
            "fact_kind": "interaction_evidence",
            "origin_mode": "source_structured",
            "confidence": 0.9,
            "attributes": attributes,
        }
        observed_at = _parse_started_at(item.get("started_at"))
        if observed_at is not None:
            fact_hint["observed_at"] = observed_at

        return SourceOutputMetadata(
            entities=entities,
            tags=["media", "music", "listening"],
            fact_hints=[fact_hint],
            relation_candidates=[],
        )

    async def collect_items(self, context: SourceSyncContext) -> SourceChangeBatch:
        async with self._operation_lock:
            now = self._now()

            # 1. Poll current OS media state and feed into state store
            media = await get_current_media()
            interrupted = await self._state_store.apply_poll(
                runtime_paths=context.runtime_paths,
                media=media,
                now=now,
            )

            # 2. Flush completed sessions
            items = await self._state_store.flush_completed(
                runtime_paths=context.runtime_paths
            )
            items.sort(key=lambda i: i.get("started_at", ""), reverse=True)

            return SourceChangeBatch(
                changes=[
                    SourceChange(
                        object_id=self.source_item_identity(item),
                        version=self.source_item_version_fingerprint(item),
                        occurred_at=_parse_started_at(item["started_at"]),
                        payload=item,
                    )
                    for item in items
                ],
                coverage=SourceCoverage(
                    checked_at=now.timestamp(),
                    completeness="partial",
                    gaps=["sampling_interrupted" if interrupted else "live_samples_only"],
                ),
                next_cursor=str(now.timestamp()),
                watermark_ts=now.timestamp(),
                stats={"count": len(items)},
            )

    async def flush_runtime_state(
        self, *, runtime_paths: Any, plugin_settings: dict[str, Any]
    ) -> dict[str, Any]:
        _ = plugin_settings
        async with self._operation_lock:
            return await self._state_store.flush_in_progress(
                runtime_paths=runtime_paths,
                now=self._now(),
            )

    async def clear_user_content(self, context: UserContentClearContext) -> None:
        """Clear retained current and completed playback sessions."""
        async with self._operation_lock:
            await self._state_store.clear_user_content(
                runtime_paths=context.runtime_paths,
            )

    async def build_output(self, item: dict[str, Any]) -> SourceOutput:
        started_at = datetime.fromisoformat(str(item["started_at"]))
        duration_seconds = int(item.get("duration_seconds", 0))
        title = str(item.get("title", ""))
        artist = str(item.get("artist", ""))
        album = str(item.get("album", ""))
        app_name = str(item.get("app_name", ""))
        app_id = str(item.get("app_id", ""))

        estimate = f"~{duration_seconds}s"

        if artist:
            headline = f"Listened to '{title}' by {artist} for {estimate}"
            summary = f"Played '{title}' by {artist}"
        else:
            headline = f"Listened to '{title}' for {estimate}"
            summary = f"Played '{title}'"
        if app_name:
            summary += f" ({app_name})"
        summary += f" for {estimate}."

        blocks = [
            ContentBlock(kind="text", value=f"Track: {title}"),
        ]
        if artist:
            blocks.append(ContentBlock(kind="text", value=f"Artist: {artist}"))
        if album:
            blocks.append(ContentBlock(kind="text", value=f"Album: {album}"))
        blocks.append(ContentBlock(kind="text", value=f"App: {app_name or app_id}"))
        blocks.append(ContentBlock(kind="text", value=f"Estimated duration: {duration_seconds}s"))

        return self._build_output(
            recall=SourceRecall(
                detail_fields=("title", "artist", "album", "app_name"), include_title=True,
                label_zh="媒体播放", label_en="Media playback",
            ),
            source_item_id=self.source_item_identity(item),
            activity=self._build_activity(
                source=self._build_activity_facet(
                    code=app_id or app_name.lower().replace(" ", "_") or "media_app",
                    i18n_key=f"apps.{app_id or 'media'}",
                    fallback=app_name or app_id or "Media",
                    embedding_fallback=app_name or app_id or "媒体",
                ),
                action=self._build_activity_facet(
                    code="playback",
                    i18n_key="activity.action.playback",
                    fallback="Playback",
                    embedding_fallback="播放",
                ),
            ),
            narration=self._build_narration(title=headline, body=summary),
            occurred_at=started_at.timestamp(),
            content_blocks=blocks,
            tags=["media", "music", "listening"],
            provenance={
                "source_id": self.source_id,
                "app_name": app_name,
                "app_id": app_id,
                "title": title,
                "artist": artist,
                "album": album,
                "started_at": str(item.get("started_at", "")),
                "ended_at": str(item.get("ended_at", "")),
                "duration_seconds": duration_seconds,
                "duration_estimated": True,
            },
            domain_payload={
                "retention_mode": "analyze_only",
                "title": title,
                "artist": artist,
                "album": album,
                "app_name": app_name,
                "app_id": app_id,
                "started_at": str(item.get("started_at", "")),
                "ended_at": str(item.get("ended_at", "")),
                "duration_seconds": duration_seconds,
                "source_facets": _build_music_source_facets(item),
            },
        )


def _build_music_source_facets(item: dict[str, Any]) -> list[dict[str, Any]]:
    facets: list[dict[str, Any]] = []
    for key, facet_name in (
        ("title", "music.track"),
        ("artist", "music.artist"),
        ("album", "music.album"),
        ("app_name", "music.app"),
        ("app_id", "music.app"),
    ):
        value = str(item.get(key) or "").strip()
        if value:
            facets.append({"name": facet_name, "text": value})
    facets.append({"name": "music.play_count", "numeric": 1})
    facets.append(
        {"name": "music.play_duration_sec", "numeric": int(item.get("duration_seconds") or 0)}
    )
    return facets


def _parse_started_at(raw_value: object) -> float | None:
    if not raw_value:
        return None
    try:
        return datetime.fromisoformat(str(raw_value)).timestamp()
    except ValueError:
        return None
