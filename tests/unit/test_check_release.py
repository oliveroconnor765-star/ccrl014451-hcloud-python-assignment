# pylint: disable=invalid-name

from __future__ import annotations

import importlib.util
import io
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

# The release validator lives in tools/ (outside the importable package), so it
# is loaded directly by path to keep these tests self-contained and locally
# runnable.
_MODULE_PATH = Path(__file__).resolve().parents[2] / "tools" / "check_release.py"
_spec = importlib.util.spec_from_file_location("check_release", _MODULE_PATH)
assert _spec is not None and _spec.loader is not None
check_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_release)


def _metadata(name: str, version: str) -> str:
    return f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"


def make_wheel(
    directory: Path,
    *,
    name: str = "hcloud",
    version: str,
    metadata_version: str | None = None,
) -> Path:
    metadata_version = version if metadata_version is None else metadata_version
    wheel_path = directory / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as archive:
        archive.writestr(
            f"{name}-{version}.dist-info/METADATA",
            _metadata(name, metadata_version),
        )
    return wheel_path


def make_sdist(
    directory: Path,
    *,
    name: str = "hcloud",
    version: str,
    metadata_version: str | None = None,
) -> Path:
    metadata_version = version if metadata_version is None else metadata_version
    sdist_path = directory / f"{name}-{version}.tar.gz"
    payload = _metadata(name, metadata_version).encode("utf-8")
    with tarfile.open(sdist_path, "w:gz") as archive:
        info = tarfile.TarInfo(f"{name}-{version}/PKG-INFO")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    return sdist_path


def write_setup_py(path: Path, version: str) -> None:
    path.write_text(
        "setup(\n" f'    version="{version}",  # x-releaser-pleaser-version\n' ")\n",
        encoding="utf-8",
    )


def write_version_py(path: Path, version: str) -> None:
    path.write_text(
        f'__version__ = "{version}"  # x-releaser-pleaser-version\n',
        encoding="utf-8",
    )


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def init_repo(path: Path) -> None:
    _git(["init", "-b", "main"], path)
    _git(["config", "user.email", "test@example.com"], path)
    _git(["config", "user.name", "Test"], path)
    _git(["config", "commit.gpgsign", "false"], path)


def commit_file(repo: Path, name: str, content: str, message: str) -> str:
    (repo / name).write_text(content, encoding="utf-8")
    _git(["add", "."], repo)
    _git(["commit", "-m", message], repo)
    return check_release.resolve_commit("HEAD", cwd=repo)


def _consistent_inputs(version: str = "2.21.0") -> dict[str, dict[str, str | None]]:
    return {
        "source_versions": {"setup.py": version, "hcloud/_version.py": version},
        "dist_versions": {
            f"hcloud-{version}-py3-none-any.whl": version,
            f"hcloud-{version}.tar.gz": version,
        },
    }


def _always_on_main(_: str) -> bool:
    return True


def _never_on_main(_: str) -> bool:
    return False


@pytest.mark.parametrize(
    "tag,expected",
    [
        ("v2.21.0", "2.21.0"),
        ("v10.0.0", "10.0.0"),
        ("v2.21.0rc1", "2.21.0rc1"),
        ("v2.21.0.post1", "2.21.0.post1"),
        ("v1.2.3+local", "1.2.3+local"),
        ("  v2.21.0  ", "2.21.0"),
    ],
)
def test_parse_tag_valid(tag: str, expected: str) -> None:
    assert check_release.parse_tag(tag) == expected


@pytest.mark.parametrize(
    "tag",
    ["", "v", "2.21.0", "v.2.0", "v-2.0", "v 2.0", "version-2.21.0", "release/v2.0.0"],
)
def test_parse_tag_malformed(tag: str) -> None:
    assert check_release.parse_tag(tag) is None


def test_read_source_versions(tmp_path: Path) -> None:
    write_setup_py(tmp_path / "setup.py", "2.21.0")
    (tmp_path / "hcloud").mkdir()
    write_version_py(tmp_path / "hcloud" / "_version.py", "2.21.0")

    versions = check_release.read_source_versions(tmp_path)

    assert versions == {"setup.py": "2.21.0", "hcloud/_version.py": "2.21.0"}


def test_read_source_versions_missing_marker_or_file(tmp_path: Path) -> None:
    (tmp_path / "setup.py").write_text('version = "2.21.0"\n', encoding="utf-8")

    versions = check_release.read_source_versions(
        tmp_path, ["setup.py", "hcloud/_version.py"]
    )

    assert versions == {"setup.py": None, "hcloud/_version.py": None}


def test_read_dist_versions(tmp_path: Path) -> None:
    make_wheel(tmp_path, version="2.21.0")
    make_sdist(tmp_path, version="2.21.0")

    versions = check_release.read_dist_versions(tmp_path)

    assert versions == {
        "hcloud-2.21.0-py3-none-any.whl": "2.21.0",
        "hcloud-2.21.0.tar.gz": "2.21.0",
    }


def test_valid_release_has_no_problems() -> None:
    inputs = _consistent_inputs()

    problems = check_release.check_release(
        tag="v2.21.0",
        commit="abc123",
        is_commit_on_main=_always_on_main,
        **inputs,
    )

    assert problems == []


def test_mismatched_tag_is_rejected() -> None:
    inputs = _consistent_inputs("2.21.0")

    problems = check_release.check_release(
        tag="v9.9.9",
        commit="abc123",
        is_commit_on_main=_always_on_main,
        **inputs,
    )

    assert any("setup.py" in p and "9.9.9" in p for p in problems)
    assert any("hcloud/_version.py" in p and "9.9.9" in p for p in problems)
    assert any(".whl" in p and "9.9.9" in p for p in problems)


def test_malformed_tag_is_rejected() -> None:
    inputs = _consistent_inputs()

    problems = check_release.check_release(
        tag="2.21.0",
        commit="abc123",
        is_commit_on_main=_always_on_main,
        **inputs,
    )

    assert any("malformed" in p for p in problems)


def test_inconsistent_source_versions_are_rejected() -> None:
    inputs = _consistent_inputs("2.21.0")
    inputs["source_versions"]["hcloud/_version.py"] = "2.99.0"

    problems = check_release.check_release(
        tag="v2.21.0",
        commit="abc123",
        is_commit_on_main=_always_on_main,
        **inputs,
    )

    assert problems == [
        "version in hcloud/_version.py is '2.99.0' but the release tag is '2.21.0'"
    ]


def test_invalid_distribution_metadata_is_rejected(tmp_path: Path) -> None:
    make_wheel(tmp_path, version="2.21.0", metadata_version="0.0.0")
    make_sdist(tmp_path, version="2.21.0")
    dist_versions = check_release.read_dist_versions(tmp_path)

    problems = check_release.check_release(
        tag="v2.21.0",
        source_versions={"setup.py": "2.21.0", "hcloud/_version.py": "2.21.0"},
        dist_versions=dist_versions,
        commit="abc123",
        is_commit_on_main=_always_on_main,
    )

    assert any(
        "metadata version" in p and "0.0.0" in p and ".whl" in p for p in problems
    )


def test_release_commit_outside_main_is_rejected() -> None:
    inputs = _consistent_inputs()

    problems = check_release.check_release(
        tag="v2.21.0",
        commit="deadbeef",
        is_commit_on_main=_never_on_main,
        **inputs,
    )

    assert problems == [
        "release commit deadbeef is not part of the main branch history"
    ]


def test_missing_distributions_are_rejected() -> None:
    problems = check_release.check_release(
        tag="v2.21.0",
        source_versions={"setup.py": "2.21.0", "hcloud/_version.py": "2.21.0"},
        dist_versions={},
        commit="abc123",
        is_commit_on_main=_always_on_main,
    )

    assert any("no built distributions" in p for p in problems)


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not available")
def test_real_git_ancestry(tmp_path: Path) -> None:
    init_repo(tmp_path)
    first = commit_file(tmp_path, "a.txt", "1", "first")
    main_tip = commit_file(tmp_path, "a.txt", "2", "second")
    _git(["checkout", "-b", "side", first], tmp_path)
    side = commit_file(tmp_path, "b.txt", "3", "side")

    assert check_release.is_ancestor(first, "main", cwd=tmp_path) is True
    assert check_release.is_ancestor(main_tip, "main", cwd=tmp_path) is True
    assert check_release.is_ancestor(side, "main", cwd=tmp_path) is False
    assert check_release.is_ancestor("does-not-exist", "main", cwd=tmp_path) is False
    assert check_release.resolve_commit("main", cwd=tmp_path) == main_tip


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not available")
def test_main_accepts_valid_release(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    init_repo(tmp_path)
    write_setup_py(tmp_path / "setup.py", "2.21.0")
    (tmp_path / "hcloud").mkdir()
    write_version_py(tmp_path / "hcloud" / "_version.py", "2.21.0")
    _git(["add", "."], tmp_path)
    _git(["commit", "-m", "release 2.21.0"], tmp_path)

    dist = tmp_path / "dist"
    dist.mkdir()
    make_wheel(dist, version="2.21.0")
    make_sdist(dist, version="2.21.0")

    exit_code = check_release.main(
        [
            "--tag",
            "v2.21.0",
            "--root",
            str(tmp_path),
            "--dist",
            str(dist),
            "--main-ref",
            "main",
        ]
    )

    assert exit_code == 0
    assert "succeeded" in capsys.readouterr().out


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not available")
def test_main_blocks_release_outside_main(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    init_repo(tmp_path)
    write_setup_py(tmp_path / "setup.py", "2.21.0")
    (tmp_path / "hcloud").mkdir()
    write_version_py(tmp_path / "hcloud" / "_version.py", "2.21.0")
    _git(["add", "."], tmp_path)
    _git(["commit", "-m", "release 2.21.0"], tmp_path)
    _git(["checkout", "-b", "side"], tmp_path)
    commit_file(tmp_path, "extra.txt", "x", "off-main commit")

    dist = tmp_path / "dist"
    dist.mkdir()
    make_wheel(dist, version="2.21.0")
    make_sdist(dist, version="2.21.0")

    exit_code = check_release.main(
        [
            "--tag",
            "v2.21.0",
            "--root",
            str(tmp_path),
            "--dist",
            str(dist),
            "--main-ref",
            "main",
        ]
    )

    assert exit_code == 1
    assert "main branch history" in capsys.readouterr().err
