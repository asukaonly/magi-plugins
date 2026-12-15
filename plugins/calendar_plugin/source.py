"""Timeline source for Calendar data."""
from __future__ import annotations

from magi_plugin_sdk.runtime import SourceChange, SourceChangeBatch, SourceCoverage, SourceCoverageScope

import time
from datetime import date, datetime, timedelta
from typing import Any

from magi_plugin_sdk import get_logger
from magi_plugin_sdk.sources import (
    ContentBlock,
    Source,
    SourceMemoryPolicy,
    SourceOutput,
    SourceRecall,
    SourceSyncContext,
)

from .normalizers import normalize_calendar_event
from .reader import EventKitReader
from .types import CalendarEvent, Participant

logger = get_logger(__name__)


class CalendarTimelineSource(Source):
    """Timeline source for Calendar data."""

    source_id = "timeline.calendar"
    display_name = "Calendar"
    source_type = "calendar"
    polling_mode = "interval"
    default_interval = 1800  # 30 minutes
    update_key_fields = ("event_id", "start_time")
    relation_edge_whitelist = ("PLANS_TO",)
    supports_pull_sync = True

    memory_policy = SourceMemoryPolicy(
        retention_class="permanent",
        cognition_eligible=True,
        importance_bias=0.7,
    )

    def __init__(self, *, retention_mode=None, reader=None):
        super().__init__()
        self.retention_mode = retention_mode or "analyze_only"
        self._reader = reader

    @property
    def reader(self) -> EventKitReader:
        """Get or create EventKitReader instance (lazy initialization)."""
        if self._reader is None:
            self._reader = EventKitReader()
        return self._reader

    def source_item_identity(self, item: dict) -> str:
        """Generate unique identity for a source item."""
        event_id = item.get("event_id", "")
        if not event_id:
            raise ValueError("Calendar event identifier is missing")
        event_id = f"{item['calendar_id']}:{event_id}"
        if item.get("is_recurring"):
            return f"calendar_{event_id}_{item['start_time']}"
        return f"calendar_{event_id}"


    def request_activation_authorization(self, field_values: dict[str, Any] | None = None) -> dict[str, Any]:
        """Request EventKit authorization for calendar access."""
        del field_values
        authorized = self.reader.request_authorization()
        return {
            "authorized": bool(authorized),
            "requested_types": ["calendar"],
            "granted_types": ["calendar"] if authorized else [],
            "denied_types": [] if authorized else ["calendar"],
            "message": None if authorized else "Calendar access was not granted.",
        }

    async def collect_items(self, context: SourceSyncContext) -> SourceChangeBatch:
        """Collect calendar events from EventKit."""
        source_settings = (
            context.plugin_settings.get("sources", {}).get(self.source_type, {})
            if isinstance(context.plugin_settings.get("sources", {}), dict)
            else {}
        )

        selected = source_settings.get("selected_calendar_ids")
        if not isinstance(selected, list) or not selected or not all(
            isinstance(value, str) and value.strip() for value in selected
        ):
            raise ValueError("Select one or more calendars before syncing")
        auth_status = self.reader.get_authorization_status()
        if auth_status != "authorized":
            raise PermissionError("Calendar access requires authorization")

        # Reconcile the entire selected window. Scheduled times do not track edits.
        now = datetime.now()
        policy = source_settings.get("initial_sync_policy")
        if policy == "full":
            raise ValueError("Calendar history requires a bounded window")
        if "initial_sync_start_ts" in source_settings or "initial_sync_end_ts" in source_settings:
            start_date = datetime.fromtimestamp(float(source_settings["initial_sync_start_ts"]))
            end_date = datetime.fromtimestamp(float(source_settings["initial_sync_end_ts"]))
        elif policy == "custom_range":
            start_date = datetime.combine(date.fromisoformat(source_settings["initial_sync_start_date"]), datetime.min.time())
            end_date = datetime.combine(date.fromisoformat(source_settings["initial_sync_end_date"]) + timedelta(days=1), datetime.min.time())
        else:
            days = max(1, int(source_settings.get("initial_sync_lookback_days", source_settings.get("lookback_days", 30))))
            start_date = datetime.combine(now.date() - timedelta(days=days - 1), datetime.min.time())
            future = int(source_settings.get("recurring_expansion_days", 30))
            end_date = now if policy == "lookback_days" else now + timedelta(days=future)
        if start_date >= end_date:
            raise ValueError("Calendar history start must precede its exclusive end")

        # EventKit restricts individual queries to a bounded time span.
        events = []
        window_start = start_date
        while window_start < end_date:
            window_end = min(end_date, window_start + timedelta(days=365))
            events.extend(self.reader.read_events(window_start, window_end, selected))
            window_start = window_end
        logger.info(f"Calendar source collected events count={len(events)}")

        # Convert to items
        unique = {}
        for event in events:
            if event.calendar_id not in selected:
                raise PermissionError("Calendar item does not belong to the selected scope")
            if event.start_time.timestamp() >= end_date.timestamp():
                continue
            if event.end_time.timestamp() <= start_date.timestamp() and event.start_time.timestamp() < start_date.timestamp():
                continue
            item = {
                "event_id": event.event_id,
                "title": event.title,
                "start_time": event.start_time.timestamp(),
                "end_time": event.end_time.timestamp(),
                "is_all_day": event.is_all_day,
                "location": event.location,
                "notes": event.notes,
                "calendar_name": event.calendar_name,
                "calendar_id": event.calendar_id,
                "calendar_color": event.calendar_color,
                "participants": [
                    {"name": p.name, "email": p.email, "status": p.status}
                    for p in event.participants
                ],
                "is_recurring": event.is_recurring,
                "recurrence_rule": event.recurrence_rule,
                "url": event.url,
            }
            unique[self.source_item_identity(item)] = item

        items = sorted(unique.values(), key=lambda item: item["start_time"])
        checked = time.time()
        return SourceChangeBatch(
            changes=[
                SourceChange(
                    object_id=self.source_item_identity(item),
                    version=self.source_item_version_fingerprint(item),
                    occurred_at=item["start_time"],
                    payload=item,
                )
                for item in items
            ],
            next_cursor=str(checked),
            watermark_ts=checked,
            coverage=SourceCoverage(
                scope=SourceCoverageScope(start=start_date.timestamp(), end=end_date.timestamp()),
                checked_at=checked,
                completeness="complete",
                consistency="best_effort",
            ),
            stats={
                "count": len(items),
                "authorization_status": auth_status,
                "initial_sync": context.last_cursor is None,
            },
        )

    async def build_output(self, item: dict) -> SourceOutput:
        """Build a SourceOutput from a calendar event item."""
        # Reconstruct CalendarEvent from item dict
        start_ts = item.get("start_time", time.time())
        end_ts = item.get("end_time", time.time())

        event = CalendarEvent(
            event_id=item.get("event_id", ""),
            title=item.get("title", ""),
            start_time=datetime.fromtimestamp(start_ts),
            end_time=datetime.fromtimestamp(end_ts),
            is_all_day=item.get("is_all_day", False),
            location=item.get("location"),
            notes=item.get("notes"),
            calendar_name=item.get("calendar_name", ""),
            calendar_color=item.get("calendar_color", ""),
            participants=[
                Participant(
                    name=p.get("name", ""),
                    email=p.get("email"),
                    status=p.get("status", "pending")
                )
                for p in item.get("participants", [])
            ],
            is_recurring=item.get("is_recurring", False),
            recurrence_rule=item.get("recurrence_rule"),
            url=item.get("url"),
        )

        # Normalize
        normalized_data = normalize_calendar_event(event, self)
        return self._build_output(
            recall=SourceRecall(
                detail_fields=("title", "location"), include_title=True,
                label_zh="日历", label_en="Calendar",
            ),
            source_item_id=self.source_item_identity(item),
            activity=self._build_activity(
                source=self._build_activity_facet(
                    code="calendar",
                    i18n_key="activity.source.calendar",
                    fallback="Calendar",
                    embedding_fallback="日历",
                ),
                action=self._build_activity_facet(
                    code="event",
                    i18n_key="activity.action.event",
                    fallback="Event",
                    embedding_fallback="日程",
                ),
            ),
            narration=self._build_narration(
                title=normalized_data["title"],
                body=normalized_data["summary"],
            ),
            occurred_at=normalized_data["occurred_at"],
            content_blocks=[
                ContentBlock(kind=block["kind"], value=block["value"])
                for block in normalized_data["content_blocks"]
            ],
            tags=normalized_data["tags"],
            provenance={
                "source_id": self.source_id,
                **normalized_data["provenance"],
                "start_time": start_ts,
                "end_time": end_ts,
                "evidence_type": "scheduled_event",
            },
            domain_payload={"retention_mode": self.retention_mode},
        )
