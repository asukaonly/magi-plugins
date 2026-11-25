#!/usr/bin/env python3
"""Deterministic per-plugin archive builder and verifier for Magi registry v5.

Reads tracked plugin files from a frozen Git tree (staged index or commit ref),
packages each plugin into a reproducible ``<plugin_id>-<version>.tar.gz`` with
normalized headers (mtime=0, uid=0, gid=0, sorted POSIX paths), and optionally
verifies every generated digest against ``registry.json``.

Usage:
    python scripts/package_archives.py --output-dir dist/packages --verify-registry registry.json
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import gzip
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tarfile

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from magi_plugin_sdk.package_identity import PackageFile  # noqa: E402
from package_identity import (  # noqa: E402
    PackageIdentityError,
    package_sha256,
    snapshot_git_index,
    tracked_plugin_package_files,
)

REPO_ROOT = SCRIPT_DIR.parent
PACKAGES_RELEASE_TAG = "packages"
PACKAGES_RELEASE_BASE_URL = (
    f"https://github.com/asukaonly/magi-plugins/releases/download/{PACKAGES_RELEASE_TAG}"
)
DEFAULT_ARCHIVE_URLS: tuple[str, ...] = (
    "https://codeload.github.com/asukaonly/magi-plugins/tar.gz/refs/heads/main",
)


def package_archive_filename(plugin_id: str, version: str) -> str:
    """Return the canonical release asset filename for one plugin version."""

    return f"{plugin_id}-{version}.tar.gz"


def package_archive_url(
    plugin_id: str,
    version: str,
    *,
    base_url: str = PACKAGES_RELEASE_BASE_URL,
) -> str:
    """Return the direct HTTPS download URL for one per-plugin archive."""

    return f"{base_url.rstrip('/')}/{package_archive_filename(plugin_id, version)}"


def materialize_package_files(files: Sequence[PackageFile]) -> list[PackageFile]:
    """Read each PackageFile chunk iterable once into a repeatable in-memory tuple."""

    materialized: list[PackageFile] = []
    for package_file in files:
        content = b"".join(bytes(chunk) for chunk in package_file.chunks)
        if len(content) != package_file.content_size:
            raise PackageIdentityError(
                f"Package file size mismatch for {package_file.path.relative_path}: "
                f"expected {package_file.content_size}, got {len(content)}"
            )
        materialized.append(
            PackageFile(
                path=package_file.path,
                content_size=package_file.content_size,
                chunks=(content,),
                executable=package_file.executable,
            )
        )
    return materialized


def build_deterministic_plugin_tarball(
    plugin_id: str,
    files: Sequence[PackageFile],
) -> bytes:
    """Build a byte-for-byte reproducible ``.tar.gz`` containing ``<plugin_id>/...``."""

    ordered_files = sorted(
        files,
        key=lambda item: item.path.relative_path.encode("utf-8"),
    )

    directories: set[str] = {plugin_id}
    for package_file in ordered_files:
        rel = PurePosixPath(package_file.path.relative_path)
        for parent in rel.parents:
            parent_str = parent.as_posix()
            if parent_str and parent_str != ".":
                directories.add(f"{plugin_id}/{parent_str}")

    raw_buffer = io.BytesIO()
    with gzip.GzipFile(
        filename="",
        mode="wb",
        fileobj=raw_buffer,
        mtime=0,
        compresslevel=9,
    ) as gz_stream:
        with tarfile.open(
            fileobj=gz_stream,
            mode="w",
            format=tarfile.PAX_FORMAT,
        ) as archive:
            for directory in sorted(directories, key=lambda path: path.encode("utf-8")):
                dir_info = tarfile.TarInfo(name=directory)
                dir_info.type = tarfile.DIRTYPE
                dir_info.mode = 0o755
                dir_info.mtime = 0
                dir_info.uid = 0
                dir_info.gid = 0
                dir_info.uname = ""
                dir_info.gname = ""
                archive.addfile(dir_info)

            for package_file in ordered_files:
                content = b"".join(bytes(chunk) for chunk in package_file.chunks)
                if len(content) != package_file.content_size:
                    raise PackageIdentityError(
                        f"Package file size mismatch for {package_file.path.relative_path}: "
                        f"expected {package_file.content_size}, got {len(content)}"
                    )
                member_name = f"{plugin_id}/{package_file.path.relative_path}"
                file_info = tarfile.TarInfo(name=member_name)
                file_info.type = tarfile.REGTYPE
                file_info.size = len(content)
                file_info.mode = 0o755 if package_file.executable else 0o644
                file_info.mtime = 0
                file_info.uid = 0
                file_info.gid = 0
                file_info.uname = ""
                file_info.gname = ""
                archive.addfile(file_info, io.BytesIO(content))

    return raw_buffer.getvalue()


def archive_sha256(payload: bytes) -> str:
    """Return the lowercase hex SHA-256 digest of archive bytes."""

    return hashlib.sha256(payload).hexdigest()


def _resolve_tree_id(repo_root: Path, *, ref: str | None, staged: bool) -> str:
    if staged:
        return snapshot_git_index(repo_root)
    target = ref or "HEAD"
    result = subprocess.run(
        ["git", "rev-parse", f"{target}^{{tree}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise PackageIdentityError(
            f"Cannot resolve Git tree for {target}: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def build_all_packages(
    *,
    repo_root: Path = REPO_ROOT,
    registry_path: Path | None = None,
    output_dir: Path,
    ref: str | None = None,
    staged: bool = False,
    verify_registry: bool = True,
) -> list[Path]:
    """Write deterministic archives for all entries in ``registry.json``."""

    resolved_registry = registry_path or (repo_root / "registry.json")
    registry = json.loads(resolved_registry.read_text(encoding="utf-8"))
    tree_id = _resolve_tree_id(repo_root, ref=ref, staged=staged)
    output_dir.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    for entry in registry.get("plugins", []):
        plugin_id = str(entry["plugin_id"])
        version = str(entry["version"])
        plugin_dir = repo_root / entry["path"]
        files = materialize_package_files(
            tracked_plugin_package_files(repo_root, plugin_dir, tree_id=tree_id)
        )
        computed_pkg_sha = package_sha256(files)
        payload = build_deterministic_plugin_tarball(plugin_id, files)
        computed_archive_sha = archive_sha256(payload)

        if verify_registry:
            expected_pkg_sha = entry.get("package_sha256")
            if computed_pkg_sha != expected_pkg_sha:
                raise PackageIdentityError(
                    f"package_sha256 mismatch for {plugin_id}@{version}: "
                    f"expected {expected_pkg_sha}, computed {computed_pkg_sha}"
                )
            expected_archive_sha = entry.get("archive_sha256")
            if computed_archive_sha != expected_archive_sha:
                raise PackageIdentityError(
                    f"archive_sha256 mismatch for {plugin_id}@{version}: "
                    f"expected {expected_archive_sha}, computed {computed_archive_sha}"
                )

        target = output_dir / package_archive_filename(plugin_id, version)
        target.write_bytes(payload)
        written.append(target)

    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory where deterministic .tar.gz archives will be written.",
    )
    parser.add_argument(
        "--registry",
        type=Path,
        default=REPO_ROOT / "registry.json",
        help="Path to registry.json.",
    )
    parser.add_argument(
        "--ref",
        default="HEAD",
        help="Git ref whose tracked plugin files should be packaged (ignored with --staged).",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Read tracked plugin files from the staged Git index instead of a commit ref.",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip verifying generated digests against registry.json.",
    )
    args = parser.parse_args(argv)

    written = build_all_packages(
        repo_root=REPO_ROOT,
        registry_path=args.registry,
        output_dir=args.output_dir,
        ref=args.ref,
        staged=args.staged,
        verify_registry=not args.no_verify,
    )
    print(f"Built {len(written)} deterministic plugin archives in {args.output_dir}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (PackageIdentityError, ValueError, OSError) as exc:
        raise SystemExit(f"error: {exc}") from exc
