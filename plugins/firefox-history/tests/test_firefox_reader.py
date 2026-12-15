from __future__ import annotations

import importlib.util
import sqlite3

import pytest
from pathlib import Path


def _load_firefox_reader():
    module_path = Path(__file__).resolve().parents[1] / "firefox_reader.py"
    spec = importlib.util.spec_from_file_location("firefox_history_reader", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_places_db(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE moz_places (
                id INTEGER PRIMARY KEY,
                url LONGVARCHAR,
                title LONGVARCHAR,
                visit_count INTEGER
            );
            CREATE TABLE moz_historyvisits (
                id INTEGER PRIMARY KEY,
                place_id INTEGER,
                visit_date INTEGER,
                from_visit INTEGER,
                visit_type INTEGER
            );
            """
        )
        connection.execute(
            "INSERT INTO moz_places (id, url, title, visit_count) VALUES (1, ?, ?, 2)",
            ("https://mozilla.org/products", "Mozilla Products"),
        )
        connection.execute(
            "INSERT INTO moz_historyvisits (id, place_id, visit_date, from_visit, visit_type) VALUES (?, ?, ?, ?, ?)",
            (1, 1, 1_700_000_000 * 1_000_000, 0, 1),
        )
        connection.execute(
            "INSERT INTO moz_historyvisits (id, place_id, visit_date, from_visit, visit_type) VALUES (?, ?, ?, ?, ?)",
            (2, 1, 1_700_000_100 * 1_000_000, 0, 4),
        )
        connection.commit()
    finally:
        connection.close()


def test_firefox_reader_auto_detects_default_profile_and_filters_embed(tmp_path: Path) -> None:
    reader_module = _load_firefox_reader()
    reader = reader_module.FirefoxHistoryReader(temp_root=tmp_path / "private-copies")

    profile_dir = tmp_path / "Profiles" / "abcd.default-release"
    profile_dir.mkdir(parents=True, exist_ok=True)
    _write_places_db(profile_dir / "places.sqlite")

    (tmp_path / "profiles.ini").write_text(
        "\n".join(
            [
                "[Profile0]",
                "Name=default-release",
                "IsRelative=1",
                "Path=Profiles/abcd.default-release",
                "Default=1",
                "",
            ]
        ),
        encoding="utf-8",
    )

    page = reader.read_visits(
        source_path=str(tmp_path),
        profile="",
        limit=20,
        last_cursor=None, start=1_700_000_000, end=1_700_000_200,
    )

    items = page.visits
    assert len(items) == 1
    assert items[0]["title"] == "Mozilla Products"
    assert items[0]["domain"] == "mozilla.org"
    assert abs(float(items[0]["visit_time"]) - 1_700_000_000) < 1
    assert page.next_cursor.endswith(":" + items[0]["visit_id"])


def test_firefox_never_falls_back_or_reuses_another_profiles_progress(tmp_path: Path) -> None:
    reader = _load_firefox_reader().FirefoxHistoryReader()
    for name in ("Work", "Other"):
        folder = tmp_path / "Profiles" / name
        folder.mkdir(parents=True)
        _write_places_db(folder / "places.sqlite")
    ini = tmp_path / "profiles.ini"
    ini.write_text("[Install01]\nDefault=Profiles/Work\n")
    params = dict(source_path=str(tmp_path), limit=5, start=None, end=None)
    with pytest.raises(FileNotFoundError):
        reader.read_visits(**params, profile="Missing", last_cursor=None)
    first = reader.read_visits(**params, profile="", last_cursor=None)
    assert first.visits[0]["profile"] == "Work"
    ini.write_text("[Install01]\nDefault=Profiles/Other\n")
    with pytest.raises(ValueError, match="selection changed"):
        reader.read_visits(**params, profile="", last_cursor=first.next_cursor)
    other = reader.read_visits(**params, profile="Other", last_cursor=None)
    assert other.visits[0]["profile_key"] != first.visits[0]["profile_key"]
    ini.write_text("[Install01]\nDefault=Profiles/Other\n[Install02]\nDefault=Profiles/Work\n")
    with pytest.raises(FileNotFoundError):
        reader.read_visits(**params, profile="", last_cursor=None)
