"""The identity that ties saved partial work to the build that produced it."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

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


def _spec_datas(monkeypatch: pytest.MonkeyPatch) -> set[tuple[str, str]]:
    """Run the spec with PyInstaller's builders stubbed and return what it ships."""

    # The licence notices describe a real build and need PyInstaller installed; they have
    # their own tests (test_third_party_notices.py).
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(sys.modules, "third_party_notices", MagicMock())
    shipped: list[tuple[str, str]] = []

    def analysis(*_args: object, datas: list[tuple[str, str]], **_kwargs: object) -> MagicMock:
        shipped.extend(datas)
        return MagicMock()

    namespace: dict[str, object] = {"SPECPATH": str(ROOT), "Analysis": analysis}
    namespace.update({name: MagicMock() for name in ("PYZ", "EXE", "COLLECT")})
    exec(compile(SPEC.read_text(encoding="utf-8"), str(SPEC), "exec"), namespace)
    return {
        (Path(source).relative_to(ROOT).as_posix(), (Path(target) / Path(source).name).as_posix())
        for source, target in shipped
    }


def test_spec_ships_version_and_sources_where_the_packaged_modules_look(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    datas = _spec_datas(monkeypatch)
    assert ("pyproject.toml", "pyproject.toml") in datas
    sources = [
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "src" / "valorant_ai_coach").rglob("*.py")
    ]
    assert "src/valorant_ai_coach/video/native.py" in sources
    for source in sources:
        # __file__ of a bundled module is <bundle>/valorant_ai_coach/...; the Map worker
        # runs the second copy with a separate Python.
        assert (source, source.removeprefix("src/")) in datas
        assert (source, f"map_worker/{source}") in datas
