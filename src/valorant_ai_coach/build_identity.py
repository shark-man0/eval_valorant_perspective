"""Identity of the running build, used to keep saved partial work with its own build."""

from __future__ import annotations

import hashlib
import sys
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from valorant_ai_coach.resources import ResourceNotFoundError, resource_path, resource_root


@dataclass(frozen=True, slots=True)
class BuildIdentity:
    version: str
    source_sha256: str


def application_version(pyproject: Path | None = None) -> str:
    """Read ``[project].version``, the single source of truth also used by releases."""

    path = pyproject or resource_path("pyproject.toml")
    with path.open("rb") as stream:
        value = tomllib.load(stream).get("project", {}).get("version")
    if not isinstance(value, str) or not value:
        raise ValueError(f"アプリの版番号を読み取れません: {path.name}")
    return value


def package_source_root() -> Path:
    """Locate the Python sources that belong to the running build.

    A PyInstaller build runs from bytecode, so ``__file__`` has no source next to it.
    The spec ships the same sources for the Map worker, and those are read instead.
    """

    if getattr(sys, "frozen", False):
        return resource_root() / "map_worker" / "src" / "valorant_ai_coach"
    return Path(__file__).resolve().parent


def source_sha256(root: Path) -> str:
    """Hash every Python source below ``root``, independent of line-ending checkout."""

    sources = sorted((path.relative_to(root).as_posix(), path) for path in root.rglob("*.py"))
    if not sources:
        # Without sources two builds would look the same, so refuse instead of guessing.
        raise ResourceNotFoundError(f"アプリの実装を識別するソースが見つかりません: {root}")
    digest = hashlib.sha256()
    for name, path in sources:
        content = path.read_bytes().replace(b"\r\n", b"\n")
        line = f"{name}\0{hashlib.sha256(content).hexdigest()}\n"
        digest.update(line.encode("utf-8"))
    return digest.hexdigest()


@lru_cache(maxsize=1)
def build_identity() -> BuildIdentity:
    """Identify this process once; the code it has loaded does not change while it runs."""

    return BuildIdentity(application_version(), source_sha256(package_source_root()))
