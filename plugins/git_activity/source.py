"""Timeline source for Git Activity."""
from __future__ import annotations

from magi_plugin_sdk.runtime import SourceChange, SourceChangeBatch, SourceCoverage, SourceCoverageScope

import json
import hashlib
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from magi_plugin_sdk.sources import (
    ContentBlock,
    Source,
    SourceMemoryPolicy,
    SourceOutput,
    SourceRecall,
    SourceOutputMetadata,
    SourceSyncContext,
)

from .filters import SensitiveMessageFilter
from .normalizers import normalize_git_activity
from .reader import GitReflogReader, is_git_repo


DEFAULT_SESSION_WINDOW_SECONDS = 30 * 60
DEFAULT_MAX_MESSAGES_PER_SESSION = 5


class GitActivitySource(Source):
    """Timeline source for Git Activity data."""

    source_id = "timeline.git_activity"
    display_name = "Git Activity"
    source_type = "git_activity"
    polling_mode = "interval"
    default_interval = 30  # 30 minutes
    update_key_fields = ("source_item_id",)
    relation_edge_whitelist = ("COMMITTED", "CHECKED_OUT", "MERGED", "REBASED")
    supports_pull_sync = True

    # structured-only: git's L1 content is just an operation-count summary, so the LLM
    # adds little. We emit a deterministic `user COMMITTED software:<repo>` edge via
    # extract_metadata and skip phase1/2 (cost win, no loss of the repo signal).
    memory_policy = SourceMemoryPolicy(
        cognition_eligible=True,
        importance_bias=0.35,
        allow_llm_extraction=False,
    )

    def __init__(
        self,
        *,
        retention_mode: Optional[str] = None,
        repos: Optional[list[str]] = None,
        l3_summary_enabled: bool = True,
    ):
        super().__init__()
        self.retention_mode = retention_mode or "analyze_only"
        self._repos = repos or []
        self._gap_minutes = DEFAULT_SESSION_WINDOW_SECONDS // 60
        self._readers: dict[str, Optional[GitReflogReader]] = {}
        self.memory_policy = SourceMemoryPolicy(
            cognition_eligible=bool(l3_summary_enabled),
            importance_bias=0.35,
            allow_llm_extraction=False,
        )

    async def extract_metadata(self, item: dict) -> SourceOutputMetadata:
        """Only explicitly observed commits can support a COMMITTED claim."""
        repo_path = str(item.get("repo_path") or "")
        repo_name = Path(repo_path).name if repo_path else ""
        if not repo_name:
            return SourceOutputMetadata()
        operations = item.get("operation_counts") or {}
        committed = int(operations.get("commit", 0)) > 0 or item.get("activity_type") == "commit"
        return SourceOutputMetadata(
            entities=[
                {
                    "mention_text": repo_name,
                    "entity_type": "software",
                    "canonical_name_hint": repo_name,
                }
            ],
            fact_hints=[
                {
                    "subject_ref": "user:self",
                    "subject_type": "user",
                    "predicate": "COMMITTED",
                    "object_ref": f"software:{repo_name}",
                    "object_type": "software",
                    "fact_kind": "interaction_evidence",
                    "origin_mode": "source_structured",
                    "confidence": 1.0,
                }
            ] if committed else [],
        )

    def _get_reader(self, repo_path: str) -> Optional[GitReflogReader]:
        """Get or create a reader for a repository."""
        if repo_path not in self._readers:
            expanded_path = str(Path(repo_path).expanduser().resolve())
            reader = GitReflogReader(expanded_path)
            if reader.is_available():
                self._readers[repo_path] = reader
        return self._readers.get(repo_path)

    def _get_filter(self, settings: dict[str, Any]) -> SensitiveMessageFilter:
        """Get or create the sensitive message filter."""
        mode = settings.get("sensitive_mode", "redact")
        additional_keywords = settings.get("sensitive_keywords", [])
        return SensitiveMessageFilter(
            mode=mode,
            additional_keywords=additional_keywords,
        )

    def source_item_identity(self, item: dict) -> str:
        """Generate unique identity for a source item."""
        source_item_id = str(item.get("source_item_id") or "").strip()
        if source_item_id:
            return source_item_id

        return self.source_item_version_fingerprint({
            key: item.get(key) for key in (
                "repo_path", "timestamp", "old_sha", "new_sha", "operation_counts",
            )
        })

    def _repo_hash(self, repo_path: str) -> str:
        """Return a short stable hash for a repository path."""
        normalized = str(repo_path or "unknown").replace("\\", "/").rstrip("/")
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def _coerce_timestamp(self, value: Any) -> float | None:
        """Convert common timestamp representations into Unix seconds."""
        if isinstance(value, datetime):
            return float(value.timestamp())
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str) and value.strip():
            try:
                return float(value)
            except ValueError:
                return None
        return None

    def _operation_summary(self, operation_counts: dict[str, int]) -> str:
        """Render compact operation counts for narration and content blocks."""
        parts = []
        for operation, count in Counter(operation_counts).most_common():
            if count <= 0:
                continue
            parts.append(operation if count == 1 else f"{operation} {count}")
        return ", ".join(parts) if parts else "activity"

    def _format_time_range(self, start_ts: float, end_ts: float) -> str:
        """Render a compact local time range."""
        start = datetime.fromtimestamp(start_ts)
        end = datetime.fromtimestamp(end_ts)
        if start.date() == end.date():
            return f"{start:%Y-%m-%d %H:%M}-{end:%H:%M}"
        return f"{start:%Y-%m-%d %H:%M}-{end:%Y-%m-%d %H:%M}"

    def _new_session(self, item: dict[str, Any], *, max_messages: int) -> dict[str, Any]:
        """Create a new session aggregate from one reflog item."""
        timestamp = self._coerce_timestamp(item.get("timestamp")) or time.time()
        repo_path = str(item.get("repo_path") or "")
        repo_name = Path(repo_path).name if repo_path else "unknown"
        activity_type = str(item.get("activity_type") or "other")
        message = str(item.get("message") or "").strip()
        author = str(item.get("author") or "").strip()
        return {
            "repo_path": repo_path,
            "repo_name": repo_name,
            "activity_type": "session",
            "session_start_ts": timestamp,
            "session_end_ts": timestamp,
            "timestamp": timestamp,
            "modified_at": timestamp,
            "operation_counts": {activity_type: 1},
            "operation_summary": self._operation_summary({activity_type: 1}),
            "activity_count": 1,
            "first_sha": str(item.get("old_sha") or ""),
            "last_sha": str(item.get("new_sha") or ""),
            "old_sha": str(item.get("old_sha") or ""),
            "new_sha": str(item.get("new_sha") or ""),
            "authors": [author] if author else [],
            "representative_messages": [message] if message and max_messages > 0 else [],
            "sensitive_redacted": bool(item.get("sensitive_redacted")),
        }

    def _finalize_session(self, session: dict[str, Any]) -> dict[str, Any]:
        """Finalize derived fields for a session aggregate."""
        finalized = dict(session)
        start_ts = float(finalized.get("session_start_ts") or finalized.get("session_end_ts") or time.time())
        end_ts = float(finalized.get("session_end_ts") or start_ts)
        finalized["source_item_id"] = self.source_item_identity(finalized)
        finalized["time_range"] = self._format_time_range(start_ts, end_ts)
        finalized["operation_summary"] = self._operation_summary(dict(finalized.get("operation_counts") or {}))
        return finalized

    async def collect_items(self, context: SourceSyncContext) -> SourceChangeBatch:
        """Collect git activity data from configured repositories."""
        source_settings = (
            context.plugin_settings.get("sources", {}).get(self.source_type, {})
            if isinstance(context.plugin_settings.get("sources", {}), dict)
            else {}
        )

        repos = source_settings.get("repos", self._repos)
        if not isinstance(repos, list) or not repos or not all(isinstance(p, str) and p.strip() for p in repos):
            raise ValueError("Select repositories before syncing")
        selected = list(dict.fromkeys(str(Path(p).expanduser().resolve()) for p in repos))
        if any(not is_git_repo(path) for path in selected):
            raise FileNotFoundError("A selected Git repository is unavailable")

        progress = json.loads(context.last_cursor) if context.last_cursor else {}
        previous = progress.get("repos", {})
        policy = source_settings.get("initial_sync_policy", "lookback_days")
        now = time.time()
        start = source_settings.get("initial_sync_start_ts")
        end = source_settings.get("initial_sync_end_ts")
        if policy == "custom_range" and (start is None or end is None):
            first = date.fromisoformat(source_settings["initial_sync_start_date"])
            last = date.fromisoformat(source_settings["initial_sync_end_date"])
            start = datetime.combine(first, datetime.min.time()).timestamp()
            end = datetime.combine(last + timedelta(days=1), datetime.min.time()).timestamp()
        elif policy == "lookback_days" and start is None:
            days = max(1, int(source_settings.get("initial_sync_lookback_days", 30)))
            first = date.today() - timedelta(days=days - 1)
            start = datetime.combine(first, datetime.min.time()).timestamp()
        if policy == "from_now":
            start = max(float(progress.get("started_at") or now), float(start or 0))

        self._gap_minutes = max(0, int(source_settings.get("session_window_minutes", DEFAULT_SESSION_WINDOW_SECONDS // 60)))
        max_messages = max(0, int(source_settings.get("max_messages_per_session", DEFAULT_MAX_MESSAGES_PER_SESSION)))
        msg_filter = self._get_filter(source_settings)
        # Emit session-shaped observations with one stable reflog action each.
        # The presentation layer can group them without replacing any evidence.
        observations = {}
        next_by_repo = {}
        blocked_count = raw_count = 0
        more = False
        limit = max(1, min(int(context.limit or 200), 10000 // len(selected)))
        for path in selected:
            reader = self._get_reader(path)
            if reader is None:
                raise FileNotFoundError("Git history is unavailable for a selected repository")
            key = self._repo_hash(path)
            anchor = previous.get(key, "")
            activities = reader.read_activities(start_timestamp=start, end_timestamp=end, after=anchor, limit=limit)
            more |= len(activities) >= limit
            raw_count += len(activities)
            for activity in activities:
                anchor = GitReflogReader.anchor(activity)
                message = msg_filter.process(activity.message)
                if message is None:
                    blocked_count += 1
                    continue
                item = self._finalize_session(self._new_session({
                    "repo_path": path,
                    "activity_type": activity.activity_type,
                    "old_sha": activity.old_sha,
                    "new_sha": activity.new_sha,
                    "message": message,
                    "author": activity.author,
                    "timestamp": activity.timestamp.timestamp(),
                    "sensitive_redacted": message != activity.message,
                }, max_messages=max_messages))
                observations[item["source_item_id"]] = item
            next_by_repo[key] = anchor

        return SourceChangeBatch(
            changes=[
                SourceChange(
                    object_id=key, version=self.source_item_version_fingerprint(item),
                    occurred_at=item["timestamp"], payload=item,
                )
                for key, item in observations.items()
            ],
            next_cursor=json.dumps({"repos": next_by_repo, "started_at": start}, sort_keys=True),
            watermark_ts=now,
            complete=not more,
            coverage=SourceCoverage(
                scope=SourceCoverageScope(start=start, end=end),
                checked_at=time.time(),
                completeness="partial" if more else "unknown",
                gaps=["more_actions"] if more else [],
            ),
            stats={
                "count": len(observations), "raw_activity_count": raw_count,
                "blocked_count": blocked_count, "repos_processed": len(selected),
                "session_window_minutes": self._gap_minutes, "has_more": more,
            },
        )

    async def build_output(self, item: dict) -> SourceOutput:
        """Build a SourceOutput from a git activity item."""
        # Normalize the item
        normalized_data = normalize_git_activity(item, self)

        occurred_at = float(normalized_data.get("occurred_at") or time.time())

        # Build content blocks
        repo_path = item.get("repo_path", "")
        repo_name = Path(repo_path).name if repo_path else "unknown"
        activity_type = str(item.get("activity_type", "other"))
        provenance = normalized_data["provenance"]
        operation_summary = str(provenance.get("operation_summary") or item.get("operation_summary") or activity_type)
        time_range = str(provenance.get("time_range") or item.get("time_range") or "")
        first_sha = str(provenance.get("first_sha") or item.get("first_sha") or item.get("old_sha") or "")
        last_sha = str(provenance.get("last_sha") or item.get("last_sha") or item.get("new_sha") or "")
        representative_messages = [str(message) for message in provenance.get("representative_messages", []) if str(message).strip()]

        # Get translated activity type name
        activity_type_name = self.t(
            f"activity_types.{activity_type}",
            fallback=activity_type,
        )

        content_blocks = [
            ContentBlock(kind="text", value=self.t("content_blocks.repo", repo_path=repo_path)),
            ContentBlock(
                kind="text",
                value=self.t("content_blocks.operations", operations=operation_summary, fallback=f"Operations: {operation_summary}"),
            ),
        ]
        if time_range:
            content_blocks.append(
                ContentBlock(
                    kind="text",
                    value=self.t("content_blocks.time_range", time_range=time_range, fallback=f"Time: {time_range}"),
                )
            )
        if (first_sha or last_sha) and (item.get("operation_counts") or {}).get("commit"):
            content_blocks.append(
                ContentBlock(
                    kind="text",
                    value=self.t(
                        "content_blocks.commit_range",
                        first_sha=first_sha[:8],
                        last_sha=last_sha[:8],
                        fallback=f"Commits: {first_sha[:8]}..{last_sha[:8]}",
                    ),
                )
            )
        if representative_messages:
            content_blocks.append(
                ContentBlock(
                    kind="text",
                    value=self.t(
                        "content_blocks.messages",
                        messages="; ".join(representative_messages[:3]),
                        fallback=f"Messages: {'; '.join(representative_messages[:3])}",
                    ),
                )
            )

        return self._build_output(
            recall=SourceRecall(
                detail_fields=("repo_name", "representative_messages")
                if not provenance.get("sensitive_redacted") else (),
                include_title=True, label_zh="Git 活动", label_en="Git activity",
            ),
            source_item_id=normalized_data["source_item_id"],
            activity=self._build_activity(
                source=self._build_activity_facet(
                    code="git",
                    i18n_key="activity.source.git",
                    fallback="Git",
                    embedding_fallback="Git",
                ),
                action=self._build_activity_facet(
                    code=activity_type,
                    i18n_key=f"activity_types.{activity_type}",
                    fallback=activity_type_name,
                    embedding_fallback=activity_type_name,
                ),
            ),
            narration=self._build_narration(
                title=normalized_data["title"],
                body=normalized_data["summary"],
            ),
            occurred_at=occurred_at,
            content_blocks=content_blocks,
            tags=normalized_data["tags"],
            provenance={
                "source_id": self.source_id,
                **provenance,
                "timeline_group": {
                    "key": self._repo_hash(repo_path),
                    "gap_seconds": self._gap_minutes * 60,
                },
            },
            domain_payload={"retention_mode": self.retention_mode},
        )
