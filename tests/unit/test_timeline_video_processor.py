"""The shared-timeline analysis inside the application's own pipeline."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.test_bootstrap_backend import make_store
from tests.unit.test_timeline_formal_promotion import two_rounds
from valorant_ai_coach.ai import OpenAICoach
from valorant_ai_coach.application import AnalysisCancelled, timeline_worker
from valorant_ai_coach.application.hud_video_processor import HudVideoProcessingError
from valorant_ai_coach.application.timeline_evaluation import (
    evaluate_timeline,
    prepare_timeline,
)
from valorant_ai_coach.application.timeline_smoke import run_timeline_smoke
from valorant_ai_coach.application.timeline_video_processor import (
    EXPERIMENTAL_NOTICE,
    FILES,
    TIMELINE_WORK,
    WITHOUT_AI_NOTICE,
    TimelineAssets,
)
from valorant_ai_coach.facts.timeline_promotion import PromotionPolicy, TimelinePromoter
from valorant_ai_coach.recordings import RecordingCatalog
from valorant_ai_coach.settings import AppSettings
from valorant_ai_coach.temporal import independent_evaluation, media_tools
from valorant_ai_coach.temporal.replay import SourcePolicy, file_sha, personal_source_id
from valorant_ai_coach.ui.backend import BackendFacade


def fake_worker(request, sender, cancel):
    """A finished timeline of two confirmed Rounds instead of the real work."""
    work = Path(request["work"])
    (work / "attempts").open("a", encoding="utf-8").write("x")
    sender.send(("progress", "acquisition", 0.5))
    if (work.parent.parent / "wait").exists():
        cancel.wait()
        os._exit(3)
    if (work.parent.parent / "fail").exists():
        sender.send(("error", "素材を読めません"))
        return
    if (work.parent.parent / "crash").exists():
        os._exit(9)
    prepared = prepare_timeline(
        two_rounds(), match_id=request["match_id"],
        source_video={"path": request["video"], **request["metadata"]},
        promoter=TimelinePromoter(PromotionPolicy.load(None)))
    (work / timeline_worker.RESULT_NAME).write_text(json.dumps({
        "source_sha256": "0" * 64, "packages": prepared.packages, "seconds": 140,
        "rounds_confirmed": 2, "conflicts": [],
    }), encoding="utf-8")
    sender.send(("done",))


def write_assets(folder: Path, **changes) -> Path:
    folder.mkdir(exist_ok=True)
    for name in FILES:
        (folder / f"{name}.bin").write_bytes(name.encode("ascii"))
    (folder / "cache").mkdir(exist_ok=True)
    (folder / "cache" / "digits.bin").write_bytes(b"digits")
    path = folder / "assets.json"
    path.write_text(json.dumps({
        "schema": "timeline_assets_v1", "knowledge_cache": "cache",
        **{name: f"{name}.bin" for name in FILES}, **changes}), encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def video(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("video") / "match.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=5:duration=150",
         "-c:v", "mpeg4", str(path)], check=True)
    return path


@pytest.fixture()
def app(tmp_path):
    store = make_store(tmp_path / "data")
    store.save(AppSettings(data_dir=tmp_path / "data", hud_mode="timeline",
                           timeline_assets_path=str(write_assets(tmp_path / "assets"))))
    backend = BackendFacade(store)
    assert backend.startup_warning is None
    pipeline = backend.services.pipeline
    pipeline.timeline_processor._worker = fake_worker
    return SimpleNamespace(backend=backend, pipeline=pipeline, data=tmp_path / "data",
                           work=tmp_path / "data" / TIMELINE_WORK, store=store)


def test_the_pipeline_stores_the_rounds_of_the_timeline_without_ai_scores(app, video):
    steps: list[tuple[float, str]] = []
    result = app.pipeline.analyze_video(video, progress_cb=lambda *step: steps.append(step))
    assert result.status == "completed" and len(result.rounds) == 2
    assert [value for value, _ in steps] == sorted(value for value, _ in steps)
    assert any("読み取っています（50%）" in text for _, text in steps)

    view = app.backend.get_match_result(result.match_id)
    assert view.experimental
    assert view.diagnostics[:2] == (EXPERIMENTAL_NOTICE, WITHOUT_AI_NOTICE)
    assert view.good_count == view.improve_count == 0 and view.unscored_count > 0
    assert {item.start_status for item in view.round_partitions} == {"confirmed"}
    # The same rules and labels as the development command stores for this timeline.
    expected = evaluate_timeline(
        two_rounds(), match_id=result.match_id, source_video={
            "path": str(video), "fps": 5.0, "width": 320, "height": 180, "duration_sec": 150.0},
        promoter=TimelinePromoter(PromotionPolicy.load(None)))
    assert sorted((item.round_no, item.rule_id, item.label) for item in view.evaluations) == sorted(
        (analysis.output["round_no"], item["primary_rule_id"], item["label"])
        for analysis in expected.analyses for item in analysis.output["evaluations"])
    # The user's frames are attached, and no intermediate file is left.
    assert all(item.round_package["frames"] for item in result.rounds)
    assert not (app.work / result.match_id).exists()
    # Unconfirmed results stay out of the statistics.
    assert app.backend.get_statistics()["match_count"] == 0


def test_with_mock_ai_off_the_rounds_of_the_timeline_go_to_the_ai(app, video):
    """The confirmed Rounds and their pictures reach the coach, and its answer is stored."""
    app.store.set_api_key("test-key")
    app.store.save(replace(app.store.load(), mock_ai=False))
    backend = BackendFacade(app.store)
    pipeline = backend.services.pipeline
    pipeline.timeline_processor._worker = fake_worker
    coach = pipeline.round_analyzer.coach
    assert isinstance(coach, OpenAICoach)
    sent = []

    def respond(**request):
        content = request["input"][0]["content"]
        payload = json.loads(content[0]["text"])
        package, rules = payload["round_package"], payload["candidate_rules"]
        sent.append((package["round_no"], sum(p["type"] == "input_image" for p in content)))
        return SimpleNamespace(status="completed", usage=None, output_text=json.dumps({
            "schema_version": "3.0", "analysis_id": f"A-{package['round_no']}",
            "match_id": package["match_id"], "round_no": package["round_no"], "evaluations": [],
            "not_evaluated": [{"rule_id": rule["id"], "reason_code": "no_scene",
                               "detail": "場面がない"} for rule in rules]}))

    coach._client = SimpleNamespace(responses=SimpleNamespace(create=respond))
    result = pipeline.analyze_video(video)
    assert result.status == "completed", result.errors
    assert [number for number, _ in sent] == [1, 2] and all(images for _, images in sent)
    view = backend.get_match_result(result.match_id)
    assert view.experimental and view.diagnostics[0] == EXPERIMENTAL_NOTICE
    assert WITHOUT_AI_NOTICE not in view.diagnostics


def test_a_recording_with_no_frame_on_the_whole_second_loses_no_round(app, tmp_path):
    """The timeline puts Rounds on whole seconds; the nearest frame can lie before one."""
    path = tmp_path / "shifted.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=5:duration=150",
         "-vf", "settb=1/1000,setpts=PTS+160", "-fps_mode", "passthrough",
         "-enc_time_base", "1:1000", "-c:v", "mpeg4",
         str(path)], check=True)
    result = app.pipeline.analyze_video(path)
    assert result.status == "completed" and len(result.rounds) == 2, result.errors
    for item in result.rounds:
        window = item.round_package["round_window"]
        times = [frame["time_sec"] for frame in item.round_package["frames"]]
        assert times and window["start_sec"] <= min(times)
        assert max(times) <= window["end_sec"]


def test_a_cancelled_timeline_stays_and_the_resumed_match_uses_it(app, video):
    (app.data / "wait").touch()
    cancel = threading.Event()
    started = time.monotonic()
    with pytest.raises(AnalysisCancelled):
        app.pipeline.analyze_video(video, match_id="M-1", cancel_event=cancel,
                                   progress_cb=lambda value, _t: value > 0.05 and cancel.set())
    assert time.monotonic() - started < 30
    assert app.backend.can_resume("M-1") and (app.work / "M-1").is_dir()
    (app.data / "wait").unlink()
    assert app.pipeline.resume_analysis("M-1").status == "completed"
    assert not (app.work / "M-1").exists()


def test_a_failed_round_is_repeated_without_building_the_timeline_again(app, video, monkeypatch):
    analyze = app.pipeline.round_analyzer.analyze

    def failing(package, **kwargs):
        if package["round_no"] == 2:
            raise RuntimeError("no disk")
        return analyze(package, **kwargs)

    monkeypatch.setattr(app.pipeline.round_analyzer, "analyze", failing)
    assert app.pipeline.analyze_video(video, match_id="M-2").status == "partial"
    monkeypatch.setattr(app.pipeline.round_analyzer, "analyze", analyze)
    assert (app.work / "M-2" / "attempts").read_text(encoding="utf-8") == "x"
    attempts = []
    monkeypatch.setattr(app.pipeline.timeline_processor, "_run",
                        lambda *args: attempts.append(args))
    assert app.pipeline.resume_analysis("M-2").status == "completed" and attempts == []


@pytest.mark.parametrize(("trouble", "message"), [
    ("fail", "素材を読めません"), ("crash", "途中で終了しました")])
def test_a_failed_process_is_reported_and_deleting_the_match_removes_its_files(
    app, video, trouble, message,
):
    (app.data / trouble).touch()
    with pytest.raises(HudVideoProcessingError, match=message):
        app.pipeline.analyze_video(video, match_id="M-3")
    assert (app.work / "M-3").is_dir()
    app.backend.delete_match("M-3")
    assert not (app.work / "M-3").exists()


def test_changed_material_is_not_resumed(app, video):
    (app.data / "crash").touch()
    with pytest.raises(HudVideoProcessingError):
        app.pipeline.analyze_video(video, match_id="M-4")
    (app.data.parent / "assets" / "cache" / "digits.bin").write_bytes(b"other")
    with pytest.raises(RuntimeError, match="再開できません"):
        app.pipeline.resume_analysis("M-4")


def test_assets_name_every_file_and_are_checked_when_settings_are_saved(app, tmp_path):
    folder = tmp_path / "other"
    assets = TimelineAssets.load(write_assets(folder))
    assert assets.files["camera_hint"] == folder / "camera_hint.bin"
    before = assets.fingerprint()
    (folder / "remote_hint.bin").write_bytes(b"changed")
    assert assets.fingerprint() != before
    for changes, message in (({"camera_hint": "gone.png"}, "gone.png"),
                             ({"unknown": "x"}, "形式"), ({"schema": "v0"}, "形式")):
        with pytest.raises(ValueError, match=message):
            TimelineAssets.load(write_assets(folder, **changes))
    with pytest.raises(ValueError, match="素材設定"):
        app.backend.update_settings({"timeline_assets_path": ""})
    with pytest.raises(ValueError, match="読み込めません"):
        app.backend.update_settings({"timeline_assets_path": str(tmp_path / "none.json")})
    assert app.backend.get_settings().hud_mode == "timeline"


def test_a_personal_recording_enters_no_development_or_evaluation_command(tmp_path):
    sha = "a" * 64
    recording = {"path": "match.mp4", "source_id": personal_source_id(sha), "source_sha256": sha}
    policy = {"purpose": "personal_analysis", "recording": recording}
    admitted = SourcePolicy(policy, purpose="personal_analysis").allowed[sha]
    assert admitted["split"] == admitted["exposure"] == "PERSONAL"
    for purpose in ("development_analysis", "qualification", "final_evaluation"):
        with pytest.raises(ValueError, match="purpose"):
            SourcePolicy(policy, purpose=purpose)
    for changes in ({"recording": {**recording, "source_id": "rec_1"}}, {"catalog": "c"}):
        with pytest.raises(ValueError, match="(?i)personal"):
            SourcePolicy({**policy, **changes}, purpose="personal_analysis")


def test_a_recording_kept_for_evaluation_is_refused_before_the_timeline(tmp_path, monkeypatch):
    catalog = RecordingCatalog.create(tmp_path / "private" / "catalog", seed="seed")
    video = tmp_path / "held.mp4"
    video.write_bytes(b"held" * 10)
    catalog.register(video, physical_match_id="m", split="QUALIFICATION")
    head = catalog.head_anchor()
    assets = TimelineAssets.load(write_assets(
        tmp_path / "assets", recording_catalog=str(catalog.root)))
    monkeypatch.setattr(timeline_worker, "_check_stream", lambda *_: None)
    monkeypatch.setattr(independent_evaluation, "build_timeline",
                        lambda *_, **__: pytest.fail("must not start"))
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(timeline_worker.TimelineRequestError, match="評価用"):
        timeline_worker.run_request({
            "work": str(work), "video": str(video), "assets": assets.to_request(),
            "ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "match_id": "M",
            "metadata": {"duration_sec": 10.0}}, lambda *_: None)
    assert RecordingCatalog(catalog.root).head_anchor() == head


def test_the_worker_builds_packages_resumes_and_removes_large_files(tmp_path, monkeypatch):
    from valorant_ai_coach.knowledge import (
        enemy_frames,
        magazine_frames,
        opening_frames,
        second_features,
        stopping_frames,
    )
    from valorant_ai_coach.rules import opening
    from valorant_ai_coach.rules.enemy_in_view import EnemyFrame
    from valorant_ai_coach.rules.engagement_motion import MotionFrame
    from valorant_ai_coach.rules.opening import MinimapColours
    from valorant_ai_coach.rules.stopping import MovementStep
    from valorant_ai_coach.temporal import screen_cues
    from valorant_ai_coach.visual import enemy_outline
    from valorant_ai_coach.visual.camera_translation import Translation

    video = tmp_path / "match.mp4"
    video.write_bytes(b"match" * 10)
    sha = file_sha(video)
    calls: list[str] = []

    def build(work, **kwargs):
        calls.append("timeline")
        assert kwargs["purpose"] == "personal_analysis"
        SourcePolicy(kwargs["policy"], purpose=kwargs["purpose"])
        bundle = two_rounds()
        bundle["source"]["source_sha256"] = sha
        (work / "timeline").mkdir()
        (work / "timeline" / "timeline_PRIVATE.json").write_text(
            json.dumps(bundle), encoding="utf-8")
        (work / "timeline" / "timeline_1s_PRIVATE.csv").write_text("second\n", encoding="utf-8")
        return {}

    def extract(_video, _id, source_sha256, output, **_kwargs):
        calls.append("features")
        if calls.count("features") == 1:
            raise RuntimeError("interrupted")
        output.write_text("".join(json.dumps({
            "sample": {"source_sha256": source_sha256, "acquired_frame_sha256": f"{s:064x}"},
            "sec": s + 0.4, "alive": [5, 5], "score": [None, None], "timer": None,
            "planted": False, "hud": {"present": True, "agent": "Sova", "agent_score": 0.9,
                                      "charges": [1.0, 1.0, 0.0, 0.0]},
            "feed": [], "spike_score": 0.0, "spike_carried": False,
            "magazine": 25 if s < 30 else 24, "reserve": 50, "motion": [],
        }) + "\n" for s in range(140)), encoding="utf-8")

    def magazine(_video, windows, **_kwargs):
        calls.append("magazine")
        assert len(windows) == 2  # the first shot and the death
        return [MotionFrame(start + i / 60, 0, 0, None, None, None, None,
                            25 if start + i / 60 < 29.5 else 24)
                for start, end in windows for i in range(int((end - start) * 60))]

    def enemies(_video, shots, **kwargs):
        calls.append("enemies")
        assert kwargs["reader"] == "outline"
        shot, = shots
        return [EnemyFrame(shot - 0.05 * i, 2.0 if i < 8 else -9.0) for i in range(30, -1, -1)]

    monkeypatch.setattr(timeline_worker, "_check_stream", lambda *_: None)
    def round_enemies(_video, windows, **kwargs):
        calls.append("round enemies")
        assert kwargs["reader"] == "outline" and len(windows) == 2
        start, _ = windows[1]
        return [EnemyFrame(start + 5 + 0.1 * i, 2.0 if i < 8 else -9.0) for i in range(20)]

    def movement(_video, shots, **_kwargs):
        calls.append("movement")
        still = Translation(200, 0.05, 0.1, 0.05, 0.1, 0.0)
        return {shot: [MovementStep(shot - 0.017, 0.05, still)] for shot in shots}

    def openings(_video, starts, **_kwargs):
        calls.append("openings")
        return {start: [MinimapColours(start - 5 + 0.05 * i, 360 if i < 94 else 0, 40000)
                        for i in range(160)] for start in starts}

    monkeypatch.setattr(opening, "defence_starts", lambda packages: [
        event["time_sec"] for package in packages for event in package["events"]
        if event["type"] == "round_start"])
    monkeypatch.setattr(opening_frames, "read_openings", openings)
    monkeypatch.setattr(stopping_frames, "read_movement", movement)
    monkeypatch.setattr(enemy_frames, "read_enemy_frames", enemies)
    monkeypatch.setattr(enemy_frames, "read_round_enemies", round_enemies)
    monkeypatch.setattr(enemy_outline.EnemyOutlineReader, "load", lambda _cache: "outline")
    monkeypatch.setattr(independent_evaluation, "build_timeline", build)
    monkeypatch.setattr(magazine_frames, "read_magazine_frames", magazine)
    monkeypatch.setattr(second_features, "Readers", lambda _cache: None)
    monkeypatch.setattr(second_features, "extract", extract)
    monkeypatch.setattr(screen_cues, "ScreenCueObserver",
                        lambda _config: SimpleNamespace(fingerprint="reader"))
    work = tmp_path / "work"
    work.mkdir()
    request = {"work": str(work), "video": str(video), "match_id": "M-9",
               "assets": TimelineAssets.load(write_assets(tmp_path / "assets")).to_request(),
               "ffmpeg": "ffmpeg", "ffprobe": "ffprobe",
               "metadata": {"fps": 60.0, "width": 1920, "height": 1080, "duration_sec": 140.0}}
    with pytest.raises(timeline_worker.TimelineRequestError, match="空き容量"):
        timeline_worker.run_request(
            {**request, "metadata": {**request["metadata"], "duration_sec": 1e12}}, lambda *_: None)
    assert calls == []
    with pytest.raises(RuntimeError, match="interrupted"):
        timeline_worker.run_request(request, lambda *_: None)
    timeline_worker.run_request(request, lambda *_: None)
    assert calls == ["timeline", "features", "features", "magazine", "movement",
                     "enemies", "round enemies", "openings"]
    result = json.loads((work / timeline_worker.RESULT_NAME).read_text(encoding="utf-8"))
    assert result["rounds_confirmed"] == 2 and result["source_sha256"] == sha
    assert {package["match_id"] for package in result["packages"]} == {"M-9"}
    # The only shot is placed on the frame, half a second before the reading that shows it.
    shot, = (event for package in result["packages"] for event in package["events"]
             if event["type"] == "engagement_start")
    assert shot["attributes"]["start_sec"] == pytest.approx(29.5, abs=0.02)
    assert shot["attributes"]["enemy_in_view_from_sec"] == pytest.approx(29.15, abs=0.02)
    assert shot["attributes"]["movement_at_shot"] == "still"
    seen, = (event for package in result["packages"] for event in package["events"]
             if event["type"] == "enemy_spotted")
    assert seen["attributes"]["last_seen_sec"] - seen["attributes"]["start_sec"] == \
        pytest.approx(0.7)
    assert not (work / "timeline_run").exists() and not list(work.glob("features*"))
    assert (work / "timeline_1s_PRIVATE.csv").exists()
    monkeypatch.setattr(screen_cues, "ScreenCueObserver",
                        lambda _config: SimpleNamespace(fingerprint="other reader"))
    with pytest.raises(timeline_worker.TimelineRequestError, match="再開できません"):
        timeline_worker.run_request(request, lambda *_: None)


def test_only_the_supported_picture_format_is_accepted(video):
    with pytest.raises(timeline_worker.TimelineRequestError, match="320×180"):
        timeline_worker._check_stream(video, "ffprobe")


def test_a_cancel_ends_every_decoder_before_the_process_exits(monkeypatch):
    monkeypatch.setattr(media_tools, "_stopped", False)
    command = [sys.executable, "-c", "import time; time.sleep(60)"]
    running, late = subprocess.Popen(command), subprocess.Popen(command)
    media_tools.track_decoder(running)
    media_tools.stop_decoders()
    assert running.returncode is not None
    media_tools.track_decoder(late)  # started by another thread during the cancel
    assert late.wait(timeout=10) != 0


def test_the_real_processes_build_and_cancel_a_timeline(tmp_path):
    folder = tmp_path / "smoke"
    assert run_timeline_smoke(folder).sampled_frame_count == 4
    assert not folder.exists()
