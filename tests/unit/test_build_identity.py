"""The identity that ties saved partial work to the build that produced it."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from valorant_ai_coach import build_identity as module
from valorant_ai_coach.resources import ResourceNotFoundError

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "VALORANT-AI-Coach.spec"


def _tree(root: Path, files: dict[str, bytes]) -> Path:
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return root


def test_version_is_the_project_version_used_by_releases(tmp_path: Path) -> None:
    assert f'\nversion = "{module.application_version()}"\n' in (
        ROOT / "pyproject.toml"
    ).read_text(encoding="utf-8")
    broken = tmp_path / "pyproject.toml"
    broken.write_text("[project]\nname = 'x'\n", encoding="utf-8")
    with pytest.raises(ValueError, match="版番号"):
        module.application_version(broken)


def test_source_hash_tracks_content_names_and_nested_files(tmp_path: Path) -> None:
    files = {"a.py": b"x = 1\n", "nested/b.py": b"y = 2\n"}
    base = module.source_sha256(_tree(tmp_path / "base", files))
    assert module.source_sha256(_tree(tmp_path / "same", files)) == base
    for name, changed in {
        "dependency": {**files, "nested/b.py": b"y = 3\n"},
        "added": {**files, "nested/c.py": b""},
        "renamed": {"a.py": files["a.py"], "nested/c.py": files["nested/b.py"]},
        "swapped": {"a.py": files["nested/b.py"], "nested/b.py": files["a.py"]},
    }.items():
        assert module.source_sha256(_tree(tmp_path / name, changed)) != base, name


def test_source_hash_ignores_line_endings_and_bytecode(tmp_path: Path) -> None:
    unix = _tree(tmp_path / "unix", {"a.py": b"x = 1\ny = 2\n"})
    windows = _tree(
        tmp_path / "windows",
        {"a.py": b"x = 1\r\ny = 2\r\n", "__pycache__/a.cpython-312.pyc": b"cache"},
    )
    assert module.source_sha256(unix) == module.source_sha256(windows)


def test_missing_sources_are_refused_instead_of_looking_identical(tmp_path: Path) -> None:
    with pytest.raises(ResourceNotFoundError):
        module.source_sha256(tmp_path)


def test_packaged_build_reads_the_sources_shipped_for_the_map_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same markers that resources.resource_root() requires from a real bundle.
    bundle = _tree(
        tmp_path,
        {
            "schemas/round_package_schema_v2.json": b"{}",
            "config/valorant_evaluation_rules_v4.json": b"{}",
            "pyproject.toml": b'[project]\nversion = "9.8.7"\n',
            "map_worker/src/valorant_ai_coach/a.py": b"x = 1\n",
        },
    )
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    module.build_identity.cache_clear()
    try:
        identity = module.build_identity()
    finally:
        module.build_identity.cache_clear()
    assert identity.version == "9.8.7"
    assert identity.source_sha256 == module.source_sha256(
        bundle / "map_worker" / "src" / "valorant_ai_coach"
    )


def test_spec_ships_the_version_and_sources() -> None:
    text = SPEC.read_text(encoding="utf-8")
    assert 'add_file("pyproject.toml")' in text
    assert '"src/valorant_ai_coach"' in text
    assert 'Path("map_worker")' in text
