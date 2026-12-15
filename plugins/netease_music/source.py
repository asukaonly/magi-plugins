"""Timeline source for NetEase Cloud Music."""

from __future__ import annotations

from magi_plugin_sdk.runtime import SourceChange, SourceChangeBatch, SourceCoverage, SourceCoverageScope

import asyncio
import hashlib
import logging
from datetime import date, datetime, timedelta
import time
from typing import Any

from magi_plugin_sdk import UserContentClearContext
from magi_plugin_sdk.sources import (
    Source,
    ContentBlock,
    SourceMemoryPolicy,
    SourceOutput,
    SourceRecall,
    SourceOutputMetadata,
    SourceSyncContext,
)
from .normalizers import build_music_source_facets, build_netease_url
from .reader import DEFAULT_DB_PATH, NeteaseMusicReader, _millis

logger = logging.getLogger(__name__)

_LASTFM_API_URL = "https://ws.audioscrobbler.com/2.0/"


class NeteaseMusicTimelineSource(Source):
    """Timeline source for NetEase Cloud Music play records."""

    source_id = "timeline.netease_music"
    display_name = "NetEase Cloud Music"
    source_type = "netease_music"
    polling_mode = "interval"
    default_interval = 30
    update_key_fields = ("track_id", "update_time")
    relation_edge_whitelist = ("LISTENED",)
    supports_pull_sync = True

    memory_policy = SourceMemoryPolicy()  # defaults match design

    def __init__(
        self,
        *,
        retention_mode: str | None = None,
        source_path: str | None = None,
        min_play_duration: int = 20,
        reader: NeteaseMusicReader | None = None,
        tag_strategy: str = "off",
        lastfm_api_key: str = "",
    ) -> None:
        super().__init__()
        self.retention_mode = retention_mode or "analyze_only"
        self.source_path = source_path
        self.min_play_duration = min_play_duration
        self._reader = reader or NeteaseMusicReader()
        # Tag extraction strategy: "off" | "builtin" | "lastfm"
        self.tag_strategy = tag_strategy
        self.lastfm_api_key = lastfm_api_key
        # In-process cache keyed by "artist|track" to avoid redundant Last.fm calls
        self._lastfm_cache: dict[str, list[str]] = {}
        self._user_content_lock = asyncio.Lock()

    def source_item_identity(self, item: dict) -> str:
        return f"netease_{item.get('track_id')}_{item.get('update_time')}"


    async def collect_items(self, context: SourceSyncContext) -> SourceChangeBatch:
        prepare_temp_storage = getattr(self._reader, "prepare_temp_storage", None)
        if callable(prepare_temp_storage):
            temp_root = (
                context.runtime_paths.plugin_cache_dir(self.plugin_id)
                / "temporary-database-copies"
                / "netease-music"
            )
            prepare_temp_storage(temp_root)
        source_settings = (
            context.plugin_settings.get("sources", {}).get(self.source_type, {})
            if isinstance(context.plugin_settings.get("sources", {}), dict)
            else {}
        )
        source_path = str(
            source_settings.get("db_path")
            or self.source_path
            or DEFAULT_DB_PATH
        )
        initial_sync_policy = str(source_settings.get("initial_sync_policy") or "lookback_days")
        initial_sync_lookback_days = max(
            1, int(source_settings.get("initial_sync_lookback_days", 7))
        )
        if context.last_cursor is None and initial_sync_policy == "from_now":
            now = time.time()
            return SourceChangeBatch(
                next_cursor=self._reader.initial_position(source_path=source_path), watermark_ts=now,
                coverage=SourceCoverage(checked_at=now),
                stats={"count": 0, "initial_sync_policy": initial_sync_policy},
            )

        start = end = None
        if initial_sync_policy == "custom_range" and not {"initial_sync_start_ts", "initial_sync_end_ts"} <= source_settings.keys():
            start_date = date.fromisoformat(source_settings["initial_sync_start_date"])
            end_date = date.fromisoformat(source_settings["initial_sync_end_date"])
            start = datetime.combine(start_date, datetime.min.time()).timestamp()
            end = datetime.combine(end_date + timedelta(days=1), datetime.min.time()).timestamp()
        elif initial_sync_policy == "lookback_days":
            start_date = date.today() - timedelta(days=initial_sync_lookback_days - 1)
            start = datetime.combine(start_date, datetime.min.time()).timestamp()
        if "initial_sync_start_ts" in source_settings:
            start = float(source_settings["initial_sync_start_ts"])
        if "initial_sync_end_ts" in source_settings:
            end = float(source_settings["initial_sync_end_ts"])
        pull_limit = max(1, context.limit)
        items = self._reader.read_play_records(
            source_path=source_path, min_play_duration=self.min_play_duration, limit=pull_limit,
            last_cursor=context.last_cursor, start_time=start, end_time=end,
        )
        next_cursor = context.last_cursor or "0:"
        watermark_ts = context.last_success_at
        if items:
            latest = items[-1]
            latest_ms = _millis(int(latest["update_time"]))
            next_cursor = f"{latest_ms}:{latest['track_id']}"
            watermark_ts = latest_ms / 1000
        return SourceChangeBatch(
            changes=[
                SourceChange(
                    object_id=self.source_item_identity(item),
                    version=self.source_item_version_fingerprint(item),
                    occurred_at=_millis(int(item["update_time"])) / 1000,
                    payload=item,
                )
                for item in items
            ],
            next_cursor=next_cursor,
            watermark_ts=watermark_ts,
            complete=len(items) < pull_limit,
            coverage=SourceCoverage(
                scope=SourceCoverageScope(start=start, end=end),
                fields=["latest_track_update"],
                checked_at=time.time(),
                completeness="partial",
                gaps=["latest_updates_only"],
            ),
            stats={
                "count": len(items),
                "min_play_duration": self.min_play_duration,
                "initial_sync_policy": initial_sync_policy if context.last_cursor is None else "incremental",
                "has_more": len(items) >= pull_limit,
            },
        )

    async def build_output(self, item: dict) -> SourceOutput:
        track_name = str(item.get("track_name") or "")
        artist_name = str(item.get("artist_name") or "")
        album_name = str(item.get("album_name") or "")
        play_duration_sec = int(item.get("play_duration_sec", 0))
        alias_list: list[str] = list(item.get("track_alias") or [])

        # Display title: "歌名 - 歌手"
        title = f"{track_name} - {artist_name}" if artist_name else track_name

        # Duration as rounded minutes (min 1) for natural language
        duration_min = max(1, round(play_duration_sec / 60))

        # Natural language summary — keeps artist, album, alias in the L1 content
        # field so that BM25 and vector recall can all match on them.
        first_alias = alias_list[0] if alias_list else ""
        if artist_name and first_alias:
            summary = self.t(
                "summary.listened_with_alias",
                track_name=track_name,
                artist_name=artist_name,
                alias=first_alias,
                duration_min=duration_min,
                fallback=f"网易云听歌更新 · {artist_name}的《{track_name}》（{first_alias}），缓存时长{duration_min}分钟",
            )
        elif artist_name and album_name:
            summary = self.t(
                "summary.listened",
                track_name=track_name,
                artist_name=artist_name,
                album_name=album_name,
                duration_min=duration_min,
                fallback=f"网易云听歌更新 · {artist_name}的《{track_name}》（{album_name}），缓存时长{duration_min}分钟",
            )
        elif artist_name:
            summary = self.t(
                "summary.listened_no_album",
                track_name=track_name,
                artist_name=artist_name,
                duration_min=duration_min,
                fallback=f"网易云听歌更新 · {artist_name}的《{track_name}》，缓存时长{duration_min}分钟",
            )
        else:
            summary = self.t(
                "summary.listened_no_artist",
                track_name=track_name,
                duration_min=duration_min,
                fallback=f"网易云听歌更新 · 《{track_name}》，缓存时长{duration_min}分钟",
            )

        # Content blocks: individual fields as L2 context anchors
        content_blocks: list[ContentBlock] = []
        if track_name:
            content_blocks.append(ContentBlock(kind="text", value=track_name))
        if artist_name:
            content_blocks.append(ContentBlock(kind="text", value=artist_name))
        if album_name:
            content_blocks.append(ContentBlock(kind="text", value=album_name))
        for alias in alias_list:
            content_blocks.append(ContentBlock(kind="text", value=alias))

        # Base classification tags (genre tags added in extract_metadata)
        tags = ["netease_music", "music", "listening"]
        if item.get("is_liked"):
            tags.append("liked")

        provenance: dict[str, Any] = {
            "source_id": self.source_id,
            "platform": "netease_music",
            "evidence_type": "latest_track_update",
            "track_id": str(item.get("track_id", "")),
            "track_name": track_name,
            "track_duration_ms": int(item.get("track_duration_ms") or 0),
            "artist_id": str(item.get("artist_id", "")) or None,
            "artist_name": artist_name,
            "album_id": str(item.get("album_id", "")) or None,
            "album_name": album_name,
            "album_cover_url": str(item.get("album_cover_url", "")) or None,
            "play_source": str(item.get("source", "")),
            "play_duration_sec": play_duration_sec,
            "netease_url": build_netease_url(str(item.get("track_id", ""))),
            "is_liked": bool(item.get("is_liked", False)),
            "track_alias": alias_list,
        }

        # Normalize timestamp: Windows stores millis, macOS stores seconds
        occurred_at = float(item.get("update_time", 0.0))
        if occurred_at > 1e12:
            occurred_at = occurred_at / 1000

        return self._build_output(
            recall=SourceRecall(
                detail_fields=("track_name", "artist_name", "album_name", "track_alias"),
                include_title=True, label_zh="网易云音乐", label_en="NetEase Music",
                object_kind="track", relation="distinct",
                object_fields=("track_id",) if item.get("track_id") else (),
            ),
            source_item_id=self.source_item_identity(item),
            activity=self._build_activity(
                source=self._build_activity_facet(
                    code="netease_music",
                    i18n_key="activity.source.netease_music",
                    fallback="NetEase Music",
                    embedding_fallback="网易云音乐",
                ),
                action=self._build_activity_facet(
                    code="listen_music",
                    i18n_key="activity.action.listen_music",
                    fallback="Listening",
                    embedding_fallback="听歌",
                ),
                object=self._build_activity_facet(
                    code="song",
                    i18n_key="activity.object.song",
                    fallback="Song",
                    embedding_fallback="歌曲",
                ),
            ),
            narration=self._build_narration(title=title, body=summary),
            occurred_at=occurred_at,
            content_blocks=content_blocks,
            tags=tags,
            provenance=provenance,
            domain_payload={
                "retention_mode": self.retention_mode,
                "source_facets": build_music_source_facets(item),
            },
        )

    async def extract_metadata(self, item: dict) -> SourceOutputMetadata:
        """Extract entity hints, graph fact hints, and genre tags."""
        track_name = str(item.get("track_name", ""))
        artist_name = str(item.get("artist_name", ""))
        album_name = str(item.get("album_name", ""))

        # Entity hints for L2 Phase 1 anchor injection
        entities: list[dict[str, Any]] = []
        if track_name:
            entities.append(
                {
                    "mention_text": track_name,
                    "entity_type": "media",
                    "canonical_name_hint": track_name,
                }
            )
        if artist_name:
            entities.append(
                {
                    "mention_text": artist_name,
                    "entity_type": "person",
                    "canonical_name_hint": artist_name,
                }
            )
        if album_name:
            entities.append(
                {
                    "mention_text": album_name,
                    "entity_type": "media",
                    "canonical_name_hint": album_name,
                }
            )

        # Source-owned LISTENED evidence (rule-based, no LLM needed).
        fact_hints: list[dict[str, Any]] = []
        if track_name:
            fact_hint = {
                "subject_ref": "user:self",
                "subject_type": "user",
                "predicate": "LISTENED",
                "object_ref": f"media:{track_name}",
                "object_type": "media",
                "fact_kind": "interaction_evidence",
                "origin_mode": "source_structured",
                "confidence": 1.0,
            }
            observed_at = item.get("update_time")
            if observed_at:
                observed_ts = float(observed_at)
                fact_hint["observed_at"] = observed_ts / 1000 if observed_ts > 1e12 else observed_ts
            fact_hints.append(fact_hint)

        # Genre/style tags from configured strategy
        genre_tags = await self._extract_genre_tags(item)

        return SourceOutputMetadata(
            entities=entities,
            tags=genre_tags,
            fact_hints=fact_hints,
            relation_candidates=[],
        )

    # ------------------------------------------------------------------
    # Tag extraction helpers
    # ------------------------------------------------------------------

    async def _extract_genre_tags(self, item: dict) -> list[str]:
        """Return genre/style tags according to the configured strategy."""
        if self.tag_strategy == "builtin":
            # Use track alias strings as contextual tag signals.
            # Coverage depends on local cache; alias is often empty for older records.
            alias_list: list[str] = list(item.get("track_alias") or [])
            return alias_list
        if self.tag_strategy == "lastfm" and self.lastfm_api_key and item.get("_allow_external_enrichment") is True:
            artist = str(item.get("artist_name", ""))
            track = str(item.get("track_name", ""))
            return await self._fetch_lastfm_tags(artist, track)
        return []

    async def _fetch_lastfm_tags(self, artist: str, track: str) -> list[str]:
        async with self._user_content_lock:
            return await self._fetch_lastfm_tags_locked(artist, track)

    async def _fetch_lastfm_tags_locked(self, artist: str, track: str) -> list[str]:
        """Query Last.fm track.getTopTags (and artist.getTopTags as fallback).

        Results are cached in memory for the lifetime of the source instance
        to avoid duplicate API calls during batch syncs.
        """
        if not artist or not track or not _LASTFM_API_URL.startswith("https://"):
            return []

        cache_key = hashlib.sha256(f"{artist.lower()}|{track.lower()}".encode()).hexdigest()
        if cache_key in self._lastfm_cache:
            return self._lastfm_cache[cache_key]

        tags: list[str] = []
        try:
            import aiohttp

            params_track = {
                "method": "track.gettoptags",
                "artist": artist,
                "track": track,
                "api_key": self.lastfm_api_key,
                "autocorrect": "1",
                "format": "json",
            }
            params_artist = {
                "method": "artist.gettoptags",
                "artist": artist,
                "api_key": self.lastfm_api_key,
                "autocorrect": "1",
                "format": "json",
            }
            timeout = aiohttp.ClientTimeout(total=6)
            async with aiohttp.ClientSession() as session:
                # Track-level tags
                async with session.get(
                    _LASTFM_API_URL, params=params_track, timeout=timeout, allow_redirects=False
                ) as resp:
                    data = await resp.json(content_type=None)
                track_tags = [
                    t["name"]
                    for t in (data.get("toptags") or {}).get("tag", [])
                    if int(t.get("count", 0)) >= 5
                ]
                tags.extend(track_tags[:5])

                # Artist-level tags as supplementary genre signal when track tags are sparse
                if len(tags) < 3:
                    async with session.get(
                        _LASTFM_API_URL, params=params_artist, timeout=timeout, allow_redirects=False
                    ) as resp2:
                        data2 = await resp2.json(content_type=None)
                    artist_tags = [
                        t["name"]
                        for t in (data2.get("toptags") or {}).get("tag", [])
                        if int(t.get("count", 0)) >= 10
                    ]
                    for at in artist_tags[:3]:
                        if at not in tags:
                            tags.append(at)

        except Exception as exc:
            logger.debug("Last.fm tag fetch failed: %s", type(exc).__name__)

        # Deduplicate while preserving order
        seen: set[str] = set()
        deduped: list[str] = []
        for t in tags:
            key = t.lower()
            if key not in seen:
                seen.add(key)
                deduped.append(t)

        self._lastfm_cache[cache_key] = deduped
        return deduped

    async def clear_user_content(self, context: UserContentClearContext) -> None:
        """Clear temporary copies and derived tags without changing source progress."""

        async with self._user_content_lock:
            self._lastfm_cache.clear()
            clear_temp_copies = getattr(self._reader, "clear_temp_copies", None)
            if callable(clear_temp_copies):
                temp_root = (
                    context.runtime_paths.plugin_cache_dir(context.plugin_id)
                    / "temporary-database-copies"
                    / "netease-music"
                )
                clear_temp_copies(temp_root)
