"""Stable, opaque photo pagination independent of session grouping."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta
from typing import Any

Position = tuple[float, str]


def position(value: float, identifier: str) -> Position:
    return value, hashlib.sha256(identifier.encode()).hexdigest()


def photo_position(photo: dict[str, Any], *, newest_first: bool) -> Position:
    if newest_first:
        return position(-float(photo["capture_timestamp"]), photo["asset_local_id"])
    return position(float(photo["modified_at"]), photo["path"])


def decode_progress(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {"mode": "backfill", "version": 2}
    data = json.loads(raw)
    if (
        not isinstance(data, dict)
        or data.get("version") != 2
        or data.get("mode") not in {"backfill", "incremental"}
    ):
        raise ValueError("Unsupported photo scan checkpoint")
    return data


def capture_bounds(
    settings: dict[str, Any], progress: dict[str, Any], now: float
) -> tuple[float | None, float | None]:
    """Use the host's absolute bounds and freeze relative dates across pages."""
    start = settings.get("initial_sync_start_ts")
    end = settings.get("initial_sync_end_ts")
    policy = settings.get("initial_sync_policy") or "lookback_days"
    if policy == "custom_range" and (start is None or end is None):
        first = date.fromisoformat(settings["initial_sync_start_date"])
        last = date.fromisoformat(settings["initial_sync_end_date"])
        start = datetime.combine(first, datetime.min.time()).timestamp()
        end = datetime.combine(last + timedelta(days=1), datetime.min.time()).timestamp()
    elif policy == "lookback_days" and start is None:
        days = max(1, int(settings.get("initial_sync_lookback_days", 7)))
        first = date.today() - timedelta(days=days - 1)
        start = progress.get("start") or datetime.combine(first, datetime.min.time()).timestamp()
    elif policy == "from_now":
        start = max(float(start or 0), float(progress.get("start") or now))
    elif policy not in {"custom_range", "lookback_days", "full"}:
        raise ValueError("Unsupported photo sync policy")
    if start is not None and end is not None and start >= end:
        raise ValueError("Invalid photo sync range")
    return start, end


def in_scope(photo: dict[str, Any], start: float | None, end: float | None) -> bool:
    if start is None and end is None:
        return True
    timestamp = float(photo.get("capture_timestamp") or 0)
    return (
        photo.get("capture_time_source") != "modified"
        and timestamp > 0
        and (start is None or timestamp >= start)
        and (end is None or timestamp < end)
    )
