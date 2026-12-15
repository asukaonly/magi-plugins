"""Timeline source for Terminal History."""
from __future__ import annotations

from magi_plugin_sdk.runtime import SourceChange, SourceChangeBatch

import hashlib
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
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

from .exceptions import ShellNotSupportedError
from .filters import SensitiveCommandFilter
from .normalizers import normalize_terminal_command
from .reader import TerminalHistoryReader
from .types import TerminalCommand


class TerminalHistorySource(Source):
    """Timeline source for Terminal History data."""

    source_id = "timeline.terminal_history"
    display_name = "Terminal History"
    source_type = "terminal_history"
    polling_mode = "interval"
    default_interval = 15  # 15 minutes
    update_key_fields = ("command", "executed_at")
    relation_edge_whitelist = ("EXECUTED", "USED")
    supports_pull_sync = True

    memory_policy = SourceMemoryPolicy(
        memory_domain="external_activity",
        ingest_target="l1_only",
        cognition_eligible=True,
        tom_depth="none",
        retention_class="compressible",
        importance_bias=0.3,
        author_type="external",
        content_type="observation",
        allow_llm_extraction=False,
    )

    def __init__(
        self,
        *,
        retention_mode: Optional[str] = None,
        shell: Optional[str] = None,
        history_file: Optional[str] = None,
        reader: Optional[TerminalHistoryReader] = None,
    ):
        super().__init__()
        self.retention_mode = retention_mode or "analyze_only"
        self._shell = shell
        self._history_file = history_file
        self._reader = reader
        self._filter: Optional[SensitiveCommandFilter] = None
        self._last_seen_commands: dict[str, float] = {}  # For dedup tracking

    @property
    def reader(self) -> TerminalHistoryReader:
        """Get or create TerminalHistoryReader instance (lazy initialization)."""
        if self._reader is None:
            if sys.platform != "darwin":
                raise ShellNotSupportedError("Only macOS is supported")
            self._reader = TerminalHistoryReader(
                shell=self._shell,
                history_file=self._history_file,
            )
        return self._reader

    def _get_filter(self, settings: dict[str, Any]) -> SensitiveCommandFilter:
        """Get or create the sensitive command filter."""
        if self._filter is None:
            mode = settings.get("sensitive_mode", "redact")
            additional_keywords = settings.get("sensitive_keywords", [])
            self._filter = SensitiveCommandFilter(
                mode=mode,
                additional_keywords=additional_keywords,
            )
        return self._filter

    def source_item_identity(self, item: dict) -> str:
        """Generate unique identity for a source item."""
        command = item.get("command", "")
        executed_at = item.get("executed_at", 0)
        if isinstance(executed_at, datetime):
            executed_at = executed_at.timestamp()
        digest = hashlib.sha256(command.encode("utf-8")).hexdigest()[:16]
        return f"terminal_{int(executed_at)}_{digest}"


    async def collect_items(self, context: SourceSyncContext) -> SourceChangeBatch:
        """Collect terminal history data from history files."""
        source_settings = (
            context.plugin_settings.get("sources", {}).get(self.source_type, {})
            if isinstance(context.plugin_settings.get("sources", {}), dict)
            else {}
        )

        # Get settings
        lookback_days = int(source_settings.get("initial_sync_lookback_days", 7))
        dedup_window_seconds = int(source_settings.get("dedup_window_seconds", 60))

        # Determine start timestamp
        if context.last_cursor:
            try:
                last_timestamp = float(context.last_cursor)
                start_timestamp = last_timestamp
            except (ValueError, TypeError):
                start_timestamp = (datetime.now() - timedelta(days=lookback_days)).timestamp()
        else:
            # Initial sync - use lookback period
            initial_policy = source_settings.get("initial_sync_policy", "lookback_days")
            if initial_policy == "from_now":
                start_timestamp = datetime.now().timestamp()
            elif initial_policy == "full":
                start_timestamp = None  # Read all history
            else:
                start_timestamp = (datetime.now() - timedelta(days=lookback_days)).timestamp()

        # Read commands from history
        pull_limit = max(1, int(context.limit or 200))
        try:
            commands = self.reader.read_commands(
                start_timestamp=start_timestamp,
                limit=pull_limit,
            )
        except Exception as e:
            return SourceChangeBatch(
                changes=[],
                next_cursor=None,
                watermark_ts=time.time(),
                stats={
                    "count": 0,
                    "error": str(e),
                },
            )

        # Get filter
        cmd_filter = self._get_filter(source_settings)

        # Process commands
        items = []
        latest_timestamp = context.last_success_at or 0
        seen_in_session: set[str] = set()

        for cmd in commands:
            # Apply sensitive command filter
            processed = cmd_filter.process(cmd.command)
            if processed is None:
                # Command was blocked
                continue

            # Session-based deduplication
            dedup_key = self._make_dedup_key(processed, cmd.executed_at, dedup_window_seconds)
            if dedup_key in seen_in_session:
                continue
            seen_in_session.add(dedup_key)

            # Create item
            item = {
                "command": processed,  # Use potentially redacted version
                "executed_at": cmd.executed_at.timestamp(),
                "shell": cmd.shell,
                "history_line": cmd.history_line,
                "raw_line": cmd.raw_line if processed == cmd.command else f"[REDACTED] {cmd.raw_line}",
            }
            items.append(item)

            # Track latest timestamp
            ts = cmd.executed_at.timestamp()
            if ts > latest_timestamp:
                latest_timestamp = ts

        # Sort items by execution time (most recent first)
        items.sort(key=lambda x: x.get("executed_at", 0), reverse=True)

        # Determine next cursor
        next_cursor = str(latest_timestamp) if latest_timestamp > 0 else None

        return SourceChangeBatch(
            changes=[SourceChange(object_id=self.source_item_identity(item), version=self.source_item_version_fingerprint(item), payload=item) for item in items],
            next_cursor=next_cursor,
            watermark_ts=latest_timestamp or time.time(),
            complete=not (len(commands) >= pull_limit),
            stats={
                "count": len(items),
                "shell": self.reader.shell,
                "filtered": len(commands) - len(items),
                "has_more": len(commands) >= pull_limit,
            },
        )

    def _make_dedup_key(self, command: str, executed_at: datetime, window_seconds: int) -> str:
        """Create a deduplication key for session-based dedup.

        Commands within the same time window are considered the same session.

        Args:
            command: The command string
            executed_at: Execution timestamp
            window_seconds: Time window in seconds

        Returns:
            Deduplication key
        """
        # Round timestamp to window
        ts = int(executed_at.timestamp())
        window = ts // window_seconds
        return f"{window}:{command}"

    async def build_output(self, item: dict) -> SourceOutput:
        """Build a SourceOutput from a terminal command item."""
        # Normalize the item
        normalized_data = normalize_terminal_command(item, self)

        # Parse execution time for occurred_at
        executed_at = item.get("executed_at")
        if isinstance(executed_at, datetime):
            occurred_at = executed_at.timestamp()
        elif isinstance(executed_at, (int, float)):
            occurred_at = float(executed_at)
        else:
            occurred_at = time.time()

        return self._build_output(
            recall=SourceRecall(
                label_zh="终端记录", label_en="Terminal history",
            ),
            source_item_id=normalized_data["source_item_id"],
            activity=self._build_activity(
                source=self._build_activity_facet(
                    code="terminal",
                    i18n_key="activity.source.terminal",
                    fallback="Terminal",
                    embedding_fallback="终端",
                ),
                action=self._build_activity_facet(
                    code="command",
                    i18n_key="activity.action.command",
                    fallback="Command",
                    embedding_fallback="命令",
                ),
            ),
            narration=self._build_narration(
                title=normalized_data["title"],
                body=normalized_data["summary"],
            ),
            occurred_at=occurred_at,
            content_blocks=[
                ContentBlock(kind=block["kind"], value=block["value"])
                for block in normalized_data["content_blocks"]
            ],
            tags=normalized_data["tags"],
            provenance={
                "source_id": self.source_id,
                **normalized_data["provenance"],
            },
            domain_payload={"retention_mode": self.retention_mode},
        )

    async def extract_metadata(self, item: dict[str, Any]) -> SourceOutputMetadata:
        command = str(item.get("command") or "").strip()
        tool = _command_tool_name(command)
        if not tool:
            return SourceOutputMetadata()

        fact_hint: dict[str, Any] = {
            "subject_ref": "user:self",
            "subject_type": "user",
            "predicate": "EXECUTED",
            "object_ref": f"software:{_entity_ref_suffix(tool)}",
            "object_type": "software",
            "fact_kind": "interaction_evidence",
            "origin_mode": "source_structured",
            "confidence": 0.7,
        }
        observed_at = _coerce_observed_at(item.get("executed_at"))
        if observed_at is not None:
            fact_hint["observed_at"] = observed_at
        shell = str(item.get("shell") or "").strip()
        if shell:
            fact_hint["attributes"] = {"shell": shell}

        return SourceOutputMetadata(
            entities=[
                {
                    "mention_text": tool,
                    "entity_type": "software",
                    "canonical_name_hint": tool,
                }
            ],
            fact_hints=[fact_hint],
            relation_candidates=[],
        )


_COMMAND_PREFIXES = {"sudo", "env", "time", "command", "builtin", "noglob"}
_SHELL_BUILTINS = {
    "alias",
    "bg",
    "cat",
    "cd",
    "clear",
    "echo",
    "eval",
    "exit",
    "export",
    "fg",
    "history",
    "jobs",
    "kill",
    "ls",
    "open",
    "popd",
    "pushd",
    "pwd",
    "read",
    "set",
    "source",
    "test",
    "type",
    "unalias",
    "unset",
    "which",
}


def _command_tool_name(command: str) -> str | None:
    text = str(command or "").strip()
    if not text:
        return None
    for separator in ("&&", ";", "|"):
        if separator in text:
            text = text.split(separator, 1)[0].strip()
    tokens = [token.strip() for token in text.split() if token.strip()]
    while tokens:
        token = tokens.pop(0)
        if token in _COMMAND_PREFIXES:
            continue
        if _looks_like_env_assignment(token):
            continue
        tool = token.rsplit("/", 1)[-1].strip("'\"")
        if not tool or tool.startswith("-"):
            continue
        tool = tool.casefold()
        if tool in _SHELL_BUILTINS:
            return None
        return tool[:64]
    return None


def _looks_like_env_assignment(token: str) -> bool:
    if "=" not in token or token.startswith("-"):
        return False
    key = token.split("=", 1)[0]
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key))


def _entity_ref_suffix(value: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip().casefold())
    normalized = normalized.strip("._-")
    return normalized or "unknown"


def _coerce_observed_at(value: Any) -> float | None:
    if isinstance(value, datetime):
        return float(value.timestamp())
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            try:
                return datetime.fromisoformat(value).timestamp()
            except ValueError:
                return None
    return None
