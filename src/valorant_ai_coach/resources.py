from __future__ import annotations

import logging
import os
import sys
from pathlib import Path, PurePath

LOGGER = logging.getLogger(__name__)


class ResourceNotFoundError(FileNotFoundError):
    """Raised when an authoritative bundled resource cannot be located."""


def resource_root() -> Path:
    """Locate the project resources in editable and PyInstaller installations."""

    candidates: list[Path] = []
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        candidates.append(Path(bundle_root))
    module_path = Path(__file__).resolve()
    candidates.extend((module_path.parents[2], Path.cwd()))
    for candidate in candidates:
        if (candidate / "schemas" / "round_package_schema_v2.json").is_file() and (
            candidate / "config" / "valorant_evaluation_rules_v4.json"
        ).is_file():
            return candidate
    searched = ", ".join(str(path) for path in candidates)
    raise ResourceNotFoundError(f"正本リソースが見つかりません。検索先: {searched}")


def map_worker_root() -> Path:
    """Folder of the ``scripts`` package: ``map_worker`` in the packaged app."""
    root = resource_root()
    bundled = root / "map_worker"
    return bundled if bundled.is_dir() else root


def resource_path(relative_path: str | Path) -> Path:
    path = resource_root() / Path(relative_path)
    if not path.is_file():
        raise ResourceNotFoundError(f"リソースが見つかりません: {relative_path}")
    return path


def portable_order(path: PurePath) -> list[str]:
    """Sort key that orders paths alike on every system.

    Windows compares ``Path`` objects without regard to case, so a digest over
    sorted paths would differ there. This is the order macOS and Linux use.
    """
    return path.as_posix().split("/")


_MAX_LINK_HOPS = 8


def _real_executable(path: str) -> str:
    """Follow symbolic links by reading them, without traversing them.

    WinGet installs FFmpeg as symbolic links under ``WinGet\\Links``. Recent
    Windows releases can refuse to start a program through such a
    user-created link with WinError 448 ("untrusted mount point"). Starting
    the link's target directly avoids that refusal.
    """
    current = path
    for _ in range(_MAX_LINK_HOPS):
        try:
            if not os.path.islink(current):
                return current
            target = os.readlink(current)
        except OSError as exc:
            LOGGER.warning("Could not read link %s: %s", current, exc)
            return current
        LOGGER.info("Executable link %s points to %s", current, target)
        if target.startswith("\\\\?\\"):
            target = target[4:]
        if not os.path.isabs(target):
            target = os.path.join(os.path.dirname(current), target)
        current = os.path.normpath(target)
    return current


def _find_on_path_without_following(command: str) -> str | None:
    """Search PATH like Windows does, without following any link.

    ``shutil.which`` checks each candidate with ``os.stat``, which follows a
    symbolic link. When Windows refuses the link (WinError 448), that check
    fails silently and the WinGet link is never found. ``os.path.lexists``
    only reads the link itself.
    """
    names = [command]
    if not os.path.splitext(command)[1]:
        extensions = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
        names = [command + extension for extension in extensions if extension] + names
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        directory = directory.strip().strip('"')
        if not directory:
            continue
        for candidate_name in names:
            candidate = os.path.join(directory, candidate_name)
            if os.path.islink(candidate) or os.path.isfile(candidate):
                return candidate
    return None


def executable_path(configured: str, name: str, *, platform: str | None = None) -> str:
    """Resolve an optionally bundled FFmpeg tool without overriding custom paths.

    On Windows a tool reached through a symbolic link is replaced by the
    link's target (see ``_real_executable``).
    """
    resolved, how = _resolve_executable(configured, name, platform=platform)
    LOGGER.info("Executable %s: configured=%r -> %s (%s)", name, configured, resolved, how)
    return resolved


def _resolve_executable(
    configured: str, name: str, *, platform: str | None
) -> tuple[str, str]:
    value = str(configured).strip() or name
    windows = (platform or os.name) == "nt"
    if value.lower() not in {name.lower(), f"{name.lower()}.exe"}:
        return (_real_executable(value), "configured path") if windows else (
            value, "configured path"
        )
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        candidates = (
            Path(bundle_root) / "bin" / f"{name}.exe",
            Path(bundle_root) / "bin" / name,
        )
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate), "bundled"
    if windows:
        found = _find_on_path_without_following(value)
        if found:
            return _real_executable(found), f"found on PATH as {found}"
        return value, "not found on PATH"
    return value, "left to the operating system"
