# -*- mode: python ; coding: utf-8 -*-
import ast
import sys
from pathlib import Path

project = Path(SPECPATH)
sys.path.insert(0, str(project / "scripts" / "release"))
from third_party_notices import write_notices

datas = []


def add_file(relative: str, destination: str | None = None) -> None:
    source = project / relative
    if not source.is_file():
        raise FileNotFoundError(f"Required runtime resource is missing: {relative}")
    target = destination if destination is not None else Path(relative).parent.as_posix()
    datas.append((str(source), target if target != "." else "."))


def add_json_tree(relative: str, *, excluded_parts: set[str] | None = None) -> None:
    root = project / relative
    excluded = excluded_parts or set()
    for source in sorted(root.rglob("*.json")):
        rel = source.relative_to(project)
        if any(part in excluded for part in rel.parts):
            continue
        add_file(rel.as_posix())


for relative in (
    "config/ability_slot_contract_v1.json",
    "config/deterministic_rule_engine_v1.json",
    "config/event_source_contract_v1.json",
    "config/hud_layout_1080p_v3.json",
    "config/role_contract_v1.json",
    "config/rule_producer_status_v2.json",
    "config/rule_trigger_registry_v2.json",
    "config/timeline_promotion_v1.json",
    "config/valorant_evaluation_rules_v4.json",
    "config/weapon_visual_registry_contract_v1.json",
):
    add_file(relative)

# The running application reads its version from here (build_identity.py).
add_file("pyproject.toml")

add_json_tree("schemas")
add_json_tree("config/game_knowledge")
add_file("config/visual_v2/MANIFEST.json")
add_json_tree("config/visual_v2/config")
add_json_tree("config/visual_v2/schemas")
add_file("config/map_zone_v3/MANIFEST.json")
add_json_tree("config/map_zone_v3/config", excluded_parts={"fixtures"})
add_json_tree("config/map_zone_v3/schemas")
add_file("config/map_zone_v3/assets/summit_minimap_reference.png")

# The development Map worker uses the Python environment selected in the GUI.
# Ship its project sources, without bundling private weights or reference caches.
for directory in ("src/valorant_ai_coach", "scripts/map_learning", "scripts/diagnostics",
                  "scripts/temporal_gt", "scripts/e2e"):
    for source in sorted((project / directory).rglob("*.py")):
        relative = source.relative_to(project)
        add_file(relative.as_posix(), (Path("map_worker") / relative.parent).as_posix())

# Recognition fingerprints read their own code through __file__. PyInstaller points
# __file__ at this path but ships only bytecode, so put the sources there as well.
for source in sorted((project / "src" / "valorant_ai_coach").rglob("*.py")):
    relative = source.relative_to(project)
    add_file(relative.as_posix(), relative.relative_to("src").parent.as_posix())

# The worker's shared timeline imports this adapter transitively.
add_file("tests/e2e/trace_adapter.py", "map_worker/tests/e2e")
add_file("tests/fixtures/map_desktop_worker.py", "smoke")

# The packaged application needs exactly one built-in Mock HUD demonstration case.
# Source tests remain outside the artifact; only the runtime input is remapped here.
add_file(
    "tests/cases/TC-029/input.json",
    "runtime/mock_cases/TC-029",
)

# The timeline analysis names its screen readers in a private configuration, and those
# import ``scripts.diagnostics`` from the map_worker folder: the analysis sees neither.
def script_imports(directory: str) -> set[str]:
    names = set()
    for source in (project / directory).rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names.add(node.module)
    return {name for name in names if name.split(".")[0] not in {"scripts", "tests"}}


timeline_imports = sorted(
    {
        ".".join(source.relative_to(project / "src").with_suffix("").parts)
        for source in (project / "src/valorant_ai_coach/temporal").rglob("*.py")
        if source.name != "__init__.py"
    }
    | script_imports("scripts/diagnostics") | script_imports("scripts/temporal_gt")
)

a = Analysis(
    [str(project / "src" / "valorant_ai_coach" / "main.py")],
    pathex=[str(project / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=["keyring.backends.Windows", "keyring.backends.fail", *timeline_imports],
    hookspath=[],
    runtime_hooks=[],
    excludes=["mypy", "pytest", "_pytest", "ruff"],
    noarchive=False,
)
# PyInstaller adds this Qt plugin by itself. The application does not use it, and unlike the
# rest of Qt it is available only under the GPL or a commercial licence.
a.binaries = [entry for entry in a.binaries if "virtualkeyboard" not in entry[0].lower()]
a.datas = [entry for entry in a.datas if "virtualkeyboard" not in entry[0].lower()]
notices = write_notices(
    project / "build" / "THIRD-PARTY-NOTICES.txt",
    {Path(entry[0]).parts[0] for entry in a.binaries} | {entry[0] for entry in a.pure},
)
a.datas.append((notices.name, str(notices), "DATA"))
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="VALORANT-AI-Coach",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="VALORANT-AI-Coach",
)
