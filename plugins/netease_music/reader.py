from __future__ import annotations

import json
import os
from contextlib import closing
import sqlite3
import sys
from pathlib import Path
from typing import Any

from .normalizers import extract_track_info
from .temp_storage import NeteaseTemporaryDatabaseStore

_MACOS_DB_PATH = "~/Library/Application Support/com.netease.163music/Documents/storage/sqlite_storage.sqlite3"
_WINDOWS_DB_PATH = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), "NetEase", "CloudMusic", "Library", "webdb.dat"
)

DEFAULT_DB_PATH = _WINDOWS_DB_PATH if sys.platform == "win32" else _MACOS_DB_PATH
_REQUIRED_PLAYBACK_TABLES = ("playingCount", "historyTracks")
_OPTIONAL_PLAYLIST_TABLES = ("web_playlist", "web_playlist_track")


class NeteaseMusicDatabaseSchemaError(RuntimeError):
    """Raised when the resolved database is not a usable NetEase Music cache."""


class NeteaseMusicReader:
    def __init__(self, *, temp_root: Path | None = None) -> None:
        self._temp_copies = NeteaseTemporaryDatabaseStore(temp_root=temp_root)

    def prepare_temp_storage(self, temp_root: Path) -> None:
        self._temp_copies.prepare(temp_root)

    def clear_temp_copies(self, temp_root: Path) -> None:
        self._temp_copies.clear(temp_root)

    def resolve_db_path(self, source_path: str | None = None) -> Path:
        """Resolve the database file path."""
        if source_path:
            return Path(source_path).expanduser()
        return Path(DEFAULT_DB_PATH).expanduser()

    def _ensure_database_file(self, db_path: Path) -> None:
        if not db_path.exists() or not db_path.is_file():
            raise FileNotFoundError(
                f"NetEase Music cache database not found: {db_path}. "
                "Check whether the cache location has changed and update the plugin cache path setting."
            )

    def _open_database(self, path: Path) -> sqlite3.Connection:
        self._ensure_database_file(path)
        self._temp_copies.prepare()
        return sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)

    def _get_table_names(self, conn: sqlite3.Connection) -> set[str]:
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        return {str(row[0]) for row in cursor.fetchall()}

    def _ensure_playback_tables(self, conn: sqlite3.Connection, *, db_path: Path) -> set[str]:
        table_names = self._get_table_names(conn)
        missing_tables = [table for table in _REQUIRED_PLAYBACK_TABLES if table not in table_names]
        if missing_tables:
            raise NeteaseMusicDatabaseSchemaError(
                "NetEase Music cache database is missing required table(s): "
                f"{', '.join(missing_tables)}. Resolved path: {db_path}. "
                "The path may be stale or point to the wrong cache file. Update the plugin cache path setting."
            )
        return table_names

    def get_liked_playlist_id(self, conn: sqlite3.Connection) -> int | None:
        """Find the liked songs playlist ID (specialType = 5)."""
        cursor = conn.cursor()
        cursor.execute(
            "SELECT pid FROM web_playlist WHERE json_extract(playlist, '$.specialType') = 5 LIMIT 1"
        )
        result = cursor.fetchone()
        return result[0] if result else None

    def read_play_records(
        self, *, source_path: str | None = None, min_play_duration: int = 20,
        limit: int = 200, last_cursor: str | None = None,
        start_time: float | None = None, end_time: float | None = None,
    ) -> list[dict[str, Any]]:
        """Page the latest per-track updates using normalized milliseconds and track ID."""
        path = self.resolve_db_path(source_path)
        with closing(self._open_database(path)) as conn:
            conn.row_factory = sqlite3.Row
            tables = self._ensure_playback_tables(conn, db_path=path)
            playlist = self.get_liked_playlist_id(conn) if all(t in tables for t in _OPTIONAL_PLAYLIST_TABLES) else None
            query = """
                WITH updates AS (
                    SELECT CAST(pc.resourceId AS TEXT) AS resource_id, pc.playDuration, pc.source,
                           CASE WHEN pc.updateTime >= 1000000000000 THEN pc.updateTime
                                ELSE pc.updateTime * 1000 END AS updated_ms,
                           ht.jsonStr
                    FROM playingCount pc JOIN historyTracks ht ON pc.resourceId = ht.id
                    WHERE pc.playDuration >= ? AND pc.resourceType = 'track'
                )
                SELECT * FROM updates WHERE updated_ms > 0
            """
            params: list[Any] = [min_play_duration]
            if last_cursor:
                time_part, _, key = last_cursor.partition(":")
                query += " AND (updated_ms, resource_id) > (?, ?)"
                params.extend([_millis(int(time_part)), key])
            if start_time is not None:
                query += " AND updated_ms >= ?"
                params.append(start_time * 1000)
            if end_time is not None:
                query += " AND updated_ms < ?"
                params.append(end_time * 1000)
            query += " ORDER BY updated_ms, resource_id LIMIT ?"
            records = []
            for row in conn.execute(query, (*params, limit)):
                key = row["resource_id"]
                liked = playlist is not None and conn.execute(
                    "SELECT 1 FROM web_playlist_track WHERE pid=? AND tid=? LIMIT 1", (playlist, key)
                ).fetchone() is not None
                records.append({
                    **extract_track_info(json.loads(row["jsonStr"])),
                    "track_id": key,
                    "play_duration_sec": row["playDuration"],
                    "update_time": row["updated_ms"],
                    "source": row["source"],
                    "is_liked": liked,
                })
            return records

    def initial_position(self, *, source_path: str | None = None) -> str:
        """A valid empty baseline prevents repeated from-now initialization."""
        path = self.resolve_db_path(source_path)
        with closing(self._open_database(path)) as conn:
            self._ensure_playback_tables(conn, db_path=path)
            row = conn.execute("""
                SELECT CASE WHEN updateTime >= 1000000000000 THEN updateTime
                            ELSE updateTime * 1000 END AS updated_ms, CAST(resourceId AS TEXT)
                FROM playingCount WHERE resourceType='track' AND updateTime > 0
                ORDER BY 1 DESC, 2 DESC LIMIT 1
            """).fetchone()
            return f"{row[0]}:{row[1]}" if row else "0:"


def _millis(value: int) -> int:
    return value if value >= 1_000_000_000_000 else value * 1000
