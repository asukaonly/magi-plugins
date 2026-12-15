"""Resolve a Chromium profile and select top-level history visits."""
from __future__ import annotations

from pathlib import Path
import sqlite3

from .normalizers import WINDOWS_TO_UNIX_EPOCH_SECONDS
from .visit_reader import VisitReader


class ChromiumHistoryReader(VisitReader):
    id_column = "v.id"
    time_column = "v.visit_time"
    units_per_second = 1_000_000
    epoch_offset = int(WINDOWS_TO_UNIX_EPOCH_SECONDS)

    def __init__(
        self, *, default_root: str, browser_label: str = "Chromium", temp_root: Path | None = None,
    ) -> None:
        super().__init__(namespace=f"{browser_label}-history", temp_root=temp_root)
        self._default_root = default_root

    def database(self, source_path: str, profile: str) -> tuple[Path, str]:
        root = Path(source_path or self._default_root).expanduser().resolve()
        selected = (root / profile).resolve()
        if selected.parent != root or selected.name != profile:
            raise FileNotFoundError("Invalid browser profile")
        return selected / "History", profile

    def select_visits(self, db: sqlite3.Connection) -> str:
        return """
            SELECT v.id AS visit_id, u.url AS url, u.title AS title, v.visit_time AS raw_visit_time,
                   v.from_visit AS from_visit, v.transition AS transition
            FROM visits v JOIN urls u ON v.url = u.id
            WHERE (v.transition & 255) != 3 AND (v.transition & 536870912) != 0
        """
