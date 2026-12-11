"""Reproduction CLI checks for the development ally-entry reader.

The bundle built from the bundled example must validate against the
versioned schema and must keep qualified=false / formal_outputs=0.
"""
from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from valorant_ai_coach.ally_entry.cli import SCHEMA_RESOURCE, main
from valorant_ai_coach.resources import resource_path

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ally_entry"
EXAMPLE = FIXTURES / "observations_example.json"


def _build(tmp_path: Path) -> dict[str, object]:
    out = tmp_path / "bundle.json"
    rc = main(
        [
            "build-bundle",
            "--observations", str(EXAMPLE),
            "--site-zones", "zone_a_main",
            "--source-sha256", "dev-src",
            "--timeline-sha256", "dev-tl",
            "--map-id", "dev-map",
            "--reference-sha256", "dev-ref",
            "--decoder-fingerprint", "dev-dec",
            "--zone-version", "dev-z",
            "--zone-hash", "dev-zh",
            "--out", str(out),
        ]
    )
    assert rc == 0
    loaded: dict[str, object] = json.loads(out.read_text(encoding="utf-8"))
    return loaded


def test_example_bundle_validates_and_stays_unqualified(tmp_path: Path) -> None:
    bundle = _build(tmp_path)
    schema = json.loads(resource_path(SCHEMA_RESOURCE).read_text(encoding="utf-8"))
    jsonschema.validators.validator_for(schema)(schema).validate(bundle)
    assert bundle["qualified"] is False
    assert bundle["formal_outputs"] == 0
    assert bundle["counts"] == {"observations": 4, "entry_candidates": 1, "abstentions": 1}
    reasons = [a["reason_code"] for a in bundle["abstentions"]]  # type: ignore[union-attr,index]
    assert reasons == ["first_seen_inside_site"]


def test_print_schema_matches_versioned_file(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["print-schema"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == json.loads(resource_path(SCHEMA_RESOURCE).read_text(encoding="utf-8"))
