"""Read local Safari history from History.db."""
from __future__ import annotations

import sqlite3
import sys
from errno import EACCES, EPERM
from pathlib import Path

_CORE_PARENT = Path(__file__).resolve().parents[1]
if str(_CORE_PARENT) not in sys.path:
    sys.path.append(str(_CORE_PARENT))

from browser_history_core.visit_reader import VisitReader  # noqa: E402

SAFARI_UNIX_OFFSET_SECONDS = 978_307_200
DEFAULT_MACOS_SAFARI_ROOT = "~/Library/Safari"


class SafariHistoryPermissionError(PermissionError):
    """Raised when macOS privacy controls block Safari history access."""


def _default_safari_root() -> str:
    return DEFAULT_MACOS_SAFARI_ROOT


class SafariHistoryReader(VisitReader):
    """Read the selected Safari database without copying history to disk."""

    id_column = "v.id"
    time_column = "v.visit_time"
    units_per_second = 1
    epoch_offset = -SAFARI_UNIX_OFFSET_SECONDS

    def __init__(self, *, temp_root: Path | None = None) -> None:
        super().__init__(namespace="safari-history", temp_root=temp_root)

    def database(self, source_path: str, profile: str) -> tuple[Path, str]:
        if profile not in ("", "Safari"):
            raise ValueError("Safari requires the selected database, without a profile override")
        path = Path(source_path or _default_safari_root()).expanduser() / "History.db"
        if path.is_symlink():
            raise FileNotFoundError("Safari history cannot be a symbolic link")
        try:
            # Preserve the Full Disk Access guidance before SQLite replaces errno.
            with path.open("rb"):
                pass
        except OSError as exc:
            if isinstance(exc, PermissionError) or exc.errno in {EACCES, EPERM}:
                raise _permission_error(path, exc) from exc
            raise
        return path, "Safari"

    def select_visits(self, db: sqlite3.Connection) -> str:
        filters = _visit_filter_sql(_table_columns(db, "history_visits"))
        return f"""
            SELECT v.id AS visit_id, i.url AS url, v.title AS title, v.visit_time AS raw_visit_time,
                   NULL AS from_visit, NULL AS transition
            FROM history_visits v JOIN history_items i ON v.history_item = i.id
            WHERE 1 = 1 {filters}
        """


def _table_columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(row[1]) for row in rows}


def _visit_filter_sql(visit_columns: set[str]) -> str:
    clauses: list[str] = []
    if "load_successful" in visit_columns:
        clauses.append("COALESCE(v.load_successful, 1) = 1")
    if "http_non_get" in visit_columns:
        clauses.append("COALESCE(v.http_non_get, 0) = 0")
    if "synthesized" in visit_columns:
        clauses.append("COALESCE(v.synthesized, 0) = 0")
    if not clauses:
        return ""
    return "AND " + " AND ".join(clauses)


def _permission_error(history_file: Path, exc: BaseException) -> SafariHistoryPermissionError:
    return SafariHistoryPermissionError(
        "Safari History.db is protected by macOS Full Disk Access. "
        "Grant Full Disk Access to Magi (and its sidecar/helper if macOS lists it) in "
        "System Settings > Privacy & Security > Full Disk Access, then fully restart Magi. "
        f"Path: {history_file}"
    )
