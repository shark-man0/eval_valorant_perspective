"""Run the supplied corpus checks, never treating the oracle as runtime output."""

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

from scripts.e2e.run_dataset_case import pack_identity

PROJECT = Path(__file__).resolve().parents[2]
BUNDLED = PROJECT / "ValorantData" / "valorant_e2e_validation_pack_v3"
PACK = Path(os.environ.get("VALORANT_E2E_PACK", BUNDLED))


def test_validation_corpus_and_production_leakage() -> None:
    """This checks the evaluator/fixtures, NOT real-video perception accuracy."""
    validator = PACK / "tests" / "validate_pack.py"
    result = subprocess.run(
        [sys.executable, str(validator), "--project-root", str(PROJECT / "src")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "e2e validation pack v3: OK" in result.stdout


def test_original_pack_archive_matches_the_registration(tmp_path: Path) -> None:
    """The runner accepts only the registered pack, so the shipped archive must stay it."""
    with zipfile.ZipFile(BUNDLED.with_suffix(".zip")) as archive:
        members = [name for name in archive.namelist() if name.endswith((".json", ".py"))]
        archive.extractall(tmp_path, members)
    original = tmp_path / BUNDLED.name
    manifest, pack_hash, assertions_hash = pack_identity(original)
    registered = json.loads(
        (PROJECT / "datasets/manifests/match_001.json").read_text(encoding="utf-8")
    )
    assert manifest["name"] == registered["validation_pack"]
    assert pack_hash == registered["validation_pack_sha256"]
    assert assertions_hash == registered["assertions_sha256"]

    # The expanded copy used by the repository tests has explicit-encoding edits in its
    # helper scripts. Everything that decides a verdict must still equal the original.
    # Text mode ignores the line endings a Windows checkout may use.
    decisive = [
        path.relative_to(original)
        for path in original.rglob("*")
        if path.suffix == ".json" or path.name in {"reference_evaluator.py", "build_assertions.py"}
    ]
    assert len(decisive) > 2
    for relative in decisive:
        assert (BUNDLED / relative).read_text(encoding="utf-8") == (
            original / relative
        ).read_text(encoding="utf-8"), relative.as_posix()


def test_production_has_no_validation_corpus_references() -> None:
    """Keep evaluation-only labels and time sidecars out of production modules."""
    forbidden = (
        "ground_truth",
        "expected_event",
        "frame_pts_sidecar",
        "e2e_assertions",
        "valorant_e2e_validation_pack",
        "reference timestamp",
    )
    hits = []
    for directory in ("src", "runtime", "app"):
        for path in (PROJECT / directory).rglob("*.py"):
            content = path.read_text(encoding="utf-8").casefold()
            hits.extend(f"{path.relative_to(PROJECT)}: {token}" for token in forbidden
                        if token in content)
    assert not hits, "Evaluation data leaked into production:\n" + "\n".join(hits)
