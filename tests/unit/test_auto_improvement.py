import csv
import json
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path

import pytest

from valorant_ai_coach.learning import tunable
from valorant_ai_coach.learning.auto import (
    CycleContext,
    CycleError,
    Fitted,
    Item,
    Task,
    items_from_view,
    run_cycle,
    write_active,
)
from valorant_ai_coach.learning.model_registry import GatePolicy, ModelRegistry
from valorant_ai_coach.learning.temporal_tuning import (
    TemporalThresholdTask,
    read_labels,
    summarise,
    tally,
)
from valorant_ai_coach.temporal import evidence_continuity, game, visual_state


def _row(rid: str, split: str, catalog_split: str = "DEVELOPMENT", match: str | None = None):
    return {"source_id": rid, "physical_match_id": match or f"m-{rid}", "split": split,
            "catalog_split": catalog_split}


def test_view_skips_final_holdout_and_refuses_split_leaks() -> None:
    items = items_from_view([_row("a", "TRAIN"), _row("b", "VALIDATION", "QUALIFICATION"),
                             _row("c", "TRAIN", "FINAL_HOLDOUT")])
    assert [i.source_id for i in items] == ["a", "b"]
    with pytest.raises(CycleError):
        items_from_view([_row("a", "TRAIN", match="m"), _row("b", "VALIDATION", match="m")])
    with pytest.raises(CycleError):
        items_from_view([_row("a", "FROZEN")])
    with pytest.raises(CycleError, match="FINAL_HOLDOUT"):
        run_cycle(CycleContext(Path("/nonexistent")), [],
                  [Item("x", "m", "TRAIN", "FINAL_HOLDOUT")])


class ThresholdTask(Task):
    """Learns a cut on numbers: x >= cut is positive. Data per recording are pairs."""

    name = "toy"
    title = "テスト用"
    policy = GatePolicy(metric="validation_accuracy", min_improvement=0.005, guard_metrics=())

    def __init__(self, data: dict[str, list[tuple[float, bool]]]) -> None:
        self.data = data
        self.fits = 0

    def missing(self, item: Item) -> str | None:
        return None if item.source_id in self.data else "入力がない"

    def fit(self, train: Sequence[Item]) -> Fitted:
        self.fits += 1
        points = [p for i in train for p in self.data[i.source_id]]
        best = max(sorted({x for x, _ in points}),
                   key=lambda c: sum((x >= c) == y for x, y in points))
        return Fitted("cut", {"n": len(points)}, {"cut": best})

    def evaluate(self, fitted: Fitted, items: Sequence[Item]) -> dict[str, float]:
        cut = fitted.document["cut"]
        points = [p for i in items for p in self.data[i.source_id]]
        ok = sum((x >= cut) == y for x, y in points)
        return {"accuracy": ok / len(points), "abstain_rate": 0.0}


def _items(*specs: tuple[str, str]) -> list[Item]:
    return [Item(rid, f"m-{rid}", split, order=n) for n, (rid, split) in enumerate(specs)]


def test_cycle_adopts_only_what_validation_supports(tmp_path: Path) -> None:
    truth = 5.0
    good = [(float(x), x >= truth) for x in range(10)]
    noisy = [(1.0, True), (2.0, True), (3.0, True), (9.0, True)]
    task = ThresholdTask({"t1": noisy, "v1": good, "d1": good})
    context = CycleContext(tmp_path, curve_sizes=(1, 2))
    items = _items(("t1", "TRAIN"), ("v1", "VALIDATION"), ("d1", "DEV_COMPARISON"),
                   ("t9", "TRAIN"))
    first = run_cycle(context, [task], items)["tasks"][0]
    assert first["status"] == "adopted"  # nothing active yet
    assert first["pending"] == [{"source_id": "t9", "split": "TRAIN", "reason": "入力がない"}]
    assert "dev_comparison_accuracy" in first["candidate_metrics"]
    weak_accuracy = first["candidate_metrics"]["validation_accuracy"]

    # A new development recording with clean data: the refit is better on VALIDATION.
    task.data["t2"] = good
    items += _items(("t2", "TRAIN"))
    second = run_cycle(context, [task], items)["tasks"][0]
    assert second["status"] == "adopted"
    assert second["candidate_metrics"]["validation_accuracy"] > weak_accuracy
    assert second["active_metrics_now"]["validation_accuracy"] == weak_accuracy
    assert [row["train_matches"] for row in second["curve"]] == [1, 2]

    # Nothing new: the same candidate is not decided again.
    third = run_cycle(context, [task], items)["tasks"][0]
    assert third["status"] == "unchanged"

    # A misleading recording makes the refit worse: the ACTIVE version stays.
    task.data["t3"] = [(0.0, True)] * 40
    items += _items(("t3", "TRAIN"))
    fourth = run_cycle(context, [task], items)["tasks"][0]
    assert fourth["status"] == "rejected"
    assert fourth["active_after"] == second["candidate"]
    active = json.loads((tmp_path / "active" / "toy.json").read_text(encoding="utf-8"))
    assert active["version_id"] == second["candidate"]

    markdown = (tmp_path / "reports" / "auto_cycle_latest.md").read_text(encoding="utf-8")
    assert "据え置き" in markdown and "FINAL_HOLDOUT は読んでいません" in markdown

    models = ModelRegistry(tmp_path / "models")
    assert models.rollback("toy") == first["candidate"]


def test_cycle_waits_without_validation_and_isolates_failures(tmp_path: Path) -> None:
    class Broken(ThresholdTask):
        name = "broken"

        def fit(self, train):
            raise RuntimeError("boom")

    data = {"t1": [(1.0, True)], "v1": [(1.0, True)]}
    report = run_cycle(CycleContext(tmp_path),
                       [ThresholdTask(data), Broken(data)], _items(("t1", "TRAIN")))
    assert report["tasks"][0]["status"] == "waiting"
    report = run_cycle(CycleContext(tmp_path), [Broken(data), ThresholdTask(data)],
                       _items(("t1", "TRAIN"), ("v1", "VALIDATION")))
    assert report["tasks"][0]["status"] == "failed"
    assert report["tasks"][1]["status"] == "adopted"


def test_gate_compares_with_active_measured_on_the_same_recordings(tmp_path: Path) -> None:
    models = ModelRegistry(tmp_path)
    policy = GatePolicy()
    a = models.register("t", "f", {}, {"a": 1}, {"validation_accuracy": 0.9,
                                                  "validation_team_recall": 1.0}, "x",
                        document={"k": 1})
    models.decide(a.version_id, policy)
    assert models.load_document(a.version_id) == {"k": 1}
    b = models.register("t", "f", {}, {"a": 2}, {"validation_accuracy": 0.8,
                                                  "validation_team_recall": 1.0}, "y")
    stored = models.evaluate_gate(b.version_id, policy)
    fresh = models.evaluate_gate(b.version_id, policy, baseline_metrics={
        "validation_accuracy": 0.7, "validation_team_recall": 1.0})
    assert not stored["adopt"] and fresh["adopt"]


def test_declared_parameters_match_the_code_and_overlay_restores() -> None:
    space = tunable.ParameterSpace.load()
    assert space.defaults()["continuity.chain_miss"] == evidence_continuity.CHAIN_MISS
    with tunable.overlay(space, {"continuity.chain_miss": 5,
                                 "timeline.max_carry_seconds": "3",
                                 "visual_state.hp_min_confidence": 0.85}):
        assert evidence_continuity.CHAIN_MISS == 5
        assert Fraction(3) == game.DEFAULT_MAX_CARRY_SECONDS
        assert game.DevelopmentGameTimeline().max_carry == Fraction(3)
        assert visual_state.HP_MIN_CONFIDENCE == 0.85
    assert evidence_continuity.CHAIN_MISS == 3
    assert game.DevelopmentGameTimeline().max_carry == Fraction(2)
    with pytest.raises(ValueError, match="candidate"):
        space.normalise({"continuity.chain_miss": 99})
    with pytest.raises(ValueError, match="Unknown"):
        space.normalise({"nope": 1})


def test_declaration_refuses_a_moved_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(evidence_continuity, "CHAIN_MISS", 4)
    with pytest.raises(ValueError, match="the code holds 4"):
        tunable.ParameterSpace.load()
    doc = json.loads(tunable.DEFAULT_PATH.read_text(encoding="utf-8"))
    doc["parameters"][0]["candidates"] = ["9"]
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="default must be one of"):
        tunable.ParameterSpace.load(bad, check_code=False)


def _write_states(path: Path, rounds: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        w = csv.DictWriter(handle, fieldnames=["round_state", "life_state", "camera_state"])
        w.writeheader()
        for value in rounds:
            w.writerow({"round_state": json.dumps({"value": value}),
                        "life_state": json.dumps({"value": "ALIVE"}),
                        "camera_state": json.dumps({"value": "UNKNOWN"})})


def test_tally_follows_the_scoring_protocol() -> None:
    states = [{"round": "ACTIVE", "life": "ALIVE", "camera": "UNKNOWN"},
              {"round": "BUY", "life": "ALIVE", "camera": "SELF"}]
    labels = {0: {"round": "ACTIVE", "life": "DEAD", "camera": "SELF"},
              1: {"round": "OUT_OF_ROUND", "life": "UNSURE", "camera": "NA"}}
    t = tally(states, labels)
    assert t["round"] == {"correct": 1, "wrong": 1, "abstain": 0, "transition": 0}
    assert t["life"] == {"correct": 0, "wrong": 1, "abstain": 0, "transition": 0}
    assert t["camera"] == {"correct": 0, "wrong": 1, "abstain": 1, "transition": 0}
    s = summarise([t])
    assert s["objective"] == 1 - 2 * 3
    assert s["neg_error_rate"] == -s["error_rate"]


def test_threshold_search_fits_on_train_and_caches_exports(tmp_path: Path) -> None:
    labels = tmp_path / "labels.csv"
    with labels.open("w", encoding="utf-8", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["recording_id", "second", "round", "life", "camera", "label_source",
                    "status"])
        for rid in ("t1", "v1"):
            for second in range(6):
                w.writerow([rid, second, "ACTIVE", "ALIVE", "", "claude_visual",
                            "provisional"])
    calls: list[tuple[str, int]] = []

    def runner(rid: str, output: Path) -> Path:
        # A larger bridge (CHAIN_MISS) fills more seconds; 5 fills all six.
        miss = evidence_continuity.CHAIN_MISS
        calls.append((rid, miss))
        path = output / "timeline_1s_PRIVATE.csv"
        _write_states(path, ["ACTIVE"] * (miss + 1) + ["UNKNOWN"] * (5 - miss))
        return path

    space = tunable.ParameterSpace.load()
    task = TemporalThresholdTask(labels=labels, runner=runner, ready=lambda rid: True,
                                 cache=tmp_path / "cache", space=space)
    assert read_labels(labels)["t1"][0] == {"round": "ACTIVE", "life": "ALIVE"}
    assert task.missing(Item("x", "m", "TRAIN")).startswith("正解ラベルがない")
    train = [Item("t1", "m1", "TRAIN")]
    fitted = task.fit(train)
    assert fitted.document["values"]["continuity.chain_miss"] == 5
    assert fitted.document["changed_from_code"] == {"continuity.chain_miss": 5}
    assert {rid for rid, _ in calls} == {"t1"}  # VALIDATION is never read by fit
    before = len(calls)
    task.fit(train)
    assert len(calls) == before  # every export is cached
    base = task.baseline()
    assert base is not None
    val = [Item("v1", "m2", "VALIDATION")]
    assert task.evaluate(fitted, val)["accuracy"] > task.evaluate(base, val)["accuracy"]
    assert evidence_continuity.CHAIN_MISS == 3


def test_cli_plan_lists_missing_inputs_per_task(tmp_path: Path, monkeypatch, capsys) -> None:
    from scripts.learning import auto_cycle
    from valorant_ai_coach.recordings import catalog as catalog_module

    class FakeCatalog:
        def __init__(self, root, path_map=None):
            self.root = root

        def learning_view(self, include_authorised_exposed=False):
            assert include_authorised_exposed
            return [_row("r1", "TRAIN"), _row("r2", "VALIDATION"),
                    _row("r3", "TRAIN", "FINAL_HOLDOUT")]

    monkeypatch.setattr(catalog_module, "RecordingCatalog", FakeCatalog)
    tones, context, trajectories = (tmp_path / n for n in ("tones", "rc", "traj"))
    for folder in (tones, trajectories, context / "r1"):
        folder.mkdir(parents=True)
    (tones / "r1.npz").write_bytes(b"")
    (trajectories / "r1.trajectory.json").write_text("{}", encoding="utf-8")
    (context / "r1" / "round_context_PRIVATE.csv").write_text("", encoding="utf-8")
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "catalog": str(tmp_path / "catalog"), "workspace": str(tmp_path / "ws"),
        "tasks": {"spike_site_audio": {"tones": str(tones), "round_context": str(context),
                                       "trajectories": str(trajectories)}}}),
        encoding="utf-8")
    assert auto_cycle.main(["--config", str(config), "--plan"]) == 0
    plan = json.loads(capsys.readouterr().out)["spike_site_audio"]
    assert plan["ready"] == {"TRAIN": 1, "VALIDATION": 0, "DEV_COMPARISON": 0}
    assert [m["source_id"] for m in plan["missing"]] == ["r2"]
    assert "音の特徴" in plan["missing"][0]["missing"]


def test_spike_site_task_scores_against_minimap_sites(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from scripts.learning import task_spike_site_audio as module

    rounds = [{"plant_site_reason": "gold_icon", "plant_site": "A", "answer": "A"},
              {"plant_site_reason": "defender_marker", "plant_site": "B", "answer": "A"},
              {"plant_site_reason": "gold_icon", "plant_site": "B", "answer": "UNKNOWN"},
              {"plant_site_reason": "audio_beeps", "plant_site": "B", "answer": "B"}]

    class Model:
        def classify(self, obs, extra):
            return SimpleNamespace(site=obs)

    monkeypatch.setattr(module.SiteAudioModel, "from_json", staticmethod(lambda doc: Model()))
    monkeypatch.setattr(module.sa, "round_train", lambda rec, r: None)
    monkeypatch.setattr(module.sa, "round_observations", lambda rec, r, t, c: (r["answer"], ""))
    monkeypatch.setattr(module.sa, "round_direction", lambda rec, r, t, c: [])
    task = module.SpikeSiteAudioTask(tones=tmp_path, round_context=tmp_path,
                                     trajectories=tmp_path)
    task._recordings["r"] = SimpleNamespace(rounds=rounds)
    m = task.evaluate(Fitted("x", {}, {}), [Item("r", "m", "VALIDATION")])
    assert m["known_site_rounds"] == 3
    assert m["accuracy"] == pytest.approx(1 / 3)
    assert m["precision"] == pytest.approx(1 / 2)
    assert m["abstain_rate"] == pytest.approx(1 / 3)
    assert task.missing(Item("r", "m", "TRAIN")).endswith("がまだない")


def test_export_cli_applies_a_tuned_set_only_inside_the_run(tmp_path: Path, monkeypatch) -> None:
    from valorant_ai_coach.temporal import application

    seen = []

    def export(**kwargs):
        seen.append(evidence_continuity.CHAIN_MISS)
        kwargs["output"].mkdir()
        return {"version": "v"}

    monkeypatch.setattr(application, "export_application", export)
    tuned = tmp_path / "temporal_thresholds.json"
    tuned.write_text(json.dumps({"schema": "tuned_parameter_set_v1",
                                 "values": {"continuity.chain_miss": 4}}), encoding="utf-8")
    base = ["prog", "export", "--timeline", "t", "--receipt", "r", "--policy", "p"]
    monkeypatch.setattr("sys.argv", [*base, "--output", str(tmp_path / "a"),
                                     "--tuned-parameters", str(tuned)])
    application.main()
    monkeypatch.setattr("sys.argv", [*base, "--output", str(tmp_path / "b")])
    application.main()
    assert seen == [4, 3]
    assert (tmp_path / "a" / "tuned_parameters_PRIVATE.json").exists()


def test_a_version_fitted_on_held_out_recordings_is_not_a_baseline(tmp_path: Path) -> None:
    good = [(float(x), x >= 5) for x in range(10)]

    class WithBaseline(ThresholdTask):
        def __init__(self, data, trained_on):
            super().__init__(data)
            self.base_trained_on = trained_on

        def baseline(self):
            return Fitted("cut", {}, {"cut": 5.0, "trained_on": self.base_trained_on})

    items = _items(("t1", "TRAIN"), ("v1", "VALIDATION"))
    data = {"t1": [(1.0, True), (2.0, True)], "v1": good}
    leaked = run_cycle(CycleContext(tmp_path / "a"), [WithBaseline(data, ["t1", "v1"])],
                       items)["tasks"][0]
    assert "baseline" not in leaked and "学習済み" in leaked["baseline_skipped"]
    assert leaked["status"] == "adopted"
    clean = run_cycle(CycleContext(tmp_path / "b"), [WithBaseline(data, ["t1"])],
                      items)["tasks"][0]
    assert clean["baseline"] and clean["status"] == "rejected"

    # An ACTIVE version registered earlier from held-out data is retired, not compared.
    context = CycleContext(tmp_path / "c")
    models = context.models
    old = models.register("toy", "cut", {}, {"trained_on": ["v1"]},
                          {"validation_accuracy": 1.0}, "old", document={"cut": 5.0})
    models.decide(old.version_id, GatePolicy(guard_metrics=()))
    report = run_cycle(context, [ThresholdTask(data)], items)["tasks"][0]
    assert "active_retired" in report and report["status"] == "adopted"
    assert ModelRegistry(tmp_path / "c" / "models").versions[old.version_id].status == "RETIRED"


def test_cache_keeps_only_the_three_states(tmp_path: Path) -> None:
    from valorant_ai_coach.learning.temporal_tuning import read_states, write_slim

    full = tmp_path / "timeline_1s_PRIVATE.csv"
    _write_states(full, ["ACTIVE", "BUY"])
    slim = tmp_path / "states.csv"
    write_slim(full, slim)
    assert read_states(slim) == read_states(full)
    assert slim.read_text(encoding="utf-8").splitlines()[0] == "round,life,camera"


def test_a_rejection_against_a_retired_version_is_decided_again(tmp_path: Path) -> None:
    good = [(float(x), x >= 5) for x in range(10)]
    data = {"t1": [(1.0, True), (2.0, True)], "v1": good}
    items = _items(("t1", "TRAIN"), ("v1", "VALIDATION"))
    context = CycleContext(tmp_path)
    models = context.models
    old = models.register("toy", "cut", {}, {}, {"validation_accuracy": 1.0}, "old",
                          document={"cut": 5.0})
    models.decide(old.version_id, GatePolicy(guard_metrics=()))
    first = run_cycle(context, [ThresholdTask(data)], items)["tasks"][0]
    assert first["status"] == "rejected"
    # The old version turns out to be fitted on held-out recordings and is retired.
    ModelRegistry(tmp_path / "models").retire(old.version_id, "leaked")
    second = run_cycle(context, [ThresholdTask(data)], items)["tasks"][0]
    assert second["candidate"] == first["candidate"]
    assert second["status"] == "adopted"
    assert second["active_after"] == first["candidate"]


def test_a_rejection_is_decided_again_when_validation_grows(tmp_path: Path) -> None:
    data = {"t1": [(1.0, False), (2.0, False), (6.0, True), (7.0, True)],
            "v1": [(7.0, True)], "v2": [(1.0, False), (2.0, False)]}
    context = CycleContext(tmp_path)
    models = context.models
    old = models.register("toy", "cut", {}, {}, {"validation_accuracy": 0.0}, "old",
                          document={"cut": 1.0})
    models.decide(old.version_id, GatePolicy(guard_metrics=()))
    task = ThresholdTask(data)
    items = _items(("t1", "TRAIN"), ("v1", "VALIDATION"))
    first = run_cycle(context, [task], items)["tasks"][0]
    assert first["status"] == "rejected"  # cut 6 vs cut 1: both right on v1
    items += _items(("v2", "VALIDATION"))
    second = run_cycle(context, [task], items)["tasks"][0]
    assert second["candidate"] == first["candidate"]
    assert second["status"] == "adopted"
    assert ModelRegistry(tmp_path / "models").versions[first["candidate"]].metrics[
        "validation_accuracy"] == second["candidate_metrics"]["validation_accuracy"]


def test_exports_run_side_by_side_and_digests_are_remembered(tmp_path: Path) -> None:
    from valorant_ai_coach.learning import temporal_tuning as tt
    from valorant_ai_coach.temporal import application

    video = tmp_path / "video"
    video.write_bytes(b"x" * 10)
    calls = []
    original = application.file_sha
    try:
        application.file_sha = lambda path: calls.append(path) or "d"
        with tt._remembered_digests():
            assert application.file_sha(video) == application.file_sha(video) == "d"
        assert len(calls) == 1
        video.write_bytes(b"y" * 11)
        with tt._remembered_digests():
            application.file_sha(video)
        assert len(calls) == 2
    finally:
        application.file_sha = original

    labels = tmp_path / "labels.csv"
    labels.write_text("recording_id,second,round\na,0,ACTIVE\nb,0,ACTIVE\n", encoding="utf-8")
    task = TemporalThresholdTask(labels=labels, runner=_ParallelRunner(), ready=lambda r: True,
                                 cache=tmp_path / "cache", workers=2)
    items = [Item("a", "m1", "TRAIN"), Item("b", "m2", "TRAIN")]
    assert task.measure({}, items)["round_accuracy"] == 1.0
    assert task._pool is not None
    task._pool.shutdown()


class _ParallelRunner:
    """Picklable fake export for the process pool."""

    def __call__(self, rid: str, output: Path) -> Path:
        path = output / "timeline_1s_PRIVATE.csv"
        _write_states(path, ["ACTIVE"])
        return path


def test_cli_apply_uses_the_adopted_audio_version_on_development_recordings(
        tmp_path: Path, monkeypatch, capsys) -> None:
    from types import SimpleNamespace

    from scripts.audio import spike_audio as sa
    from scripts.learning import auto_cycle
    from valorant_ai_coach.audio.spike_site import SiteAudioModel, SiteObservation
    from valorant_ai_coach.facts.spike_plant_promotion import load_plant_rows
    from valorant_ai_coach.recordings import catalog as catalog_module

    rows = [_row("t1", "TRAIN"), _row("v1", "VALIDATION"), _row("q1", "TRAIN", "QUALIFICATION"),
            _row("late", "TRAIN"), _row("sealed", "TRAIN", "FINAL_HOLDOUT")]
    monkeypatch.setattr(catalog_module, "RecordingCatalog", lambda root, path_map=None: (
        SimpleNamespace(learning_view=lambda include_authorised_exposed: rows)))
    folders = {n: tmp_path / n for n in ("tones", "round_context", "trajectories")}
    for rid in ("t1", "v1", "q1", "sealed"):
        for path in (folders["tones"] / f"{rid}.npz",
                     folders["trajectories"] / f"{rid}.trajectory.json",
                     folders["round_context"] / rid / "round_context_PRIVATE.csv"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")

    opened = []

    def load(rid, split, args):
        opened.append(rid)
        return SimpleNamespace(
            rid=rid, split=split, geo=SimpleNamespace(map_name="Ascent"),
            rounds=[{"round_index": "1", "side": "defense", "plant_after_sec": "99",
                     "plant_by_sec": "100", "plant_site": "UNKNOWN", "plant_site_reason": "none"}])

    near_a = [SiteObservation(float(i), True, -1.0, {"A": 10.0, "B": 90.0}) for i in range(8)]
    monkeypatch.setattr(sa, "load_recording", load)
    monkeypatch.setattr(sa, "round_train", lambda rec, r: None)
    monkeypatch.setattr(sa, "round_observations", lambda *a: (near_a, "top_bar"))
    monkeypatch.setattr(sa, "round_direction", lambda *a: [])
    monkeypatch.setattr(sa, "_spectated_seconds", lambda *a: 0)

    workspace = tmp_path / "ws"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "catalog": "c", "workspace": str(workspace),
        "tasks": {"spike_site_audio": {k: str(v) for k, v in folders.items()}}}),
        encoding="utf-8")
    base = ["--config", str(config)]
    apply = [*base, "--apply", "spike_site_audio", "--out"]
    with pytest.raises(CycleError, match="採用中の版がありません"):
        auto_cycle.main([*apply, str(tmp_path / "none")])
    with pytest.raises(SystemExit):
        auto_cycle.main([*base, "--apply", "spike_site_audio"])

    models = ModelRegistry(workspace / "models")
    policy = GatePolicy(guard_metrics=())
    loud_near = [(d, 0.0) for d in range(30)] + [(d, -18.0) for d in range(30, 120)]
    versions = []
    for n, margin in enumerate((None, 1.0)):  # the first version abstains, the second decides
        doc = SiteAudioModel.fit(loud_near, min_margin=margin, trained_on=["t1"]).to_json()
        version = models.register("spike_site_audio", "loudness_table", {}, {"n": n},
                                  {"validation_accuracy": 0.5 + n / 10}, "x", document=doc)
        assert models.decide(version.version_id, policy)["adopt"]
        versions.append(version.version_id)

    out = tmp_path / "out"
    assert auto_cycle.main([*apply, str(out)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["version_id"] == versions[1] and report["recordings"] == 3
    assert report["formal_outputs"] == 0 and report["qualified"] is False
    assert [p["source_id"] for p in report["pending"]] == ["late"]
    assert sorted(opened) == ["q1", "t1", "v1"]  # never the sealed recording
    table = out / "spike_audio_rounds_PRIVATE.csv"
    with table.open(encoding="utf-8", newline="") as handle:
        written = {r["source_id"]: r for r in csv.DictReader(handle)}
    assert {r["audio_site"] for r in written.values()} == {"A"}
    assert {r["audio_model"] for r in written.values()} == {versions[1]}
    assert written["t1"]["qualification"] == "development_only"
    assert written["v1"]["qualification"] == "development_only_held_out"
    assert load_plant_rows(table, "v1")[0].audio_model == versions[1]
    summary = json.loads((out / "spike_audio_summary_PRIVATE.json").read_text(encoding="utf-8"))
    assert summary["audio_model"] == versions[1]

    # A rollback reaches the copy in active/ and the next run.
    assert auto_cycle.main([*base, "--rollback", "spike_site_audio"]) == 0
    active = json.loads((workspace / "active" / "spike_site_audio.json")
                        .read_text(encoding="utf-8"))
    assert active["version_id"] == versions[0]
    capsys.readouterr()
    assert auto_cycle.main([*apply, str(tmp_path / "back")]) == 0
    assert json.loads(capsys.readouterr().out)["version_id"] == versions[0]


def test_the_active_copy_goes_away_with_the_version(tmp_path: Path) -> None:
    models = ModelRegistry(tmp_path / "models")
    version = models.register("toy", "f", {}, {}, {}, "x", document={"cut": 1})
    models.decide(version.version_id, GatePolicy(guard_metrics=()))
    path = write_active(tmp_path, "toy", models)
    assert path is not None and path.exists()
    models.retire(version.version_id, "fitted on held-out recordings")
    assert write_active(tmp_path, "toy", models) is None
    assert not path.exists()
    with pytest.raises(CycleError):
        ThresholdTask({}).apply(Fitted("f", {}, {}), "v", [], tmp_path)


def test_export_scratch_is_removed_even_when_the_export_fails(tmp_path: Path,
                                                               monkeypatch) -> None:
    import gzip
    import signal

    from valorant_ai_coach.learning import temporal_tuning
    from valorant_ai_coach.temporal import application

    acquisition = tmp_path / "runs" / "rec_a" / "acquisition"
    acquisition.mkdir(parents=True)
    with gzip.open(acquisition / "timeline_PRIVATE.json.gz", mode="wb") as handle:
        handle.write(b"{}")
    (acquisition / "completion_PRIVATE.json").write_text("{}", encoding="utf-8")
    output = tmp_path / "cache" / "rec_a" / "key.work"
    scratch = output.with_name("key.work.tmp")
    scratch.mkdir(parents=True)
    (scratch / "left_by_a_stopped_worker").write_text("x", encoding="utf-8")
    seen: list[Path] = []

    def failing_export(**arguments):
        seen.append(arguments["timeline_path"])
        assert scratch.is_dir()
        assert not (scratch / "left_by_a_stopped_worker").exists()
        raise RuntimeError("stopped")

    monkeypatch.setattr(application, "export_application", failing_export)
    runner = temporal_tuning.ExportRunner(tmp_path / "runs", tmp_path / "policy.json")
    with pytest.raises(RuntimeError):
        runner("rec_a", output)
    assert seen == [scratch / "timeline_PRIVATE.json"]
    assert not scratch.exists()

    previous = signal.getsignal(signal.SIGTERM)
    try:
        temporal_tuning._exit_on_terminate()
        with pytest.raises(SystemExit):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_cached_exports_follow_the_export_code(tmp_path: Path, monkeypatch) -> None:
    from valorant_ai_coach.learning import temporal_tuning

    runner = temporal_tuning.ExportRunner(tmp_path / "runs", tmp_path / "policy.json")
    (tmp_path / "runs" / "rec_a").mkdir(parents=True)
    first = runner.cache_key("rec_a")
    assert first
    assert temporal_tuning.export_code_digest() == temporal_tuning.export_code_digest()

    monkeypatch.setattr(temporal_tuning, "export_code_digest", lambda: "changed code")
    assert runner.cache_key("rec_a") != first
    changed = runner.cache_key("rec_a")
    (tmp_path / "runs" / "rec_a" / temporal_tuning.SUPPLEMENTS[1]).write_text(
        "{}", encoding="utf-8")
    assert runner.cache_key("rec_a") != changed


def test_a_wrong_second_the_next_second_gets_right_is_a_phase_change() -> None:
    from valorant_ai_coach.learning.auto import render_markdown

    states = [{"round": "BUY", "life": "DEAD", "camera": "SPECTATOR"},
              {"round": "ACTIVE", "life": "DEAD", "camera": "SELF"},
              {"round": "ACTIVE", "life": "ALIVE", "camera": "SELF"}]
    labels = {0: {"round": "ACTIVE", "life": "ALIVE", "camera": "SELF"},
              1: {"round": "ACTIVE", "life": "ALIVE", "camera": "SELF"},
              2: {"round": "BUY", "life": "ALIVE", "camera": "SELF"}}
    t = tally(states, labels)
    # Round: second 0 is half a second late (second 1 is ACTIVE); second 2 is not.
    assert t["round"] == {"correct": 1, "wrong": 2, "abstain": 0, "transition": 1}
    # Life: second 0 is followed by another wrong second, second 1 by the right one.
    assert t["life"] == {"correct": 1, "wrong": 2, "abstain": 0, "transition": 1}
    assert t["camera"]["transition"] == 1
    s = summarise([t])
    assert s["round_transition_error_rate"] == 1 / 3
    assert 0 < s["transition_error_rate"] < s["error_rate"]
    # The objective still counts every wrong second: (1 - 2*2) + (1 - 2*2) + (2 - 2*1).
    assert s["objective"] == -6

    report = {"started_at": "now",
              "recordings": {"TRAIN": 1, "VALIDATION": 1, "DEV_COMPARISON": 1},
              "tasks": [{"task": "temporal_thresholds", "status": "rejected",
                         "candidate_metrics": {
                             "validation_error_rate": 0.016,
                             "validation_transition_error_rate": 0.014}}]}
    text = render_markdown(report)
    assert "切り替わりの0.5秒の差" in text
    assert "| VALIDATION | 1.60% | 1.40% | 0.20% |" in text
