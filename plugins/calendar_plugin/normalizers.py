"""Normalization helpers for Calendar timeline ingestion."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from .types import CalendarEvent


def normalize_calendar_event(event: CalendarEvent, source: Any) -> dict[str, Any]:
    """Normalize a calendar event into timeline event data.

    Args:
        event: CalendarEvent to normalize
        source: The source instance (for source_id)

    Returns:
        Dictionary with normalized event data
    """
    # Store an absolute scheduled time so the same entry stays accurate after its date.
    start, end = event.start_time, event.end_time
    if event.is_all_day:
        # EventKit's all-day end is exclusive.
        last = max(start.date(), (end - timedelta(microseconds=1)).date())
        dates = str(start.date()) if last == start.date() else f"{start.date()} – {last}"
        when = source.t("schedule.all_day", dates=dates)
    else:
        end_format = "%H:%M" if start.date() == end.date() else "%Y-%m-%d %H:%M"
        when = f"{start:%Y-%m-%d %H:%M} – {end.strftime(end_format)}"
    title = event.title
    summary = source.t("schedule.summary", title=title, when=when)
    details = [source.t("schedule.time", when=when)]
    if event.location:
        location = source.t("schedule.location", location=event.location)
        details.append(location)
        summary = f"{summary} {location}"
    details.append(source.t("schedule.calendar", name=event.calendar_name))
    if event.participants:
        details.append(source.t("schedule.invitees", names=", ".join(p.name for p in event.participants)))
    if event.notes:
        details.append(source.t("schedule.notes", notes=event.notes))
    if event.is_recurring:
        details.append(source.t("schedule.repeat", rule=event.recurrence_rule or source.t("schedule.recurring")))
    content_blocks = [{"kind": "text", "value": detail} for detail in details]

    # Build tags
    tags = ["calendar", "event"]
    if event.is_recurring:
        tags.append("recurring")
    if event.is_all_day:
        tags.append("all_day")

    # Build provenance
    provenance = {
        "source_id": source.source_id,
        "event_id": event.event_id,
        "title": event.title,
        "location": event.location,
        "participant_count": len(event.participants),
        "calendar_name": event.calendar_name,
        "calendar_color": event.calendar_color,
        "is_recurring": event.is_recurring,
        "is_all_day": event.is_all_day,
    }
    if event.url:
        provenance["url"] = event.url
    if event.recurrence_rule:
        provenance["recurrence_rule"] = event.recurrence_rule

    return {
        "event_id": f"calendar_{event.event_id}",
        "source_type": "calendar",
        "source_item_id": f"calendar_{event.event_id}",
        "occurred_at": event.start_time.timestamp(),
        "title": title,
        "summary": summary,
        "content_blocks": content_blocks,
        "tags": tags,
        "provenance": provenance,
    }