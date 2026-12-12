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


def test_activation_exposes_both_windows_and_zero_excludes_future_events():
    from sdk_test_support import bind_test_plugin, load_plugin

    plugin = bind_test_plugin(load_plugin(Path(__file__).parents[1] / "plugin.toml"))
    fields = {field.key.rsplit(".", 1)[-1]: field for field in plugin.manifest.activation_flow.fields}
    assert set(fields) == {"lookback_days", "recurring_expansion_days"}
    assert fields["recurring_expansion_days"].minimum == 0
    assert all(field.section == "general" for field in fields.values())
    reader = Mock()
    reader.get_authorization_status.return_value = "authorized"
    reader.read_events.return_value = [event(-1), event(1)]
    batch = collect(CalendarTimelineSource(reader=reader), selected_calendar_ids=["a"],
                    lookback_days=2, recurring_expansion_days=0)
    start, end, ids = reader.read_events.call_args.args
    assert start.date() == datetime.now().date() - timedelta(days=1)
    assert end <= datetime.now()
    assert ids == ["a"]
    assert len(batch.changes) == 1 and batch.changes[0].occurred_at < end.timestamp()


@pytest.mark.parametrize(("language", "plan", "limit", "location"), [
    ("en", "Calendar plan", "Attendance is unconfirmed", "Planned location"),
    ("zh-CN", "日历计划", "无法确认是否出席", "计划地点"),
])
def test_calendar_narration_preserves_plans_across_past_and_future(language, plan, limit, location):
    from magi_plugin_sdk.i18n import language_context

    reader = Mock()
    reader.get_authorization_status.return_value = "authorized"
    reader.read_events.return_value = [event(-2), event(2)]
    source = CalendarTimelineSource(reader=reader)
    batch = collect(source, selected_calendar_ids=["a"])
    assert len(batch.changes) == 2
    for change in batch.changes:
        with language_context(language):
            output = asyncio.run(source.build_output(change.payload))
        day = datetime.fromtimestamp(change.occurred_at).date()
        assert output.narration.title == "Private"
        assert plan in output.narration.body and limit in output.narration.body
        assert str(day) in output.narration.body and location in output.narration.body
        assert output.provenance["evidence_type"] == "scheduled_event"
        assert output.provenance["start_time"] == output.occurred_at == change.occurred_at
        assert output.source_item_id == change.object_id


def test_all_day_plan_uses_inclusive_dates_and_does_not_claim_attendance():
    from magi_plugin_sdk.i18n import language_context
    from sdk_test_support import bind_test_plugin, load_plugin

    plugin = bind_test_plugin(load_plugin(Path(__file__).parents[1] / "plugin.toml"))
    profile, = plugin.get_extraction_profiles()
    assert profile.allowed_predicates == ["PLANS_TO"]
    source = CalendarTimelineSource()
    assert source.relation_edge_whitelist == ("PLANS_TO",)
    with language_context("en"):
        output = asyncio.run(source.build_output({
            "event_id": "trip", "calendar_id": "a", "title": "Trip", "is_all_day": True,
            "start_time": datetime(2026, 5, 1).timestamp(), "end_time": datetime(2026, 5, 4).timestamp(),
        }))
    assert output.narration.title == "Trip"
    assert "2026-05-01 – 2026-05-03 (all day)" in output.narration.body
    assert "2026-05-04" not in output.narration.body
    summary = plugin.build_temporal_summary_features(
        source_type="calendar", events=[{"metadata_json": {"activity_snapshot": {"provenance": output.provenance}}}],
        summary_category="day", period_start=output.occurred_at, period_end=output.provenance["end_time"],
    )
    assert "Calendar entries do not confirm attendance or visits." in summary["summary_lines"]
