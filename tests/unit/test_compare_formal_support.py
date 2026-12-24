from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from scripts.map_canonical.compare_formal_support import compare


class Catalog:
    def __init__(self, split="DEVELOPMENT"):
        self.state = SimpleNamespace(recordings={"rec_a": SimpleNamespace(split=split)})
        self.purpose = None

    def guard(self, recordings, purpose):
        self.purpose = purpose


def _candidates(details, timeline="t"):
    positions = [{"eligible": True, "support_detail": d, "evidence_refs": [f"sample:{i}"]}
                 for i, d in enumerate(details)]
    refs = [p["evidence_refs"][0] for p in positions]
    return {"timeline_sha256": timeline, "positions": positions, "events": [
        {"type": "position_hold", "round_no": 1, "evidence_refs": refs},
        {"type": "site_arrival", "round_no": 1, "evidence_refs": refs}]}


def _write(tmp_path, old, new):
    (tmp_path / "old_rec_a.json").write_text(json.dumps(old), encoding="utf-8")
    (tmp_path / "new_rec_a.json").write_text(json.dumps(new), encoding="utf-8")
    return str(tmp_path / "old_{recording}.json"), str(tmp_path / "new_{recording}.json")


def test_one_uncorroborated_parent_keeps_the_event_out(tmp_path):
    before, after = _write(
        tmp_path, _candidates(["corroborated", "temporally_supported:map_library_rim"]),
        _candidates(["corroborated", "corroborated"]))
    catalog = Catalog()
    result = compare(catalog, ["rec_a"], before, after)
    assert catalog.purpose == "development_analysis"
    assert result["recordings_compared"] == 1 and result["missing"] == []
    assert result["before"] == {"eligible_positions": 2, "corroborated_positions": 1,
                                "holds": 0, "changes": 0, "rounds_with_event": 0}
    assert result["after"]["holds"] == 1 and result["after"]["rounds_with_event"] == 1


def test_evaluation_recordings_and_other_timelines_are_refused(tmp_path):
    before, after = _write(tmp_path, _candidates(["corroborated"]),
                           _candidates(["corroborated"], timeline="other"))
    with pytest.raises(ValueError, match="DEVELOPMENT"):
        compare(Catalog("QUALIFICATION"), ["rec_a"], before, after)
    with pytest.raises(ValueError, match="different timelines"):
        compare(Catalog(), ["rec_a"], before, after)
