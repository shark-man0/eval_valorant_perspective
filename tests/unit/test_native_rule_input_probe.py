from __future__ import annotations

from types import SimpleNamespace

import pytest

from scripts.rules import probe_native_rule_inputs as probe


def index():
    return {"seconds": [{"timestamp": t, **{
        key: {"value": value, "status": "OBSERVED"}
        for key, value in (("camera_state", "SELF"), ("life_state", "ALIVE"),
                           ("round_state", "ACTIVE"))}} for t in range(3)]}


def test_both_bracketing_seconds_must_observe_all_three_states():
    data = index()
    assert probe.own_active(data, 0)
    data["seconds"][1]["camera_state"]["status"] = "INFERRED"
    assert not probe.own_active(data, 0)
    assert not probe.own_active(data, 1)
    assert not probe.own_active(data, 2)


def test_protected_source_is_refused_before_an_index_is_opened(tmp_path, monkeypatch):
    class Catalog:
        def __init__(self, path):
            self.state = SimpleNamespace(recordings={
                "protected": SimpleNamespace(split="QUALIFICATION")})

        def guard(self, recordings, purpose):
            assert recordings == ["protected"] and purpose == "development_analysis"

    monkeypatch.setattr(probe, "RecordingCatalog", Catalog)
    with pytest.raises(ValueError, match="DEVELOPMENT"):
        probe.probe(catalog_path=tmp_path, recording_id="protected",
                    index_path=tmp_path / "must-not-be-opened", start=0, seconds=1,
                    output=tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_evidence_must_use_a_new_directory_outside_git(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
    with pytest.raises(ValueError, match="outside Git"):
        probe.require_private_new_output(repo / "evidence")
    with pytest.raises(ValueError, match="new private"):
        probe.require_private_new_output(tmp_path)


@pytest.mark.parametrize("start,seconds", [(-1, 1), (True, 1), (1, 3), (1, True)])
def test_unbounded_or_ambiguous_time_requests_are_refused(tmp_path, start, seconds):
    with pytest.raises(ValueError, match="bounded"):
        probe.probe(catalog_path=tmp_path, recording_id="synthetic", index_path=tmp_path,
                    start=start, seconds=seconds, output=tmp_path / "out")
