"""Shared browser history timeline source base."""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
import time
from typing import Any

from magi_plugin_sdk import UserContentClearContext
from magi_plugin_sdk.runtime import SourceChange, SourceChangeBatch, SourceCoverage, SourceCoverageScope
from magi_plugin_sdk.sources import (
    ContentBlock,
    L2BatchPolicy,
    Source,
    SourceMemoryPolicy,
    SourceOutput,
    SourceOutputMetadata,
    SourceSyncContext,
)

from .recall import page_recall
from .normalizers import (
    build_fact_hints,
    build_relation_candidates,
    build_source_facets,
    normalize_domain,
    parse_title_entities,
)
from .visit_reader import VisitReader


class BaseBrowserHistoryTimelineSource(Source):
    """Shared pull-sync source backed by a local browser history SQLite database."""

    source_id = "timeline.browser_history"
    display_name = "Browser History"
    source_type = "browser_history"
    browser_code = "browser"
    browser_label = "Browser"
    polling_mode = "interval"
    default_interval = 30
    update_key_fields = ("visit_id",)
    relation_edge_whitelist = ("VIEWED",)
    supports_pull_sync = True

    # P2 frequency gate: only domains visited >= this many times drive LLM interest
    # extraction; a casual one-off visit stays structured-only (no INTERESTED_IN from a
    # single title). promotion_key=domain is emitted per event in build_output.
    memory_policy = SourceMemoryPolicy(promotion_threshold=3)

    def __init__(
        self,
        *,
        reader: VisitReader,
        retention_mode: str | None = None,
        source_path: str | None = None,
        profile: str = "Default",
        merge_window_minutes: int = 30,
    ) -> None:
        super().__init__()
        self.retention_mode = retention_mode or "analyze_only"
        self.source_path = source_path
        self.profile = profile
        self.merge_window_minutes = merge_window_minutes
        self._reader = reader

    def source_item_identity(self, item: dict[str, Any]) -> str:
        return super().source_item_version_fingerprint({
            key: item.get(key) for key in ("profile_key", "profile", "visit_id", "visit_time")
        })

    def l2_batch_policy(self, output: SourceOutput) -> L2BatchPolicy | None:
        profile = str(output.provenance.get("profile") or self.profile or "").strip()
        ts = output.occurred_at or output.captured_at or time.time()
        try:
            day = time.strftime("%Y%m%d", time.localtime(ts))
        except (OSError, OverflowError, ValueError):
            day = "unknown"
        owner = f"{self.source_type}:{profile or 'default'}:{day}"
        return L2BatchPolicy(
            owner=owner,
            catch_up_owner=f"{self.source_type}:{profile or 'default'}:catchup",
            max_events=20,
            min_ready_events=8,
            max_wait_seconds=300,
        )

    async def collect_items(self, context: SourceSyncContext) -> SourceChangeBatch:
        prepare_temp_storage = getattr(self._reader, "prepare_temp_storage", None)
        if callable(prepare_temp_storage):
            temp_root = (
                context.runtime_paths.plugin_cache_dir(self.plugin_id)
                / "temporary-database-copies"
                / "browser-history"
            )
            await asyncio.to_thread(prepare_temp_storage, temp_root)
        source_settings = (
            context.plugin_settings.get("sources", {}).get(self.source_type, {})
            if isinstance(context.plugin_settings.get("sources", {}), dict)
            else {}
        )
        source_path = str(source_settings.get("source_path") or self.source_path or "")
        profile = str(source_settings.get("profile") or self.profile or "")
        self.merge_window_minutes = max(
            0, int(source_settings.get("merge_window_minutes", self.merge_window_minutes))
        )
        policy = str(source_settings.get("initial_sync_policy") or "lookback_days")
        start = source_settings.get("initial_sync_start_ts")
        end = source_settings.get("initial_sync_end_ts")
        if policy not in {"from_now", "lookback_days", "full"}:
            raise ValueError("Unsupported sync policy for browser history")
        if policy != "full" and start is None:
            raise ValueError("Browser history requires a confirmed start time")
        domain_patterns = _compile_domain_patterns(source_settings.get("filter_domains"))
        keyword_terms = _normalize_keywords(source_settings.get("filter_keywords"))
        limit = max(1, context.limit)
        page = await asyncio.to_thread(
            self._reader.read_visits, source_path=source_path, profile=profile, limit=limit,
            last_cursor=context.last_cursor, start=start, end=end,
        )
        # Excluded visits still advance the page. Grouping is display-only so
        # another visit to the same page on the next pull remains a separate fact.
        items = [
            item for item in page.visits
            if not _item_matches_filters(item, domain_patterns, keyword_terms)
        ]
        complete = len(page.visits) < limit
        return SourceChangeBatch(
            changes=[
                SourceChange(
                    object_id=self.source_item_identity(item),
                    version=self.source_item_version_fingerprint(item),
                    occurred_at=item["visit_time"],
                    payload=item,
                )
                for item in items
            ],
            next_cursor=page.next_cursor,
            watermark_ts=max((item["visit_time"] for item in page.visits), default=context.last_success_at),
            complete=complete,
            coverage=SourceCoverage(
                scope=SourceCoverageScope(start=start, end=end),
                checked_at=time.time(),
                completeness="unknown" if complete else "partial",
                gaps=[] if complete else ["more_visits"],
            ),
            stats={
                "count": len(items),
                "profile": profile,
                "raw_count": len(page.visits),
                "initial_sync_policy": policy if context.last_cursor is None else "incremental",
                "filtered_count": len(page.visits) - len(items),
                "merge_window_minutes": self.merge_window_minutes,
                "has_more": not complete,
            },
        )

    async def clear_user_content(self, context: UserContentClearContext) -> None:
        """Remove crash-residual database copies without touching browser data."""

        clear_temp_copies = getattr(self._reader, "clear_temp_copies", None)
        if callable(clear_temp_copies):
            temp_root = (
                context.runtime_paths.plugin_cache_dir(context.plugin_id)
                / "temporary-database-copies"
                / "browser-history"
            )
            await asyncio.to_thread(clear_temp_copies, temp_root)

    async def build_output(self, item: dict[str, Any]) -> SourceOutput:
        url = str(item.get("canonical_url") or item.get("url") or "")
        title = str(item.get("title") or item.get("domain") or url or "Visited page")
        domain = str(item.get("domain") or normalize_domain(url))
        merged_visit_count = max(1, int(item.get("merged_visit_count") or 1))
        if merged_visit_count == 1:
            summary = self.t("summary.single_visit", title=title)
        else:
            summary = self.t("summary.multiple_visits", title=title, count=merged_visit_count)
        content_blocks = [
            ContentBlock(kind="text", value=url),
        ]
        if title:
            content_blocks.append(ContentBlock(kind="text", value=title))
        return self._build_output(
            recall=page_recall(url, item.get("visit_id")),
            source_item_id=self.source_item_identity(item),
            activity=self._build_activity(
                source=self._build_activity_facet(
                    code=self.browser_code,
                    i18n_key=f"activity.source.{self.browser_code}",
                    fallback=self.browser_label,
                    embedding_fallback=self.browser_label,
                ),
                action=self._build_activity_facet(
                    code="browse",
                    i18n_key="activity.action.browse",
                    fallback="Browsing",
                    embedding_fallback="浏览",
                ),
                object=self._build_activity_facet(
                    code="web_page",
                    i18n_key="activity.object.page",
                    fallback="Page",
                    embedding_fallback="网页",
                ),
            ),
            narration=self._build_narration(title=title, body=summary),
            occurred_at=float(item.get("visit_time") or 0.0),
            content_blocks=content_blocks,
            tags=[tag for tag in (self.source_type, domain) if tag],
            provenance={
                "source_id": self.source_id,
                "browser": self.browser_code,
                "profile": str(item.get("profile") or self.profile),
                "visit_id": str(item.get("visit_id") or ""),
                "first_visit_id": str(item.get("first_visit_id") or item.get("visit_id") or ""),
                "last_visit_id": str(item.get("last_visit_id") or item.get("visit_id") or ""),
                "merged_visit_count": merged_visit_count,
                "timeline_group": {
                    "key": item.get("burst_merge_key") or "",
                    "gap_seconds": self.merge_window_minutes * 60,
                },
                "merge_window_minutes": self.merge_window_minutes,
                "burst_start_time": float(
                    item.get("burst_start_time") or item.get("visit_time") or 0.0
                ),
                "burst_end_time": float(
                    item.get("burst_end_time") or item.get("visit_time") or 0.0
                ),
                "domain": domain,
                "from_visit": str(item.get("from_visit") or ""),
                "transition": str(item.get("transition") or ""),
                "canonical_url": url,
            },
            domain_payload={
                "retention_mode": self.retention_mode,
                "promotion_key": domain,
                "source_facets": build_source_facets(item),
            },
        )

    async def extract_metadata(self, item: dict[str, Any]) -> SourceOutputMetadata:
        domain = str(item.get("domain") or normalize_domain(str(item.get("url") or "")))
        title = str(item.get("title") or "")
        entity_hints = parse_title_entities(title, domain)
        return SourceOutputMetadata(
            entities=entity_hints,
            tags=[tag for tag in (self.source_type, domain) if tag],
            fact_hints=build_fact_hints(item),
            relation_candidates=build_relation_candidates(item),
        )


def _compile_domain_patterns(values: Any) -> list[re.Pattern[str]]:
    """Compile user-supplied regular expressions for domain filtering."""

    if not isinstance(values, (list, tuple)):
        return []
    patterns: list[re.Pattern[str]] = []
    for raw in values:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            patterns.append(re.compile(text, re.IGNORECASE))
        except re.error as exc:
            raise ValueError("Invalid browser domain exclusion rule") from exc
    return patterns


def _normalize_keywords(values: Any) -> list[str]:
    """Normalize user-supplied keyword filters to lowercase, non-empty strings."""

    if not isinstance(values, (list, tuple)):
        return []
    keywords: list[str] = []
    for raw in values:
        text = str(raw or "").strip().lower()
        if text:
            keywords.append(text)
    return keywords


def _item_matches_filters(
    item: dict[str, Any],
    domain_patterns: list[re.Pattern[str]],
    keyword_terms: list[str],
) -> bool:
    """Return True when the visit should be dropped before AI analysis."""

    domain = str(item.get("domain") or "").lower()
    if domain_patterns and domain:
        for pattern in domain_patterns:
            if pattern.search(domain):
                return True
    if keyword_terms:
        haystack_parts = [
            str(item.get("title") or ""),
            str(item.get("url") or ""),
            str(item.get("canonical_url") or ""),
        ]
        haystack = " ".join(haystack_parts).lower()
        for keyword in keyword_terms:
            if keyword in haystack:
                return True
    return False
