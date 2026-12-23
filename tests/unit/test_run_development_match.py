"""One command from a DEVELOPMENT recording to a stored evaluation (decoding replaced)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.e2e import run_development_match as runner
from tests.unit.test_timeline_formal_promotion import two_rounds
from valorant_ai_coach.application.match_aggregation_service import aggregate_saved_match
from valorant_ai_coach.recordings import LeakageError, RecordingCatalog
from valorant_ai_coach.storage import SQLiteRepository
from valorant_ai_coach.temporal import (
    application,
    camera_panel,
    decimal_timer,
    match,
    screen_cues,
    spike_icon,
)
from valorant_ai_coach.temporal import independent_evaluation as ie


@pytest.fixture()
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    catalog = RecordingCatalog.create(tmp_path / "private" / "catalog", seed="fixed-seed")
    ids = {}
    for split in ("DEVELOPMENT", "QUALIFICATION"):
        video = tmp_path / "videos" / f"{split}.mp4"
        video.parent.mkdir(exist_ok=True)
        video.write_bytes(split.encode("ascii") * 20)
        ids[split] = catalog.register(
            video, physical_match_id=f"m_{split}", split=split).recording_id
    refs = {}
    for name in ie.REFERENCE_NAMES:
        refs[name] = tmp_path / f"{name}.png"
        refs[name].write_bytes(name.encode("ascii"))
    reader = tmp_path / "screen.json"
    reader.write_bytes(b"{}")
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "digits.bin").write_bytes(b"digits")
    source_sha = catalog.state.recordings[ids["DEVELOPMENT"]].source_sha256
    calls: list[str] = []
    fail: set[str] = set()

    def called(name: str) -> None:
        calls.append(name)
        if name in fail:
            raise RuntimeError(f"interrupted in {name}")

    def fake_run_match(**kwargs):
        called("acquisition")
        assert kwargs["admission_purpose"] == "development_analysis"
        kwargs["output"].mkdir()
        for name in ("completion_PRIVATE.json", "timeline_PRIVATE.json"):
            (kwargs["output"] / name).write_text("{}", encoding="utf-8")

    def supplement(name: str):
        def main(argv: list[str]) -> int:
            called(name)
            Path(argv[argv.index("--output") + 1]).write_text("{}", encoding="utf-8")
            return 0
        return main

    def fake_export(**kwargs):
        called("export")
        bundle = two_rounds()
        bundle["source"]["source_sha256"] = source_sha
        kwargs["output"].mkdir()
        (kwargs["output"] / "timeline_PRIVATE.json").write_text(
            json.dumps(bundle), encoding="utf-8")
        return {"output_sha256s": {}}

    def fake_features(video, video_id, sha, out, readers, budget):
        called("second_features")
        rows = [{"sample": {"source_sha256": sha, "acquired_frame_sha256": f"{s:064x}"},
                 "sec": s + 0.4, "alive": [5, 5], "score": [None, None], "timer": None,
                 "planted": False, "hud": {"present": True, "agent": "Sova", "agent_score": 0.9,
                                           "charges": [1.0, 1.0, 0.0, 0.0]},
                 "feed": [], "spike_score": 0.0, "spike_carried": False,
                 "magazine": None, "reserve": None, "motion": []} for s in range(140)]
        (out / f"{video_id}.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return {"video_id": video_id, "finished": True}

    monkeypatch.setattr(match, "run_match", fake_run_match)
    monkeypatch.setattr(camera_panel, "main", supplement("camera_panel"))
    monkeypatch.setattr(spike_icon, "main", supplement("spike_icon"))
    monkeypatch.setattr(decimal_timer, "main", supplement("decimal_timer"))
    monkeypatch.setattr(application, "export_application", fake_export)
    monkeypatch.setattr(ie, "COMPACT_MIN_BYTES", 10)
    monkeypatch.setattr(screen_cues, "ScreenCueObserver",
                        lambda config: SimpleNamespace(fingerprint="reader"))
    monkeypatch.setattr(runner, "_load_features_module", lambda: SimpleNamespace(
        Readers=lambda cache: object(), run=fake_features))

    def run(split: str = "DEVELOPMENT", **overrides):
        return runner.run_development_match(**{
            "catalog_root": catalog.root, "recording_id": ids[split],
            "reader_config": reader, "references": refs, "knowledge_cache": cache,
            "database": tmp_path / "data" / "app.db", "output": tmp_path / "run",
            "minimum_free_bytes": 0, **overrides,
        })

    return SimpleNamespace(run=run, catalog=catalog, ids=ids, calls=calls, fail=fail,
                           reader=reader, tmp_path=tmp_path)


def test_one_command_stores_a_development_match_the_app_can_read(setup):
    head = setup.catalog.head_anchor()
    receipt = setup.run()
    assert [row["step"] for row in receipt["steps"]] == [
        "acquisition", "camera_panel", "spike_icon", "decimal_timer", "export", "compact",
        "second_features", "evaluation"]
    assert {row["status"] for row in receipt["steps"]} == {"done"}
    assert receipt["rounds_confirmed"] == 2 and receipt["consistency_problems"] == 0
    assert receipt["rules_ready_for_api"]
    # Without the AI, only the rule engine may decide; the mock never does.
    assert receipt["evaluation_counts"]["good"] == receipt["evaluation_counts"]["improve"] == 0
    repository = SQLiteRepository(setup.tmp_path / "data" / "app.db")
    assert receipt["match_id"] == f"DEV-{setup.ids['DEVELOPMENT']}"
    stored = repository.get_match(receipt["match_id"])
    assert stored["status"] == "completed"
    assert stored["metadata"]["duration_sec"] == 140.0  # shown in the history list
    assert len(aggregate_saved_match(repository, receipt["match_id"])["rounds"]) == 2
    # Large JSON is kept compressed; the evaluation reads that copy.
    timeline = setup.tmp_path / "run" / "timeline_run" / "timeline"
    assert [path.name for path in timeline.iterdir()] == ["timeline_PRIVATE.json.gz"]
    assert RecordingCatalog(setup.catalog.root).head_anchor() == head  # catalog only read


def test_resume_continues_after_finished_steps_and_keeps_the_lost_time(setup):
    setup.fail.add("second_features")
    with pytest.raises(RuntimeError):
        setup.run()
    setup.fail.clear()
    with pytest.raises(ValueError, match="New private output"):
        setup.run()
    receipt = setup.run(resume=True)
    assert setup.calls.count("acquisition") == setup.calls.count("export") == 1
    assert [row["status"] for row in receipt["steps"]
            if row["step"] == "second_features"] == ["interrupted", "done"]
    assert setup.run(resume=True)["rounds_confirmed"] == 2  # a finished run can be stored again


def test_changed_inputs_are_not_resumed(setup):
    setup.run()
    setup.reader.write_bytes(b"{ }")
    with pytest.raises(ValueError, match="changed"):
        setup.run(resume=True)


def test_holdout_recordings_are_refused_before_anything_runs(setup):
    with pytest.raises(LeakageError):
        setup.run("QUALIFICATION")
    assert setup.calls == [] and not (setup.tmp_path / "run").exists()


def test_missing_disk_space_is_refused(setup):
    with pytest.raises(ValueError, match="disk"):
        setup.run(minimum_free_bytes=2**62)
    assert setup.calls == []


def test_a_reader_module_outside_the_repository_is_named_before_the_run(setup, monkeypatch):
    def missing(config):
        raise ModuleNotFoundError("No module named 'private_reader'", name="private_reader")

    monkeypatch.setattr(screen_cues, "ScreenCueObserver", missing)
    with pytest.raises(ValueError, match="private_reader.*PYTHONPATH"):
        setup.run()
    assert setup.calls == [] and not (setup.tmp_path / "run").exists()
