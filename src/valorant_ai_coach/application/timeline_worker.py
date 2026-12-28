"""The separate process that builds one recording's shared timeline for the application.

The timeline of a match needs several GB of memory and long steps that cannot be
interrupted from outside. In its own process the memory is returned when it ends, the
window stays responsive, and a cancel ends the work at once: finished steps and the
acquisition checkpoint stay on disk, and the next run of the same request continues.
"""

from __future__ import annotations

import json
import logging
import math
import multiprocessing
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

from valorant_ai_coach.parallel import default_workers
from valorant_ai_coach.resources import map_worker_root
from valorant_ai_coach.temporal.media_tools import ENVIRONMENT, media_tool, stop_decoders

if TYPE_CHECKING:
    from valorant_ai_coach.application.timeline_evaluation import PreparedTimeline
    from valorant_ai_coach.rules.enemy_in_view import EnemyFrame
    from valorant_ai_coach.rules.engagement_motion import MotionFrame
    from valorant_ai_coach.rules.stopping import MovementStep

LOGGER = logging.getLogger(__name__)
CANCELLED_EXIT_CODE = 3
PURPOSE = "personal_analysis"
FRAME_SIZE = (1920, 1080)
TIME_BASE = "1/15360"  # of the measurement modules (``temporal.camera_panel``)
# A 38-minute match needs 12 GB while its steps run, 2.3 GB of it until the end.
FREE_BYTES_PER_SECOND = 12 * 2**30 / 2272
RESULT_NAME = "result_PRIVATE.json"


class TimelineRequestError(ValueError):
    """The recording or the settings do not allow this analysis; the text is for users."""


def _watch(cancel: Any) -> None:
    """End this process and all it started on a cancel or when the application is gone."""
    parent = multiprocessing.parent_process()
    while not cancel.wait(0.5):
        if parent is not None and not parent.is_alive():
            break
    readers = multiprocessing.active_children()
    for child in readers:
        child.terminate()
    stop_decoders()
    for child in readers:
        child.join(2)
    os._exit(CANCELLED_EXIT_CODE)


def worker_main(
    request: dict[str, Any], sender: Any, cancel: Any,
    run: Callable[[dict[str, Any], Callable[[str, float], None]], None] | None = None,
) -> None:
    """Process entry point: sends ``("progress", step, share)`` and one final message."""
    threading.Thread(target=_watch, args=(cancel,), daemon=True).start()
    sending = threading.Lock()

    def progress(step: str, share: float) -> None:
        with sending:  # the feature readers report from several threads
            sender.send(("progress", step, share))

    work = Path(request["work"])
    with (work / "worker.log").open("a", encoding="utf-8") as log:
        sys.stdout = sys.stderr = log  # a windowed application has neither
        logging.basicConfig(stream=log, level=logging.INFO)
        try:
            (run or run_request)(request, progress)
        except TimelineRequestError as error:
            sender.send(("error", str(error)))
        except Exception as error:
            LOGGER.exception("Timeline analysis failed")
            sender.send(("error", f"共通タイムラインを作れませんでした: "
                                  f"{type(error).__name__}: {error}"))
        else:
            sender.send(("done",))
        finally:
            sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__


def _check_stream(video: Path, ffprobe: str) -> None:
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height,time_base", "-of", "json", str(video)],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    stream = json.loads(probe.stdout)["streams"][0]
    size = (int(stream["width"]), int(stream["height"]))
    if size != FRAME_SIZE or stream["time_base"] != TIME_BASE:
        raise TimelineRequestError(
            "共通タイムラインの解析は、1920×1080で時刻の単位が1/15360秒の録画"
            "（60fpsのMP4など）だけに対応しています。"
            f"この録画は{size[0]}×{size[1]}、{stream['time_base']}秒です"
        )


def _check_catalog(request: dict[str, Any], source_sha256: str) -> None:
    """Refuse a recording that the user's catalog keeps for an evaluation."""
    if not request["assets"].get("recording_catalog"):
        return
    from valorant_ai_coach.recordings.catalog import RecordingCatalog

    catalog = RecordingCatalog(Path(request["assets"]["recording_catalog"]))
    recording = catalog.state.by_sha(source_sha256)
    if recording is not None and not recording.development_authorised:
        raise TimelineRequestError(
            "この録画は評価用として録画カタログに登録されているため、アプリでは解析できません")


def run_request(request: dict[str, Any], progress: Callable[[str, float], None]) -> None:
    """Build the timeline and its Round Packages; the result is one JSON file in ``work``."""
    sys.path.insert(0, str(map_worker_root()))
    from valorant_ai_coach.application.timeline_evaluation import prepare_timeline
    from valorant_ai_coach.facts.second_feature_promotion import (
        load_frame_refs,
        load_records,
        records_source_sha256,
    )
    from valorant_ai_coach.facts.timeline_promotion import PromotionPolicy, TimelinePromoter
    from valorant_ai_coach.knowledge import second_features
    from valorant_ai_coach.knowledge.enemy_frames import (
        first_shot_times,
        played_windows,
        read_enemy_frames,
        read_round_enemies,
    )
    from valorant_ai_coach.knowledge.magazine_frames import fight_windows, read_magazine_frames
    from valorant_ai_coach.knowledge.opening_frames import read_openings
    from valorant_ai_coach.knowledge.stopping_frames import read_movement
    from valorant_ai_coach.rules.opening import add_barriers_down, defence_starts
    from valorant_ai_coach.temporal import independent_evaluation
    from valorant_ai_coach.temporal.lean_bundle import load_lean_bundle
    from valorant_ai_coach.temporal.replay import (
        file_sha,
        personal_source_id,
        read_json,
        write_private,
    )
    from valorant_ai_coach.temporal.screen_cues import ScreenCueObserver
    from valorant_ai_coach.visual.enemy_outline import (
        EnemyOutlineModelUnavailable,
        EnemyOutlineReader,
    )

    @contextmanager
    def step(name: str) -> Iterator[None]:
        progress(name, 0.0)
        yield

    work, video, assets = Path(request["work"]), Path(request["video"]), request["assets"]
    os.environ[ENVIRONMENT["ffmpeg"]] = request["ffmpeg"]
    os.environ[ENVIRONMENT["ffprobe"]] = request["ffprobe"]
    ffmpeg, ffprobe = media_tool("ffmpeg"), media_tool("ffprobe")
    if ffmpeg is None or ffprobe is None:
        raise TimelineRequestError("FFmpegとFFprobeが見つかりません。設定で場所を指定してください")
    progress("check", 0.0)
    _check_stream(video, ffprobe)
    source_sha256 = file_sha(video)
    _check_catalog(request, source_sha256)
    # A missing asset must surface now, not after the long acquisition.
    reader_config, cache = Path(assets["reader_config"]), Path(assets["knowledge_cache"])
    second_features.Readers(cache)
    enemy_reader: EnemyOutlineReader | None = None
    try:
        enemy_reader = EnemyOutlineReader.load(cache)
    except EnemyOutlineModelUnavailable as error:  # older reading material goes without it
        LOGGER.warning("Enemies on the screen are not read: %s", error)
    identity = {"source_sha256": source_sha256,
                "reader_fingerprint": ScreenCueObserver(reader_config).fingerprint}
    started = work / "identity_PRIVATE.json"
    if not started.exists():
        write_private(started, identity)
    elif read_json(started) != identity:
        raise TimelineRequestError(
            "再開できません: 録画または読み取り設定が前回から変わっています。"
            "最初から解析してください")

    timeline_run = work / "timeline_run"
    done = timeline_run / "recording_done_PRIVATE.json"
    source_id = personal_source_id(source_sha256)
    if not done.exists():
        needed = math.ceil(FREE_BYTES_PER_SECOND * request["metadata"]["duration_sec"])
        acquired = (timeline_run / "acquisition" / "completion_PRIVATE.json").exists()
        if not acquired and shutil.disk_usage(work).free < needed:
            raise TimelineRequestError(
                f"データ保存先の空き容量が足りません。この録画には約{needed / 2**30:.0f}GB必要です")
        timeline_run.mkdir(exist_ok=True)
        write_private(done, independent_evaluation.build_timeline(
            timeline_run, video=video, recording_id=source_id, source_sha256=source_sha256,
            purpose=PURPOSE, options=independent_evaluation.FROZEN_OPTIONS,
            policy={"purpose": PURPOSE, "recording": {
                "path": str(video), "source_id": source_id, "source_sha256": source_sha256}},
            reader_config=reader_config,
            references={name: Path(assets[name])
                        for name in independent_evaluation.REFERENCE_NAMES},
            step=step, progress=progress,
        ))
        shutil.rmtree(timeline_run / "checkpoint", ignore_errors=True)
    timeline = timeline_run / "timeline" / "timeline_PRIVATE.json"
    if not timeline.exists():
        timeline = timeline.with_name(timeline.name + ".gz")

    features = work / "features_PRIVATE.jsonl"
    if not features.exists():
        second_features.extract(
            video, source_id, source_sha256, features, cache=cache, ffmpeg=ffmpeg,
            ffprobe=ffprobe, workers=default_workers(),
            progress=lambda share: progress("second_features", share),
        )

    progress("packages", 0.0)
    bundle, _ = load_lean_bundle(timeline)
    metadata = request["metadata"]
    records = load_records(features), records_source_sha256(features)
    frame_refs = load_frame_refs(features)

    def prepare(
        motion_frames: Sequence[MotionFrame] | None = None,
        enemy_frames: Sequence[EnemyFrame] | None = None,
        round_enemies: Sequence[EnemyFrame] | None = None,
        movement: Mapping[float, Sequence[MovementStep]] | None = None,
    ) -> PreparedTimeline:
        return prepare_timeline(
            bundle, match_id=request["match_id"],
            source_video={"path": str(video), "fps": metadata["fps"],
                          "width": metadata["width"], "height": metadata["height"],
                          "duration_sec": metadata["duration_sec"]},
            promoter=TimelinePromoter(PromotionPolicy.load(None)), second_features=records,
            frame_refs=frame_refs, motion_frames=motion_frames, enemy_frames=enemy_frames,
            round_enemies=round_enemies, movement=movement, save_economy_context=True,
        )

    prepared = prepare()
    magazines: Sequence[MotionFrame] | None = None
    windows = fight_windows(prepared.packages)
    if windows:  # now that the fights are known, read them frame by frame
        magazines = read_magazine_frames(
            video, windows, time_base=Fraction(TIME_BASE), cache=cache, ffmpeg=ffmpeg,
            workers=default_workers())
        prepared = prepare(magazines)
    # And now the frame of every first shot is, too.
    movement: Mapping[float, Sequence[MovementStep]] | None = None
    shots = first_shot_times(prepared.packages)
    if shots:
        movement = read_movement(video, shots, time_base=Fraction(TIME_BASE), ffmpeg=ffmpeg,
                                 workers=default_workers())
        if enemy_reader is None:
            prepared = prepare(magazines, movement=movement)
    if enemy_reader is not None:
        progress("packages", 0.5)
        prepared = prepare(
            magazines,
            read_enemy_frames(
                video, shots, time_base=Fraction(TIME_BASE),
                reader=enemy_reader, ffmpeg=ffmpeg, workers=default_workers()),
            read_round_enemies(
                video, played_windows(prepared.packages), time_base=Fraction(TIME_BASE),
                reader=enemy_reader, ffmpeg=ffmpeg, workers=default_workers()),
            movement)
    starts = defence_starts(prepared.packages)
    if starts:
        add_barriers_down(prepared.packages, read_openings(
            video, starts, time_base=Fraction(TIME_BASE), ffmpeg=ffmpeg,
            workers=default_workers()))
    target = work / RESULT_NAME
    partial = target.with_name(target.name + ".partial")
    partial.write_text(json.dumps({
        "source_sha256": source_sha256,
        "packages": prepared.packages,
        "seconds": len(bundle["seconds"]),
        "rounds_confirmed": sum(1 for item in prepared.rounds if item.confirmed),
        "conflicts": prepared.conflicts,
    }, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    partial.replace(target)
    # From here on only the result is needed, also to resume a failed Round.
    table = timeline_run / "timeline" / "timeline_1s_PRIVATE.csv"
    if table.exists():
        shutil.copyfile(table, work / table.name)
    shutil.rmtree(timeline_run, ignore_errors=True)
    features.unlink(missing_ok=True)
