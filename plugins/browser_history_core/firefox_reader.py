"""Read local Firefox history from places.sqlite."""
from __future__ import annotations

import configparser
from pathlib import Path
import sqlite3
import sys

from .visit_reader import VisitReader

DEFAULT_WINDOWS_FIREFOX_ROOT = "~/AppData/Roaming/Mozilla/Firefox"
DEFAULT_MACOS_FIREFOX_ROOT = "~/Library/Application Support/Firefox"
DEFAULT_LINUX_FIREFOX_ROOT = "~/.mozilla/firefox"


def _default_firefox_root() -> str:
    if sys.platform == "win32":
        return DEFAULT_WINDOWS_FIREFOX_ROOT
    if sys.platform == "linux":
        return DEFAULT_LINUX_FIREFOX_ROOT
    return DEFAULT_MACOS_FIREFOX_ROOT


class FirefoxHistoryReader(VisitReader):
    """Resolve only the requested Firefox profile or an unambiguous default."""

    id_column = "h.id"
    time_column = "h.visit_date"
    units_per_second = 1_000_000
    epoch_offset = 0

    def __init__(self, *, temp_root: Path | None = None) -> None:
        super().__init__(namespace="firefox-history", temp_root=temp_root)

    def database(self, source_path: str, profile: str) -> tuple[Path, str]:
        root = Path(source_path or _default_firefox_root()).expanduser().resolve()
        if (root / "places.sqlite").is_file():
            candidates = [root]
        elif profile:
            if profile in {".", ".."} or Path(profile).name != profile:
                raise ValueError("Select a single Firefox profile directory")
            candidates = [root / "Profiles" / profile, root / profile]
        else:
            candidates = self._defaults(root)
        valid = {
            path for path in candidates
            if path.is_relative_to(root) and path.resolve() == path
            and (not profile or path.name == profile) and (path / "places.sqlite").is_file()
        }
        if len(valid) != 1:
            raise FileNotFoundError("Select an available Firefox profile explicitly")
        selected = valid.pop()
        return selected / "places.sqlite", selected.name

    @staticmethod
    def _defaults(root: Path) -> list[Path]:
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(root / "profiles.ini", encoding="utf-8")
        installs, defaults, declared = [], [], []
        for section in parser.sections():
            default = parser.get(section, "Default", fallback="").strip()
            if section.startswith("Install") and default:
                installs.append(root / default)
            if section.startswith("Profile"):
                path = parser.get(section, "Path", fallback="").strip()
                if not path:
                    continue
                declared.append(root / path)
                if default == "1":
                    defaults.append(root / path)
        # Never substitute another profile for a missing declared default.
        return installs or defaults or declared or list((root / "Profiles").glob("*"))

    def select_visits(self, db: sqlite3.Connection) -> str:
        # Ignore embedded content, downloads and framed links.
        return """
            SELECT h.id AS visit_id, p.url AS url, p.title AS title, h.visit_date AS raw_visit_time,
                   h.from_visit AS from_visit, h.visit_type AS transition
            FROM moz_historyvisits h JOIN moz_places p ON h.place_id = p.id
            WHERE h.visit_type NOT IN (4, 7, 8)
        """
