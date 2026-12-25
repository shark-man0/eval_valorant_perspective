"""The packaged application carries the licence texts of what it contains."""

from __future__ import annotations

import importlib.metadata
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load_module():
    path = ROOT / "scripts" / "release" / "third_party_notices.py"
    spec = importlib.util.spec_from_file_location("third_party_notices", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def notices(monkeypatch):
    module = load_module()
    # The boot loader's package is installed only where the application is built.
    monkeypatch.setattr(module, "BOOT_LOADER", "numpy")
    monkeypatch.setattr(module, "python_licence", lambda: "PYTHON LICENCE")
    return module


def test_notices_name_every_collected_package_with_its_version_and_licence(
    notices, tmp_path: Path,
) -> None:
    path = notices.write_notices(
        tmp_path / "build" / "notices.txt",
        {"cv2", "numpy.core", "PySide6", "shapely", "valorant_ai_coach.main", "json"})
    text = path.read_text(encoding="utf-8")
    for name in ("opencv-python", "numpy", "PySide6_Essentials", "shapely"):
        assert f"{name} {importlib.metadata.version(name)}" in text
    assert "valorant-ai-coach " not in text
    assert "PYTHON LICENCE" in text
    # The libraries under the LGPL: full texts and where their source code is.
    assert "GNU LESSER GENERAL PUBLIC LICENSE\n                       Version 3" in text
    assert "GNU LESSER GENERAL PUBLIC LICENSE\n                       Version 2.1" in text
    assert f"PySide6-{importlib.metadata.version('PySide6')}-src/" in text


def test_a_package_without_a_licence_text_stops_the_build(notices) -> None:
    class Unlicensed:
        metadata = {"Name": "unlicensed"}
        files = ()

    with pytest.raises(ValueError, match="unlicensed"):
        notices.licence_texts(Unlicensed())


def test_the_build_writes_the_notices_and_leaves_out_the_gpl_only_qt_plugin() -> None:
    spec = (ROOT / "VALORANT-AI-Coach.spec").read_text(encoding="utf-8")
    script = (ROOT / "scripts/release/build_release.ps1").read_text(encoding="utf-8")
    assert "write_notices(" in spec
    assert spec.count('"virtualkeyboard" not in entry[0].lower()') == 2
    assert '"_internal\\THIRD-PARTY-NOTICES.txt"' in script
    assert '$relative -match "virtualkeyboard"' in script
