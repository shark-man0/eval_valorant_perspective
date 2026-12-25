"""Saved approvals and checkpoints must match the same files on every system.

The expected digest was computed with the code before the paths were made
portable, on Linux. The Windows CI run is what shows that Windows agrees.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath, PureWindowsPath

from valorant_ai_coach.hud.templates import HudTemplateProfile
from valorant_ai_coach.resources import portable_order

NAMES = ("templates/b.bin", "templates/A.bin", "templates-old/c.bin", "Z.bin", "a.bin")


def _profile(tmp_path: Path) -> tuple[HudTemplateProfile, Path]:
    for name in NAMES:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(name.encode("ascii"))
    layout = tmp_path / "layout.json"
    layout.write_bytes(b"{}")
    raw = {"schema_version": "1.0", "readers": {"x": {"templates": list(NAMES)}}}
    profile_path = tmp_path / "layout.templates.json"
    profile_path.write_bytes(json.dumps(raw).encode("ascii"))
    return HudTemplateProfile(profile_path, raw), layout


def test_profile_fingerprint_is_the_one_macos_and_linux_already_saved(tmp_path: Path) -> None:
    profile, layout = _profile(tmp_path)
    assert profile.fingerprint(layout) == (
        "f11be5a415a8bdfa653ed9fb8d458683772de4995cd277c68db4ff4fdd71eb3f"
    )


def test_portable_order_ignores_the_system_the_path_belongs_to() -> None:
    windows = sorted(map(PureWindowsPath, NAMES), key=portable_order)
    posix = sorted(map(PurePosixPath, NAMES))
    assert [p.as_posix() for p in windows] == [str(p) for p in posix]
    assert [p.as_posix() for p in sorted(map(PureWindowsPath, NAMES))] != [str(p) for p in posix]
