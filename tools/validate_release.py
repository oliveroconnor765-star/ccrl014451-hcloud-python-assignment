#!/usr/bin/env python3
"""Validate that a release tag, source versions, built distribution metadata,
and the released commit all agree before publishing to PyPI.

Called from the CI release workflow and can also be run locally::

    python3 tools/validate_release.py \
        --tag v2.21.0 \
        --commit HEAD \
        --main-branch origin/main \
        --dist-dir dist/
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path


# ---------------------------------------------------------------------------
# Individual validation helpers
# ---------------------------------------------------------------------------


def parse_tag_version(tag: str) -> str:
    """Return the PEP-440 version string encoded in a ``v<version>`` tag.

    Raises ``ValueError`` when *tag* does not follow the repository's
    ``v<version>`` convention (e.g. ``v2.21.0``).
    """
    match = re.fullmatch(r"v(\d+\.\d+\.\d+(?:[a-zA-Z0-9._+-]*)?)", tag)
    if not match:
        raise ValueError(
            f"Tag '{tag}' does not match the required v<version> format "
            f"(e.g. 'v2.21.0')."
        )
    return match.group(1)


def read_setup_py_version(root: Path) -> str:
    """Extract the ``version=`` string from ``setup.py``."""
    path = root / "setup.py"
    content = path.read_text(encoding="utf-8")
    match = re.search(r'version="([^"]+)"', content)
    if not match:
        raise ValueError(f"Could not find version in {path}")
    return match.group(1)


def read_version_py_version(root: Path) -> str:
    """Extract ``__version__`` from ``hcloud/_version.py``."""
    path = root / "hcloud" / "_version.py"
    content = path.read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', content)
    if not match:
        raise ValueError(f"Could not find __version__ in {path}")
    return match.group(1)


def read_dist_metadata_versions(dist_dir: Path) -> list[str]:
    """Return the ``Version:`` field from every built distribution.

    Both wheel (``.whl``) and sdist (``.tar.gz``) archives are inspected.
    Returns an empty list when no distributions are found.
    """
    versions: list[str] = []

    for whl in sorted(dist_dir.glob("*.whl")):
        with zipfile.ZipFile(whl) as zf:
            for name in zf.namelist():
                if name.endswith("/METADATA"):
                    data = zf.read(name).decode("utf-8")
                    for line in data.splitlines():
                        if line.lower().startswith("version:"):
                            versions.append(line.split(":", 1)[1].strip())
                            break
                    break

    for sdist in sorted(dist_dir.glob("*.tar.gz")):
        with tarfile.open(sdist, "r:gz") as tf:
            for member in tf.getmembers():
                if member.name.endswith("/PKG-INFO"):
                    fh = tf.extractfile(member)
                    if fh is not None:
                        data = fh.read().decode("utf-8")
                        for line in data.splitlines():
                            if line.lower().startswith("version:"):
                                versions.append(line.split(":", 1)[1].strip())
                                break
                    break

    return versions


def check_commit_on_branch(
    commit: str,
    branch: str,
    git: str = "git",
) -> bool:
    """Return ``True`` when *commit* is an ancestor of *branch*."""
    result = subprocess.run(
        [git, "merge-base", "--is-ancestor", commit, branch],
        capture_output=True,
    )
    return result.returncode == 0


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def validate_release(
    tag: str,
    commit: str,
    main_branch: str,
    root: Path,
    dist_dir: Path,
    git: str = "git",
) -> list[str]:
    """Run all release checks and return a list of error strings.

    An empty list means the release is valid.
    """
    errors: list[str] = []

    # 1. Tag format ---------------------------------------------------------
    try:
        tag_version = parse_tag_version(tag)
    except ValueError as exc:
        errors.append(str(exc))
        return errors

    # 2. Source-file versions -----------------------------------------------
    source_checks: list[tuple[str, object]] = [
        ("setup.py", read_setup_py_version),
        ("hcloud/_version.py", read_version_py_version),
    ]
    for label, reader in source_checks:
        try:
            v = reader(root)  # type: ignore[operator]
        except (ValueError, OSError) as exc:
            errors.append(str(exc))
            continue
        if v != tag_version:
            errors.append(
                f"{label} version '{v}' does not match tag version "
                f"'{tag_version}'."
            )

    # 3. Distribution metadata versions -------------------------------------
    if dist_dir.is_dir():
        dist_versions = read_dist_metadata_versions(dist_dir)
        if not dist_versions:
            errors.append(f"No distributions found in {dist_dir}.")
        else:
            for dv in dist_versions:
                if dv != tag_version:
                    errors.append(
                        f"Distribution metadata version '{dv}' does not match "
                        f"tag version '{tag_version}'."
                    )
    else:
        errors.append(f"Distribution directory {dist_dir} does not exist.")

    # 4. Commit membership --------------------------------------------------
    if not check_commit_on_branch(commit, main_branch, git=git):
        errors.append(
            f"Commit '{commit}' is not an ancestor of '{main_branch}'."
        )

    return errors


# ---------------------------------------------------------------------------
# CLI entry-point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate a release before publishing to PyPI.",
    )
    parser.add_argument("--tag", required=True, help="Release tag (e.g. v2.21.0)")
    parser.add_argument("--commit", default="HEAD", help="Commit SHA (default: HEAD)")
    parser.add_argument(
        "--main-branch", default="origin/main", help="Main branch ref"
    )
    parser.add_argument("--root", default=".", help="Repository root")
    parser.add_argument("--dist-dir", default="dist", help="Built distributions dir")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    dist_dir = Path(args.dist_dir).resolve()

    errors = validate_release(
        tag=args.tag,
        commit=args.commit,
        main_branch=args.main_branch,
        root=root,
        dist_dir=dist_dir,
    )

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        print("\nRelease validation FAILED.", file=sys.stderr)
        return 1

    print(f"Release validation passed for {args.tag}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
