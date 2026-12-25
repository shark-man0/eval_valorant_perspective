"""Configuration files from elsewhere cannot choose what the application starts."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from tests.unit.test_bootstrap_backend import make_store
from tests.unit.test_timeline_video_processor import write_assets
from valorant_ai_coach.application.timeline_video_processor import TimelineAssets
from valorant_ai_coach.bootstrap import build_services
from valorant_ai_coach.config_trust import (
    OWN_READERS,
    UntrustedConfigurationError,
    check_reading_configuration,
)
from valorant_ai_coach.resources import resource_path
from valorant_ai_coach.settings import AppSettings

ROOT = Path(__file__).resolve().parents[2]
SCREEN_CUES = "valorant_ai_coach.temporal.screen_cues:ScreenCueObserver"


def write(path: Path, value: object) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def template(executable: object) -> dict:
    return {"schema_version": "1.0", "anchors": {}, "readers": {
        "round_timer": {"kind": "text", "language": "eng", "executable": executable}}}


@pytest.mark.parametrize("executable", ["tesseract", "tesseract.exe", "Tesseract"])
def test_tesseract_on_the_path_is_accepted(tmp_path: Path, executable: str) -> None:
    check_reading_configuration(write(tmp_path / "profile.json", template(executable)))


def test_an_absolute_tesseract_is_accepted_and_any_other_program_is_refused(
    tmp_path: Path,
) -> None:
    profile = tmp_path / "profile.json"
    check_reading_configuration(write(profile, template(str(tmp_path / "tesseract"))))
    for refused in ("cmd.exe", str(tmp_path / "other"), "./tesseract", "tools\\tesseract.exe",
                    "\\\\host\\share\\tesseract.exe", "//host/share/tesseract", "", None, 1):
        with pytest.raises(UntrustedConfigurationError):
            check_reading_configuration(write(profile, template(refused)))


def test_every_file_of_a_reader_chain_is_checked(tmp_path: Path) -> None:
    profile = write(tmp_path / "profile.bin", template("tesseract"))
    base = write(tmp_path / "base", {"layout": "layout.json", "profile": str(profile)})
    parent = write(tmp_path / "parent.json", {
        "parent_observer": "valorant_ai_coach.temporal.match_observer:ProfileHudObserver",
        "parent_config": str(base)})
    reader = write(tmp_path / "reader.json", {
        "parent_observer": SCREEN_CUES, "parent_config": str(parent), "tessdata": str(tmp_path),
        "itself": "reader.json"})
    check_reading_configuration(reader)
    write(profile, template("other-program"))
    with pytest.raises(UntrustedConfigurationError, match="tesseract"):
        check_reading_configuration(reader)


@pytest.mark.parametrize("name", [
    "subprocess:run", "os:remove", "valorant_ai_coach.temporal.replay:write_private",
    "valorant_ai_coach.temporal.screen_cues:importlib", SCREEN_CUES + ":x", "", None])
def test_only_the_readers_of_the_application_are_accepted(tmp_path: Path, name: object) -> None:
    with pytest.raises(UntrustedConfigurationError, match="読み取り器"):
        check_reading_configuration(write(tmp_path / "reader.json", {"parent_observer": name}))


def test_every_reader_that_a_configuration_can_name_is_listed() -> None:
    package = ROOT / "src/valorant_ai_coach/temporal"
    found = set()
    for source in package.rglob("*.py"):
        module = ".".join(source.relative_to(ROOT / "src").with_suffix("").parts)
        for node in ast.parse(source.read_text(encoding="utf-8")).body:
            if not isinstance(node, ast.ClassDef) or not node.name.endswith("Observer"):
                continue
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "__init__" and (
                        [ast.unparse(a.annotation) for a in item.args.args[1:]] == ["Path"]):
                    found.add(f"{module}:{node.name}")
    assert found == OWN_READERS


@pytest.mark.parametrize("beside_layout", [False, True])
def test_the_hud_profile_is_checked_before_anything_is_started(
    tmp_path: Path, beside_layout: bool,
) -> None:
    layout = tmp_path / "layout.json"
    layout.write_bytes(resource_path("config/hud_layout_1080p_v3.json").read_bytes())
    profile = write(tmp_path / ("layout.templates.json" if beside_layout else "selected.json"),
                    template("other-program"))
    store = make_store(tmp_path)
    store.save(AppSettings(data_dir=tmp_path, hud_mode="real", hud_layout_path=str(layout),
                           hud_template_profile_path="" if beside_layout else str(profile)))
    with pytest.raises(UntrustedConfigurationError):
        build_services(store)


def test_the_timeline_material_is_checked_when_it_is_loaded(tmp_path: Path) -> None:
    assets = write_assets(tmp_path / "assets")
    TimelineAssets.load(assets)
    write(tmp_path / "assets" / "reader_config.bin", {"parent_observer": "subprocess:run"})
    with pytest.raises(UntrustedConfigurationError):
        TimelineAssets.load(assets)
