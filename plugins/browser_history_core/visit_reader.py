"""Apply one immutable selection and date interval to every browser page."""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import closing
from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import sqlite3
from typing import Any

from magi_plugin_sdk.fs import path_is_link

from .normalizers import burst_merge_key, canonicalize_url, normalize_domain
from .temp_storage import ManagedDatabaseCopyStore


@dataclass(frozen=True)
class VisitPage:
    visits: list[dict[str, Any]]
    next_cursor: str


class VisitReader(ABC):
    """Each reader supplies the selected file, visit predicates and native clock."""

    id_column: str
    time_column: str
    units_per_second: int
    epoch_offset: int

    def __init__(self, *, namespace: str, temp_root: Path | None) -> None:
        self._temp_copies = ManagedDatabaseCopyStore(namespace=namespace, temp_root=temp_root)

    def prepare_temp_storage(self, temp_root: Path) -> None:
        self._temp_copies.prepare(temp_root)

    def clear_temp_copies(self, temp_root: Path) -> None:
        self._temp_copies.clear(temp_root)

    @abstractmethod
    def database(self, source_path: str, profile: str) -> tuple[Path, str]:
        """Resolve an authorized database and its actual profile label."""

    @abstractmethod
    def select_visits(self, db: sqlite3.Connection) -> str:
        """Return a static SELECT with the browser's visit eligibility predicate."""

    def _native_time(self, seconds: float) -> float | int:
        if self.units_per_second == 1:
            return seconds + self.epoch_offset
        return math.ceil(seconds * self.units_per_second) + self.epoch_offset * self.units_per_second

    def read_visits(
        self, *, source_path: str, profile: str, limit: int, last_cursor: str | None,
        start: float | None, end: float | None,
    ) -> VisitPage:
        path, actual = self.database(source_path, profile)
        if path_is_link(path) or not path.is_file():
            raise FileNotFoundError("Browser history file unavailable")
        path = path.resolve(strict=True)
        # In particular, an automatically discovered default can change
        # without a corresponding settings edit. Never apply its predecessor's ID.
        identity = hashlib.sha256(str(path).encode()).hexdigest()
        after = 0
        if last_cursor is not None:
            bound, _, value = last_cursor.partition(":")
            if bound != identity or not value.isdecimal():
                raise ValueError("Browser selection changed. Choose a profile explicitly or create a new connection.")
            after = int(value)
        # Use SQLite's read-only snapshot, including committed WAL records.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            sql = self.select_visits(db) + f" AND {self.id_column} > ?"
            args: list[float | int] = [after]
            if start is not None:
                sql += f" AND {self.time_column} >= ?"
                args.append(self._native_time(start))
            if end is not None:
                sql += f" AND {self.time_column} < ?"
                args.append(self._native_time(end))
            rows = db.execute(sql + f" ORDER BY {self.id_column} ASC LIMIT ?", (*args, max(1, limit))).fetchall()

        profile_key = hashlib.sha256(f"{source_path}:{actual}".encode()).hexdigest()
        visits = []
        for row in rows:
            raw = row["raw_visit_time"]
            if not isinstance(raw, (float, int)) or not math.isfinite(raw):
                raise ValueError("Visit has no valid occurrence time")
            stamp = (raw - self.epoch_offset * self.units_per_second) / self.units_per_second
            url = str(row["url"] or "")
            title = str(row["title"] or "")
            key = burst_merge_key(url, title) or canonicalize_url(url)
            after = int(row["visit_id"])
            visits.append({
                "visit_id": str(after), "visit_time": stamp, "title": title, "url": url,
                "canonical_url": canonicalize_url(url), "domain": normalize_domain(url),
                "from_visit": str(row["from_visit"] or ""), "transition": str(row["transition"] or ""),
                "profile": actual, "profile_key": profile_key, "merged_visit_count": 1,
                "burst_merge_key": hashlib.sha256(f"{identity}:{key}".encode()).hexdigest(),
            })
        return VisitPage(visits, f"{identity}:{after}")
