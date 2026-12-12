"""Calendar selection and time-scope invariants."""
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from calendar_plugin.source import CalendarTimelineSource
from calendar_plugin.types import CalendarEvent


def event(offset: int) -> CalendarEvent:
    start = datetime.now() + timedelta(days=offset)
    return CalendarEvent("series", "Private", start, start + timedelta(hours=1), False,
                         "Private place", None, "Calendar", "", [], True, None, None, "a")


def collect(source, token=None, **settings):
    return asyncio.run(source.collect_items(SimpleNamespace(
        last_cursor=token, plugin_settings={"sources": {"calendar": settings}},
    )))


def test_future_event_does_not_hide_new_earlier_instance() -> None:
    reader = Mock()
    reader.get_authorization_status.return_value = "authorized"
    reader.read_events.return_value = [event(-3), event(21)]
    source = CalendarTimelineSource(reader=reader)
    first = collect(source, selected_calendar_ids=["a"])
    reader.read_events.return_value.append(event(1))
    second = collect(source, first.next_cursor, selected_calendar_ids=["a"])
    assert len({c.object_id for c in second.changes}) == 3
    start, end, selected = reader.read_events.call_args.args
    assert selected == ["a"] and start < datetime.now() < end
    date = datetime.now().date() + timedelta(days=1)
    limited = collect(source, selected_calendar_ids=["a"], initial_sync_policy="custom_range",
                      initial_sync_start_date=str(date), initial_sync_end_date=str(date))
    assert len(limited.changes) == 1
    assert limited.changes[0].object_id == second.changes[1].object_id
    assert limited.changes[0].payload["calendar_id"] == "a"
    with pytest.raises(PermissionError):
        collect(source, selected_calendar_ids=["another"])


def test_selection_and_access_fail_closed() -> None:
    reader = Mock()
    reader.get_authorization_status.return_value = "denied"
    source = CalendarTimelineSource(reader=reader)
    with pytest.raises(ValueError):
        collect(source, selected_calendar_ids=[])
    with pytest.raises(PermissionError):
        collect(source, "100", selected_calendar_ids=["a"])
    reader.read_events.assert_not_called()
