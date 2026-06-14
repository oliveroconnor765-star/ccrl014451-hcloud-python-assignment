"""Validate that a PyPI release is internally consistent before publishing.

This guards the release pipeline against two failure modes that would otherwise
publish the wrong code or version:

* A release tag whose version does not match the version that the repository
  actually ships (the v<version> tag, the in-tree version declarations, and the
  metadata baked into the built wheel and source distribution).
* A release created from a commit that is not part of the main branch history.

The checks are intentionally side-effect free and return a list of problems so
that they can be exercised by unit tests and so that every disagreement is
reported at once. main() exits non-zero when any problem is found, which fails
the release job and prevents the publish step from running.
"""

from __future__ import annotations

import argparse
import email
import re
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

# Files that declare the package version, marked with the releaser-pleaser
# comment. Keep this in sync with the extra-files list in
# .github/workflows/releaser-pleaser.yml.
DEFAULT_SOURCE_FILES: tuple[str, ...] = ("setup.py", "hcloud/_version.py")

# The releaser-pleaser marker that flags a line as carrying the version string.
VERSION_MARKER = "x-releaser-pleaser-version"

# The repository tags releases as v<version> (e.g. v2.21.0). The version part
# must look like a version: it starts with a digit and only contains the
# characters used by PEP 440 / semantic versions.
TAG_RE = re.compile(r"^v(?P<version>[0-9][0-9A-Za-z.\-+_]*)$")

# Matches the first single- or double-quoted string on a line.
_QUOTED_RE = re.compile(r"""['"]([^'"]+)['"]""")


def parse_tag(tag: str) -> str | None:
    """Return the version encoded in a v<version> tag, or None.

    None signals a malformed tag (missing the v prefix, empty, or containing
    characters that do not belong in a version).
    """
    match = TAG_RE.match(tag.strip())
    if match is None:
        return None
    return match.group("version")


def _extract_marked_version(text: str) -> str | None:
    for line in text.splitlines():
        if VERSION_MARKER in line:
            match = _QUOTED_RE.search(line)
            if match is not None:
                return match.group(1)
    return None


def read_source_versions(
    root: Path,
    source_files: Iterable[str] = DEFAULT_SOURCE_FILES,
) -> dict[str, str | None]:
    """Read the version declared in each source file.

    The value is None when the file is missing or does not contain a line marked
    with VERSION_MARKER.
    """
    versions: dict[str, str | None] = {}
    for relative in source_files:
        path = root / relative
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            versions[relative] = None
            continue
        versions[relative] = _extract_marked_version(text)
    return versions


def _version_from_metadata(raw: bytes) -> str | None:
    message = email.message_from_bytes(raw)
    return message.get("Version")


def read_wheel_version(path: Path) -> str | None:
    """Return the Version from a wheel's dist-info METADATA file."""
    with zipfile.ZipFile(path) as archive:
        names = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        if not names:
            return None
        raw = archive.read(min(names, key=len))
    return _version_from_metadata(raw)


def read_sdist_version(path: Path) -> str | None:
    """Return the Version from a source distribution's PKG-INFO file."""
    with tarfile.open(path, "r:gz") as archive:
        members = [m for m in archive.getmembers() if m.name.endswith("PKG-INFO")]
        if not members:
            return None
        member = min(members, key=lambda m: m.name.count("/"))
        extracted = archive.extractfile(member)
        if extracted is None:
            return None
        with extracted:
            raw = extracted.read()
    return _version_from_metadata(raw)


def read_dist_versions(dist_dir: Path) -> dict[str, str | None]:
    """Read the metadata version of every built distribution in dist_dir."""
    versions: dict[str, str | None] = {}
    for path in sorted(dist_dir.glob("*.whl")):
        versions[path.name] = read_wheel_version(path)
    for path in sorted(dist_dir.glob("*.tar.gz")):
        versions[path.name] = read_sdist_version(path)
    return versions


def check_release(
    *,
    tag: str,
    source_versions: dict[str, str | None],
    dist_versions: dict[str, str | None],
    commit: str,
    is_commit_on_main: Callable[[str], bool],
) -> list[str]:
    """Return a list of problems; an empty list means the release is valid.

    The tag version is the single source of truth: every in-tree declaration and
    every built distribution must match it, and the released commit must belong
    to the main branch history.
    """
    problems: list[str] = []

    version = parse_tag(tag)
    if version is None:
        problems.append(
            f"release tag {tag!r} is malformed; expected the v<version> convention"
        )

    for name, declared in source_versions.items():
        if declared is None:
            problems.append(f"could not find a version declaration in {name}")
        elif version is not None and declared != version:
            problems.append(
                f"version in {name} is {declared!r} but the release tag is {version!r}"
            )

    if not dist_versions:
        problems.append("no built distributions were found to validate")
    for name, built in dist_versions.items():
        if built is None:
            problems.append(f"distribution {name} has no readable version metadata")
        elif version is not None and built != version:
            problems.append(
                f"distribution {name} metadata version is {built!r} "
                f"but the release tag is {version!r}"
            )

    if not is_commit_on_main(commit):
        problems.append(
            f"release commit {commit} is not part of the main branch history"
        )

    return problems


def _run_git(args: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def resolve_commit(ref: str, *, cwd: Path) -> str:
    """Resolve a ref (e.g. HEAD or a tag) to a full commit SHA."""
    result = _run_git(["rev-list", "-n", "1", ref], cwd=cwd)
    if result.returncode != 0:
        raise RuntimeError(
            f"could not resolve commit for {ref!r}: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def is_ancestor(commit: str, ref: str, *, cwd: Path) -> bool:
    """Return whether commit is an ancestor of (or equal to) ref.

    Any git error (e.g. an unknown commit or ref) is treated as "not an
    ancestor" so that the release fails closed.
    """
    result = _run_git(["merge-base", "--is-ancestor", commit, ref], cwd=cwd)
    return result.returncode == 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate a PyPI release.")
    parser.add_argument("--tag", required=True, help="The release tag, e.g. v2.21.0.")
    parser.add_argument(
        "--commit",
        default=None,
        help="The released commit. Defaults to HEAD of --root.",
    )
    parser.add_argument(
        "--dist",
        type=Path,
        default=Path("dist"),
        help="Directory containing the built wheel and source distribution.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("."),
        help="Repository root used to read source versions and run git.",
    )
    parser.add_argument(
        "--main-ref",
        default="refs/remotes/origin/main",
        help="Git ref for the main branch used for the ancestry check.",
    )
    parser.add_argument(
        "--source-file",
        action="append",
        dest="source_files",
        default=None,
        help="Override the version-declaring source files (repeatable).",
    )
    args = parser.parse_args(argv)

    source_files = (
        tuple(args.source_files) if args.source_files else DEFAULT_SOURCE_FILES
    )
    source_versions = read_source_versions(args.root, source_files)
    dist_versions = read_dist_versions(args.dist)

    commit = args.commit or resolve_commit("HEAD", cwd=args.root)

    def predicate(candidate: str) -> bool:
        return is_ancestor(candidate, args.main_ref, cwd=args.root)

    problems = check_release(
        tag=args.tag,
        source_versions=source_versions,
        dist_versions=dist_versions,
        commit=commit,
        is_commit_on_main=predicate,
    )

    if problems:
        print("Release validation failed:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    print(f"Release validation succeeded for tag {args.tag} (commit {commit}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
