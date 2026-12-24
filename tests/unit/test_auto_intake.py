"""Automatic intake (stage 3): new development recordings get their inputs, then a cycle."""

from __future__ import annotations

import gzip
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from valorant_ai_coach.learning import intake

WRITE = ("import pathlib, sys\n"
         "for name in sys.argv[1:]:\n"
         "    p = pathlib.Path(name); p.parent.mkdir(parents=True, exist_ok=True)\n"
         "    p.write_text('x', encoding='utf-8')\n")


def _row(rid: str, split: str = "TRAIN", catalog_split: str = "DEVELOPMENT",
         order: int = 0, archive: str | None = "video.mp4") -> dict[str, Any]:
    return {"source_id": rid, "physical_match_id": f"m_{rid}", "split": split,
            "catalog_split": catalog_split, "archive": archive, "archive_sha256": "ab",
            "order": order}


class FakeCatalog:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.guarded: list[tuple[tuple[str, ...], str]] = []

    def learning_view(self, include_authorised_exposed: bool = False) -> list[dict[str, Any]]:
        assert include_authorised_exposed
        return self.rows

    def guard(self, nodes: list[str], purpose: str) -> None:
        self.guarded.append((tuple(nodes), purpose))
        for rid in nodes:
            row = next(r for r in self.rows if r["source_id"] == rid)
            if row["catalog_split"] == "FINAL_HOLDOUT":
                raise AssertionError("FINAL_HOLDOUT reached a stage")


def _config(tmp_path: Path, stages: list[Any], **extra: Any) -> intake.IntakeConfig:
    raw = {"catalog": str(tmp_path / "catalog"), "runs": str(tmp_path / "runs"),
           "workspace": str(tmp_path / "ws"), "min_free_gb": 0, "keep_awake": False,
           "stages": stages, **extra}
    return intake.IntakeConfig.from_mapping(raw)


def _write_stage(name: str, *outputs: str, needs: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"name": name, "outputs": list(outputs), "needs": list(needs),
            "command": ["{python}", "-c", WRITE, *outputs]}


def _fail_stage(name: str, output: str) -> dict[str, Any]:
    return {"name": name, "outputs": [output],
            "command": ["{python}", "-c", "raise SystemExit(3)"]}


def test_config_rejects_unknown_or_badly_ordered_stages(tmp_path: Path) -> None:
    with pytest.raises(intake.IntakeError, match="Unknown built-in"):
        _config(tmp_path, ["camera"])
    with pytest.raises(intake.IntakeError, match="not listed before"):
        _config(tmp_path, [_write_stage("b", "{run}/b", needs=("a",)),
                           _write_stage("a", "{run}/a")])
    with pytest.raises(intake.IntakeError, match="distinct"):
        _config(tmp_path, [_write_stage("a", "{run}/a"), _write_stage("a", "{run}/b")])
    with pytest.raises(intake.IntakeError, match="reader_config"):
        _config(tmp_path, ["acquisition"])
    with pytest.raises(intake.IntakeError, match="built-in stage"):
        _config(tmp_path, [_write_stage("spike_icon", "{run}/s")])
    config = _config(tmp_path, ["acquisition", "spike_icon"],
                     timeline={"reader_config": "screen.json"})
    assert [s.name for s in config.stages] == ["acquisition", "spike_icon"]
    assert config.stages[1].needs == ("acquisition",)


def test_view_never_yields_final_holdout_or_recordings_without_video() -> None:
    rows = [_row("b", order=2), _row("a", order=1),
            _row("sealed", catalog_split="FINAL_HOLDOUT", order=0),
            _row("q", "VALIDATION", "QUALIFICATION", order=3),
            _row("nofile", archive=None, order=4)]
    assert [r.rid for r in intake.recordings_from_view(rows)] == ["a", "b", "q"]


def test_plan_counts_outputs_made_by_hand_and_waits_for_needed_stages(tmp_path: Path) -> None:
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt"),
                                _write_stage("b", "{run}/b.txt", needs=("a",)),
                                _write_stage("c", "{run}/c.txt")])
    recordings = intake.recordings_from_view([_row("r1"), _row("r2", order=1)])
    (tmp_path / "runs" / "r1").mkdir(parents=True)
    (tmp_path / "runs" / "r1" / "a.txt").write_text("", encoding="utf-8")
    (tmp_path / "runs" / "r1" / "b.txt.gz").write_text("", encoding="utf-8")  # compacted
    (tmp_path / "runs" / "r1" / "c.txt").write_text("", encoding="utf-8")
    summary = intake.plan(config, recordings)
    rows = {r["recording_id"]: r for r in summary["recordings"]}
    assert rows["r1"]["ready"] and rows["r1"]["stages"] == {"a": "done", "b": "done",
                                                            "c": "done"}
    assert rows["r2"]["stages"] == {"a": "todo", "b": "waiting", "c": "todo"}
    assert summary["ready"] == 1 and summary["todo"] == 1


def test_run_produces_missing_inputs_and_reports(tmp_path: Path) -> None:
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt"),
                                _write_stage("b", "{run}/b.txt", "{workspace}/x/{rid}.txt",
                                             needs=("a",))])
    catalog = FakeCatalog([_row("r1"), _row("r2", "VALIDATION", order=1),
                           _row("sealed", catalog_split="FINAL_HOLDOUT", order=2)])
    assert intake.run(config, catalog=catalog) == intake.EXIT_OK
    for rid in ("r1", "r2"):
        assert (tmp_path / "runs" / rid / "b.txt").exists()
        assert (tmp_path / "ws" / "x" / f"{rid}.txt").exists()
        done = json.loads((tmp_path / "runs" / rid / "intake" / "b.done.json")
                          .read_text(encoding="utf-8"))
        assert done["definition"] == config.stages[1].definition()
    assert not (tmp_path / "runs" / "sealed").exists()
    assert all(purpose == "development_analysis" for _, purpose in catalog.guarded)
    assert {nodes for nodes, _ in catalog.guarded} == {("r1",), ("r2",)}
    state = tmp_path / "ws" / "intake"
    status = json.loads((state / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "finished" and status["ready"] == 2
    assert len(status["finished"]) == 4 and status["current"] is None
    policy = json.loads((state / "development_policy_PRIVATE.json").read_text(encoding="utf-8"))
    assert policy["allowed_recording_ids"] == ["r1", "r2"]
    assert policy["purpose"] == "development_analysis"
    assert (state / "recordings.tsv").read_text(encoding="utf-8").splitlines() == [
        "r1\tvideo.mp4", "r2\tvideo.mp4"]
    assert "最後まで進みました" in (state / "intake_latest.md").read_text(encoding="utf-8")
    # A second run finds nothing to do.
    catalog.guarded.clear()
    assert intake.run(config, catalog=catalog) == intake.EXIT_OK
    assert catalog.guarded == []


def test_failed_stage_is_retried_then_left_while_others_go_on(tmp_path: Path) -> None:
    config = _config(tmp_path, [_fail_stage("bad", "{run}/bad.txt"),
                                _write_stage("after", "{run}/after.txt", needs=("bad",)),
                                _write_stage("free", "{run}/free.txt")], max_attempts=2)
    catalog = FakeCatalog([_row("r1"), _row("r2", order=1)])
    assert intake.run(config, catalog=catalog) == intake.EXIT_FAILED
    assert (tmp_path / "runs" / "r1" / "free.txt").exists()
    assert (tmp_path / "runs" / "r2" / "free.txt").exists()
    recording = intake.recordings_from_view([_row("r1")])[0]
    assert intake.attempts(config, recording, config.stages[0]) == 1
    assert intake.run(config, catalog=catalog) == intake.EXIT_FAILED
    assert intake.stage_status(config, recording) == {"bad": "failed", "after": "waiting",
                                                      "free": "done"}
    failed = json.loads((tmp_path / "runs" / "r1" / "intake" / "bad.failed.json")
                        .read_text(encoding="utf-8"))
    assert failed["attempts"] == 2 and failed["exit_code"] == 3
    catalog.guarded.clear()
    assert intake.run(config, catalog=catalog) == intake.EXIT_OK  # no longer retried
    assert catalog.guarded == []
    text = (tmp_path / "ws" / "intake" / "intake_latest.md").read_text(encoding="utf-8")
    assert "何度か失敗して止めている録画" in text and "r1" in text


def test_low_disk_stops_before_any_stage(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt")], min_free_gb=12)
    monkeypatch.setattr(intake, "free_gb", lambda path: 5.0)
    catalog = FakeCatalog([_row("r1")])
    assert intake.run(config, catalog=catalog) == intake.EXIT_LOW_DISK
    assert not (tmp_path / "runs" / "r1" / "a.txt").exists()
    status = json.loads((tmp_path / "ws" / "intake" / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "low_disk"


def test_time_budget_stops_before_the_next_stage(tmp_path: Path) -> None:
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt")])
    assert intake.run(config, catalog=FakeCatalog([_row("r1")]), max_hours=0) == intake.EXIT_OK
    assert not (tmp_path / "runs" / "r1" / "a.txt").exists()
    status = json.loads((tmp_path / "ws" / "intake" / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "time_budget"


def test_only_one_run_at_a_time(tmp_path: Path) -> None:
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt")])
    state = tmp_path / "ws" / "intake"
    state.mkdir(parents=True)
    (state / "lock.json").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    assert intake.run(config, catalog=FakeCatalog([_row("r1")])) == intake.EXIT_BUSY
    assert not (tmp_path / "runs" / "r1" / "a.txt").exists()
    # A lock left by a process that no longer exists is taken over.
    (state / "lock.json").write_text(json.dumps({"pid": 2 ** 22 + 12345}), encoding="utf-8")
    assert intake.run(config, catalog=FakeCatalog([_row("r1")])) == intake.EXIT_OK
    assert (tmp_path / "runs" / "r1" / "a.txt").exists()
    assert not (state / "lock.json").exists()


def test_a_lock_without_its_owner_yet_is_not_taken_over(tmp_path: Path) -> None:
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt")])
    state = tmp_path / "ws" / "intake"
    state.mkdir(parents=True)
    lock = state / "lock.json"
    lock.write_text("", encoding="utf-8")  # another run created it a moment ago
    assert intake.run(config, catalog=FakeCatalog([_row("r1")])) == intake.EXIT_BUSY
    assert lock.exists()
    old = lock.stat().st_mtime - 2 * intake.LOCK_WRITE_SECONDS
    os.utime(lock, (old, old))  # its owner ended before writing
    assert intake.run(config, catalog=FakeCatalog([_row("r1")])) == intake.EXIT_OK
    assert not lock.exists()


def test_state_files_cut_off_by_a_crash_do_not_stop_later_runs(tmp_path: Path,
                                                               monkeypatch) -> None:
    (tmp_path / "cycle.json").write_text("{}", encoding="utf-8")
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt")],
                     cycle_config=str(tmp_path / "cycle.json"))
    config.state.mkdir(parents=True)
    (config.state / "last_cycle.json").write_text("", encoding="utf-8")
    failed = tmp_path / "runs" / "r1" / "intake" / "a.failed.json"
    failed.parent.mkdir(parents=True)
    failed.write_text('{"attem', encoding="utf-8")
    monkeypatch.setattr(intake, "run_cycle", lambda *args: 0)
    assert intake.run(config, catalog=FakeCatalog([_row("r1")])) == intake.EXIT_OK
    assert not failed.exists()


def test_cycle_runs_only_when_its_inputs_change(tmp_path: Path, monkeypatch) -> None:
    labels = tmp_path / "labels.csv"
    labels.write_text("recording_id,second\n", encoding="utf-8")
    cycle_config = tmp_path / "cycle.json"
    cycle_config.write_text(json.dumps({"tasks": {"temporal_thresholds": {
        "labels": str(labels), "workers": 2}}}), encoding="utf-8")
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt")],
                     cycle_config=str(cycle_config))
    calls: list[str] = []

    def fake_cycle(config: intake.IntakeConfig, journal: intake.Journal,
                   fingerprint: str) -> int:
        calls.append(fingerprint)
        (config.state / "last_cycle.json").write_text(json.dumps({"inputs": fingerprint}),
                                                      encoding="utf-8")
        return 0

    monkeypatch.setattr(intake, "run_cycle", fake_cycle)
    catalog = FakeCatalog([_row("r1")])
    assert intake.run(config, catalog=catalog) == intake.EXIT_OK
    assert len(calls) == 1
    assert intake.run(config, catalog=catalog) == intake.EXIT_OK
    assert len(calls) == 1  # nothing new
    catalog.rows.append(_row("r2", order=1))  # a new recording becomes ready
    assert intake.run(config, catalog=catalog) == intake.EXIT_OK
    assert len(calls) == 2
    labels.write_text("recording_id,second\nr1,3\n", encoding="utf-8")  # more labels
    assert intake.run(config, catalog=catalog) == intake.EXIT_OK
    assert len(calls) == 3
    assert intake.run(config, catalog=catalog, cycle="never") == intake.EXIT_OK
    assert intake.run(config, catalog=catalog, cycle="always") == intake.EXIT_OK
    assert len(calls) == 4


def test_stage_timeout_stops_the_whole_process_group(tmp_path: Path) -> None:
    log_path = tmp_path / "log.txt"
    with log_path.open("w", encoding="utf-8") as log:
        code = intake.run_bounded([sys.executable, "-c", "import time; time.sleep(30)"],
                                  log, 0.5)
    assert code < 0
    assert "timeout" in log_path.read_text(encoding="utf-8")


def test_plain_timeline_unpacks_a_compacted_acquisition(tmp_path: Path) -> None:
    acquisition = tmp_path / "acquisition"
    acquisition.mkdir()
    with gzip.open(acquisition / "timeline_PRIVATE.json.gz", mode="wb") as handle:
        handle.write(b'{"observations": []}')
    with intake.plain_timeline(acquisition) as timeline:
        assert json.loads(timeline.read_text(encoding="utf-8")) == {"observations": []}
    (acquisition / "timeline_PRIVATE.json").write_text("{}", encoding="utf-8")
    with intake.plain_timeline(acquisition) as timeline:
        assert timeline == acquisition / "timeline_PRIVATE.json"


def test_builtin_stage_runs_in_its_own_process_with_the_config(tmp_path: Path) -> None:
    config_path = tmp_path / "intake.json"
    config_path.write_text(json.dumps({
        "catalog": "c", "runs": str(tmp_path / "runs"), "workspace": str(tmp_path / "ws"),
        "stages": ["acquisition", "spike_icon"],
        "timeline": {"reader_config": "screen.json"}}), encoding="utf-8")
    config = intake.IntakeConfig.load(config_path)
    recording = intake.recordings_from_view([_row("r1")])[0]
    command = intake.stage_command(config, recording, config.stages[1])
    assert command[1:4] == ["-m", "valorant_ai_coach.learning.intake", "stage"]
    assert command[-4:] == ["--recording", "r1", "--stage", "spike_icon"]
    assert intake.outputs(config, recording, config.stages[0]) == [
        tmp_path / "runs" / "r1" / "acquisition" / "completion_PRIVATE.json"]


def test_launchd_agent_is_printed_not_installed(tmp_path: Path) -> None:
    config_path = tmp_path / "intake.json"
    config_path.write_text(json.dumps({"catalog": "c", "runs": str(tmp_path / "runs"),
                                       "workspace": str(tmp_path / "ws"),
                                       "stages": [_write_stage("a", "{run}/a")]}),
                           encoding="utf-8")
    agent = plistlib.loads(intake.launchd_plist(config_path, hour=4, max_hours=18))
    assert agent["Label"] == intake.LAUNCHD_LABEL
    assert agent["StartCalendarInterval"] == {"Hour": 4, "Minute": 0}
    arguments = agent["ProgramArguments"]
    assert Path(arguments[1]).parts[-3:] == ("scripts", "learning", "auto_intake.py")
    assert arguments[2:] == ["run", "--config", str(config_path.resolve()),
                             "--max-hours", "18"]
    assert agent["StandardOutPath"] == str(tmp_path / "ws" / "intake" / "launchd.log")
    assert (tmp_path / "ws" / "intake").is_dir()  # launchd does not create it


def _builtin_config(tmp_path: Path) -> intake.IntakeConfig:
    config_path = tmp_path / "intake.json"
    config_path.write_text(json.dumps({
        "catalog": "c", "runs": str(tmp_path / "runs"), "workspace": str(tmp_path / "ws"),
        "stages": ["acquisition", "camera_panel", "spike_icon"],
        "timeline": {"reader_config": "screen.json", "label_reference": "label.png",
                     "camera_hint": "camera.png"}}), encoding="utf-8")
    return intake.IntakeConfig.load(config_path)


def test_builtin_acquisition_uses_the_development_policy(tmp_path: Path, monkeypatch) -> None:
    from valorant_ai_coach.temporal import match

    config = _builtin_config(tmp_path)
    catalog = FakeCatalog([_row("r1"), _row("sealed", catalog_split="FINAL_HOLDOUT")])
    monkeypatch.setattr(intake, "open_catalog", lambda config: catalog)
    monkeypatch.setattr(intake, "COMPACT_MIN_BYTES", 10)
    seen: dict[str, Any] = {}

    def fake_run_match(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        out = kwargs["output"]
        out.mkdir(parents=True)
        (out / "timeline_PRIVATE.json").write_text('{"observations": [1, 2, 3]}',
                                                   encoding="utf-8")
        (out / "completion_PRIVATE.json").write_text('{"whole_file_completed": true}',
                                                     encoding="utf-8")
        kwargs["checkpoint_dir"].mkdir(parents=True)
        return {}

    monkeypatch.setattr(match, "run_match", fake_run_match)
    run = tmp_path / "runs" / "r1"
    (run / "acquisition").mkdir(parents=True)  # an unfinished earlier attempt
    (run / "acquisition" / "partial.json").write_text("{}", encoding="utf-8")
    assert intake.execute_builtin(config, "r1", "acquisition") == 0
    policy = json.loads((run / "policy_PRIVATE.json").read_text(encoding="utf-8"))
    assert policy["allowed_recording_ids"] == ["r1"]
    assert policy["purpose"] == "development_analysis"
    assert seen["source_id"] == "r1" and seen["evidence_continuity"] is True
    assert seen["max_refinement_windows"] == 0
    assert not (run / "acquisition" / "partial.json").exists()
    assert (run / "acquisition" / "timeline_PRIVATE.json.gz").exists()
    assert not (run / "acquisition" / "timeline_PRIVATE.json").exists()
    assert (run / "acquisition" / "completion_PRIVATE.json").exists()
    assert not (run / "checkpoint").exists()
    assert catalog.guarded == [(("r1",), "development_analysis")]
    with pytest.raises(AssertionError, match="FINAL_HOLDOUT"):
        intake.execute_builtin(config, "sealed", "acquisition")


def test_builtin_supplement_is_kept_only_when_complete(tmp_path: Path, monkeypatch) -> None:
    from valorant_ai_coach.temporal import camera_panel, spike_icon

    config = _builtin_config(tmp_path)
    monkeypatch.setattr(intake, "open_catalog", lambda config: FakeCatalog([_row("r1")]))
    acquisition = tmp_path / "runs" / "r1" / "acquisition"
    acquisition.mkdir(parents=True)
    with gzip.open(acquisition / "timeline_PRIVATE.json.gz", mode="wb") as handle:
        handle.write(b'{"observations": []}')
    calls: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        calls.append(argv)
        timeline = Path(argv[argv.index("--timeline") + 1])
        assert json.loads(timeline.read_text(encoding="utf-8")) == {"observations": []}
        Path(argv[argv.index("--output") + 1]).write_text("{}", encoding="utf-8")
        return 0

    monkeypatch.setattr(spike_icon, "main", fake_main)
    monkeypatch.setattr(camera_panel, "main", fake_main)
    assert intake.execute_builtin(config, "r1", "spike_icon") == 0
    assert (tmp_path / "runs" / "r1" / "spike_icon_PRIVATE.json").exists()
    assert intake.execute_builtin(config, "r1", "camera_panel") == 0
    camera_argv = calls[-1]
    assert camera_argv[camera_argv.index("--label-reference") + 1] == "label.png"
    assert camera_argv[camera_argv.index("--camera-hint") + 1] == "camera.png"
    assert "--remote-hint" not in camera_argv
    monkeypatch.setattr(spike_icon, "main", lambda argv: 2)
    (tmp_path / "runs" / "r1" / "spike_icon_PRIVATE.json").unlink()
    assert intake.execute_builtin(config, "r1", "spike_icon") == 2
    assert not (tmp_path / "runs" / "r1" / "spike_icon_PRIVATE.json").exists()
    assert not (tmp_path / "runs" / "r1" / "spike_icon_PRIVATE.partial.json").exists()


def test_stop_request_ends_the_run_before_the_next_stage(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt"),
                                _write_stage("b", "{run}/b.txt")])
    original = intake.run_stage

    def stage_then_ask_to_stop(config, recording, stage, journal):  # type: ignore[no-untyped-def]
        done = original(config, recording, stage, journal)
        intake.request_stop(config)
        return done

    monkeypatch.setattr(intake, "run_stage", stage_then_ask_to_stop)
    assert intake.run(config, catalog=FakeCatalog([_row("r1")])) == intake.EXIT_OK
    assert (tmp_path / "runs" / "r1" / "a.txt").exists()
    assert not (tmp_path / "runs" / "r1" / "b.txt").exists()
    state = tmp_path / "ws" / "intake"
    assert json.loads((state / "status.json").read_text(encoding="utf-8"))["state"] == \
        "stop_requested"
    assert not (state / intake.STOP_REQUEST).exists()  # the next run goes on
    monkeypatch.setattr(intake, "run_stage", original)
    assert intake.run(config, catalog=FakeCatalog([_row("r1")])) == intake.EXIT_OK
    assert (tmp_path / "runs" / "r1" / "b.txt").exists()


def test_only_the_named_stages_start(tmp_path: Path) -> None:
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt"),
                                _write_stage("b", "{run}/b.txt")])
    with pytest.raises(intake.IntakeError, match="Unknown stages"):
        intake.run(config, catalog=FakeCatalog([_row("r1")]), only_stages=["c"])
    assert intake.run(config, catalog=FakeCatalog([_row("r1"), _row("r2", order=1)]),
                      only_stages=["b"]) == intake.EXIT_OK
    for rid in ("r1", "r2"):
        assert (tmp_path / "runs" / rid / "b.txt").exists()
        assert not (tmp_path / "runs" / rid / "a.txt").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_stops_the_running_stage_without_counting_a_failure(tmp_path: Path) -> None:
    signal_parent = ("import os, signal, time\n"
                     "os.kill(os.getppid(), signal.SIGTERM)\n"
                     "time.sleep(30)\n")
    config = _config(tmp_path, [
        {"name": "slow", "outputs": ["{run}/slow.txt"],
         "command": ["{python}", "-c", signal_parent]},
        _write_stage("next", "{run}/next.txt")])
    assert intake.run(config, catalog=FakeCatalog([_row("r1")])) == intake.EXIT_INTERRUPTED
    assert not (tmp_path / "runs" / "r1" / "intake" / "slow.failed.json").exists()
    assert not (tmp_path / "runs" / "r1" / "next.txt").exists()
    state = tmp_path / "ws" / "intake"
    assert json.loads((state / "status.json").read_text(encoding="utf-8"))["state"] == \
        "interrupted"
    assert not (state / "lock.json").exists()
    log = (state / "stage_logs" / "r1.slow.log").read_text(encoding="utf-8")
    assert "interrupted" in log


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_during_the_cycle_stops_it_with_its_children(tmp_path: Path,
                                                             monkeypatch) -> None:
    child = tmp_path / "child.pid"
    script = tmp_path / "repo" / "scripts" / "learning" / "auto_cycle.py"
    script.parent.mkdir(parents=True)
    script.write_text(
        "import os, pathlib, signal, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(child)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "os.kill(os.getppid(), signal.SIGTERM)\n"
        "time.sleep(30)\n", encoding="utf-8")
    (tmp_path / "cycle.json").write_text("{}", encoding="utf-8")
    config = _config(tmp_path, [_write_stage("a", "{run}/a.txt")],
                     cycle_config=str(tmp_path / "cycle.json"))
    monkeypatch.setattr(intake, "REPO", tmp_path / "repo")
    assert intake.run(config, catalog=FakeCatalog([_row("r1")])) == intake.EXIT_INTERRUPTED
    status = json.loads((config.state / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "interrupted" and status["current"] is None
    assert not (config.state / "last_cycle.json").exists()  # the next run starts it again
    assert not (config.state / "lock.json").exists()
    pid = int(child.read_text(encoding="utf-8"))
    for _ in range(100):
        if not _running(pid):
            break
        time.sleep(0.05)
    assert not _running(pid)


def _running(pid: int) -> bool:
    """False for an ended process, also while nothing has collected it yet."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                           text=True, encoding="utf-8").stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_stages_do_not_inherit_another_pythonpath(monkeypatch) -> None:
    monkeypatch.setenv("PYTHONPATH", "/elsewhere/with/its/own/tests")
    paths = intake._child_env()["PYTHONPATH"].split(os.pathsep)
    assert paths == [str(intake.REPO / "src"), str(intake.REPO)]
