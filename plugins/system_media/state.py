"""State store for media playback session aggregation.

Tracks the currently playing track and aggregates continuous playback
into *listening sessions*.  A session is closed (and ready to flush) when
the track changes, playback stops, or the pause exceeds a timeout.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from magi_plugin_sdk.fs import remove_managed_file

from .models import MediaState

# Default: pause longer than 5 minutes closes a session.
DEFAULT_PAUSE_TIMEOUT_S = 300
# Sessions shorter than this are discarded as noise.
DEFAULT_MIN_SESSION_S = 30

class MediaSessionStateStore:
    """Keep unapproved samples in the worker only, never in a disk cache."""

    _locks: dict[str, asyncio.Lock] = {}

    def __init__(
        self,
        *,
        pause_timeout_s: int = DEFAULT_PAUSE_TIMEOUT_S,
        min_session_s: int = DEFAULT_MIN_SESSION_S,
        sample_interval_s: int = 60,
    ) -> None:
        self._pause_timeout_s = pause_timeout_s
        self._min_session_s = min_session_s
        self._max_gap = sample_interval_s * 1.5
        self._states: dict[Path, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------

    def _state_path(self, runtime_paths: Any) -> Path:
        return runtime_paths.plugin_cache_dir("system_media") / "state.json"

    def _lock_for(self, path: Path) -> asyncio.Lock:
        key = str(path.resolve())
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _load(self, path: Path) -> dict[str, Any]:
        if path not in self._states:
            remove_managed_file(path)
            self._states[path] = {"current_session": None, "completed": []}
        return self._states[path]

    async def clear_user_content(self, *, runtime_paths: Any) -> None:
        """Remove plugin-owned media sessions without reading old state."""
        path = self._state_path(runtime_paths)
        async with self._lock_for(path):
            self._states.pop(path, None)
            remove_managed_file(path)

    # ------------------------------------------------------------------
    # Core state machine
    # ------------------------------------------------------------------

    async def apply_poll(
        self,
        *,
        runtime_paths: Any,
        media: MediaState | None,
        now: datetime,
    ) -> bool:
        """Return whether the previous observation window was interrupted."""
        path = self._state_path(runtime_paths)
        async with self._lock_for(path):
            state = self._load(path)
            current = state.get("current_session")
            completed: list[dict[str, Any]] = list(state.get("completed") or [])

            interrupted = False
            previous = state.get("polled_at")
            if previous is not None:
                elapsed = (now - previous).total_seconds()
                interrupted = elapsed < 0 or elapsed > self._max_gap
                if interrupted and current:
                    self._close_session(current, completed)
                    current = None
            state["polled_at"] = now

            if media is not None and media.is_playing() and media.title:
                track_key = media.track_key()
                now_iso = now.isoformat()

                if current and current["track_key"] == track_key and not current.get("paused"):
                    # Same track still playing — extend session
                    current["last_seen_at"] = now_iso
                else:
                    # Track changed — close previous session (if any)
                    if current is not None:
                        self._close_session(current, completed)

                    # Start new session
                    current = {
                        "track_key": track_key,
                        "title": media.title,
                        "artist": media.artist,
                        "album": media.album,
                        "app_name": media.app_name,
                        "app_id": media.app_id,
                        "started_at": now_iso,
                        "last_seen_at": now_iso,
                    }
            elif current is not None:
                current["paused"] = True
                last_seen = datetime.fromisoformat(current["last_seen_at"])
                if last_seen.tzinfo is None:
                    last_seen = last_seen.replace(tzinfo=timezone.utc)
                elapsed = (now - last_seen).total_seconds()
                if elapsed >= self._pause_timeout_s:
                    self._close_session(current, completed)
                    current = None

            state.update(current_session=current, completed=completed)
            return interrupted

    def _close_session(
        self,
        session: dict[str, Any],
        completed: list[dict[str, Any]],
    ) -> None:
        end_time_iso = session["last_seen_at"]
        started = datetime.fromisoformat(session["started_at"])
        ended = datetime.fromisoformat(end_time_iso)
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if ended.tzinfo is None:
            ended = ended.replace(tzinfo=timezone.utc)

        duration = max(0, int((ended - started).total_seconds()))
        if duration >= self._min_session_s:
            completed.append({
                "title": session["title"],
                "artist": session["artist"],
                "album": session["album"],
                "app_name": session["app_name"],
                "app_id": session["app_id"],
                "started_at": session["started_at"],
                "ended_at": end_time_iso,
                "duration_seconds": duration,
            })

    # ------------------------------------------------------------------
    # Flush API (called by source)
    # ------------------------------------------------------------------

    async def flush_completed(
        self,
        *,
        runtime_paths: Any,
    ) -> list[dict[str, Any]]:
        """Return and clear all completed sessions."""
        path = self._state_path(runtime_paths)
        async with self._lock_for(path):
            state = self._load(path)
            completed = list(state.get("completed") or [])
            state["completed"] = []
        return completed

    async def flush_in_progress(
        self,
        *,
        runtime_paths: Any,
        now: datetime,
    ) -> dict[str, Any]:
        """Return diagnostic info about in-flight state."""
        path = self._state_path(runtime_paths)
        async with self._lock_for(path):
            state = self._load(path)
            current = state.get("current_session")
            pending = len(state.get("completed") or [])

        return {
            "current_track": current.get("title") if current else None,
            "current_app": current.get("app_name") if current else None,
            "pending_sessions": pending,
            "checked_at": now.isoformat(),
        }
