"""Tests for deterministic per-plugin archive building and verification."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tarfile

import package_archives
from package_identity import tracked_plugin_package_files

ROOT = Path(__file__).resolve().parents[1]


def test_deterministic_plugin_tarball_is_byte_reproducible_and_safe() -> None:
    plugin_dir = ROOT / "plugins" / "chrome-history"
    files = package_archives.materialize_package_files(
        tracked_plugin_package_files(ROOT, plugin_dir)
    )

    first = package_archives.build_deterministic_plugin_tarball("chrome-history", files)
    second = package_archives.build_deterministic_plugin_tarball(
        "chrome-history",
        list(reversed(files)),
    )

    assert first == second
    assert package_archives.archive_sha256(first) == package_archives.archive_sha256(second)

    with tarfile.open(fileobj=io.BytesIO(first), mode="r:gz") as archive:
        names = [member.name for member in archive.getmembers()]
        assert "chrome-history/plugin.toml" in names
        for member in archive.getmembers():
            assert member.mtime == 0
            assert member.uid == 0
            assert member.gid == 0
            assert member.uname == ""
            assert member.gname == ""


def test_build_all_packages_matches_generated_registry(tmp_path: Path) -> None:
    registry = json.loads((ROOT / "registry.json").read_text(encoding="utf-8"))
    written = package_archives.build_all_packages(
        repo_root=ROOT,
        registry_path=ROOT / "registry.json",
        output_dir=tmp_path,
        staged=True,
        verify_registry=True,
    )

    assert len(written) == len(registry["plugins"])
    for archive_path in written:
        assert archive_path.is_file()
        assert archive_path.stat().st_size > 0
