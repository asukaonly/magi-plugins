"""Read local Chrome history from the profile SQLite database."""
from __future__ import annotations

from contextlib import closing
import hashlib
import time
import sqlite3
import sys
from pathlib import Path
from typing import Any

_CORE_PARENT = Path(__file__).resolve().parents[1]
if str(_CORE_PARENT) not in sys.path:
    sys.path.append(str(_CORE_PARENT))

from browser_history_core.temp_storage import ManagedDatabaseCopyStore  # noqa: E402

from .normalizers import (  # noqa: E402
    burst_merge_key,
    canonicalize_url,
    chrome_time_to_unix_seconds,
    normalize_domain,
    unix_seconds_to_chrome_time,
)

# Chrome's PageTransition core type & qualifier flags. Match the filter the
# built-in chrome://history UI applies (see Chromium
# components/history/core/browser/visit_database.cc): exclude AUTO_SUBFRAME
# (iframe auto-loads) and require CHAIN_END (the visit is the user-visible
# end of a redirect chain, so middle redirects like Cloudflare 5s challenge
# pages are skipped).
PAGE_TRANSITION_CORE_MASK = 0xFF
PAGE_TRANSITION_AUTO_SUBFRAME = 3
PAGE_TRANSITION_CHAIN_END = 0x20000000
_VISIT_FILTER_SQL = (
    " AND (visits.transition & 255) != 3"
    " AND (visits.transition & 536870912) != 0"
)

DEFAULT_MACOS_CHROME_ROOT = "~/Library/Application Support/Google/Chrome"
DEFAULT_WINDOWS_CHROME_ROOT = "~/AppData/Local/Google/Chrome/User Data"
DEFAULT_LINUX_CHROME_ROOT = "~/.config/google-chrome"


def _default_chrome_root() -> str:
    """Return the platform-appropriate default Chrome profile root."""
    if sys.platform == "win32":
        return DEFAULT_WINDOWS_CHROME_ROOT
    if sys.platform == "linux":
        return DEFAULT_LINUX_CHROME_ROOT
    return DEFAULT_MACOS_CHROME_ROOT


class ChromeHistoryReader:
    """Read and normalize Google Chrome history visits."""

    def __init__(self, *, temp_root: Path | None = None) -> None:
        self._temp_copies = ManagedDatabaseCopyStore(
            namespace="chrome-history",
            temp_root=temp_root,
        )

    def prepare_temp_storage(self, temp_root: Path) -> None:
        self._temp_copies.prepare(temp_root)

    def clear_temp_copies(self, temp_root: Path) -> None:
        self._temp_copies.clear(temp_root)

    def resolve_root(self, source_path: str | None = None) -> Path:
        root = Path(source_path or _default_chrome_root()).expanduser()
        return root

    def resolve_profile_dir(self, source_path: str | None = None, profile: str = "Default") -> Path:
        root = self.resolve_root(source_path)
        candidate = (root / profile).resolve()
        if candidate.parent != root.resolve() or candidate.name != profile or not candidate.is_dir():
            raise FileNotFoundError("Invalid Chrome profile")
        return candidate

    def _open_history(self, source_path: str | None, profile: str) -> sqlite3.Connection:
        self._temp_copies.prepare()
        folder = self.resolve_profile_dir(source_path, profile)
        history = folder / "History"
        if history.is_symlink() or not history.is_file():
            raise FileNotFoundError("Chrome history database is missing")
        return sqlite3.connect(history.as_uri() + "?mode=ro", uri=True)

    def read_visits(
        self,
        *,
        source_path: str | None = None,
        profile: str = "Default",
        limit: int = 200,
        last_cursor: str | None = None,
        initial_lookback_hours: int | None = 24,
        initial_start_time: float | None = None,
        initial_end_time: float | None = None,
        merge_window_seconds: float = 30 * 60.0,
    ) -> list[dict[str, Any]]:
        """Return one version-stable observation per visit, before display grouping."""
        if initial_start_time is None and initial_lookback_hours is not None:
            initial_start_time = time.time() - max(1, initial_lookback_hours) * 3600
        query = """
            SELECT visits.id AS visit_id, urls.url AS url, urls.title AS title,
                   visits.visit_time AS raw_visit_time, visits.from_visit AS from_visit,
                   visits.transition AS transition
            FROM visits JOIN urls ON visits.url = urls.id
            WHERE visits.id > ?
        """ + _VISIT_FILTER_SQL
        args = [int(last_cursor or 0)]
        if initial_start_time is not None:
            query += " AND visits.visit_time >= ?"
            args.append(unix_seconds_to_chrome_time(initial_start_time))
        if initial_end_time is not None:
            query += " AND visits.visit_time < ?"
            args.append(unix_seconds_to_chrome_time(initial_end_time))
        with closing(self._open_history(source_path, profile)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query + " ORDER BY visits.id LIMIT ?", (*args, max(1, limit))).fetchall()

        visits = []
        for row in rows:
            url = str(row["url"] or "")
            key = burst_merge_key(url, row["title"]) or canonicalize_url(url)
            visits.append({
                "visit_id": str(row["visit_id"]),
                "url": url,
                "canonical_url": canonicalize_url(url),
                "burst_merge_key": hashlib.sha256(f"{profile}:{key}".encode()).hexdigest(),
                "title": str(row["title"] or ""),
                "visit_time": chrome_time_to_unix_seconds(row["raw_visit_time"]),
                "from_visit": str(row["from_visit"] or ""),
                "transition": str(row["transition"] or ""),
                "profile": profile,
                "domain": normalize_domain(url),
                "merged_visit_count": 1,
            })
        return visits

    def get_latest_visit_id(
        self, *, source_path: str | None = None, profile: str = "Default"
    ) -> int:
        with closing(self._open_history(source_path, profile)) as db:
            return int(db.execute("SELECT COALESCE(MAX(id), 0) FROM visits").fetchone()[0])
