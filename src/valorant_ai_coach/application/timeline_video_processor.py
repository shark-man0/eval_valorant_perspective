"""The shared-timeline analysis as a drop-in for ``HudVideoProcessor`` (experimental).

``MatchAnalysisPipeline`` receives Round Packages of the same form and keeps its own
evidence frames, storage, clips and views. The packages come from the development
timeline and its formal promotion, whose results are not independently qualified, so
every stored match is marked as experimental. With Mock AI on, no AI is called: a rule that
only the AI can judge is stored as unscored (``MissingFactAbstentionCoach``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import multiprocessing
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

from valorant_ai_coach.build_identity import build_identity
from valorant_ai_coach.config_trust import check_reading_configuration
from valorant_ai_coach.file_io import write_json_atomic
from valorant_ai_coach.video import VideoMetadata

from .hud_video_processor import HudVideoProcessingError, HudVideoProcessingResult
from .timeline_worker import CANCELLED_EXIT_CODE, RESULT_NAME, worker_main

LOGGER = logging.getLogger(__name__)
ASSETS_SCHEMA = "timeline_assets_v1"
ANALYSIS_ORIGIN = "timeline_experimental_v1"
TIMELINE_WORK = "timeline-work"  # in the data folder; one folder per unfinished match
FILES = ("reader_config", "label_reference", "remote_hint", "remote_duration", "camera_hint")
EXPERIMENTAL_NOTICE = (
    "試験中の解析（共通タイムライン）です。結果の正しさは独立した録画で確認できていません"
)
WITHOUT_AI_NOTICE = "AI採点は行っていません。AIが必要なルールは採点保留にします"
# Longest accepted offset of the first picture: Rounds are placed on whole seconds.
MAXIMUM_START_SEC = 0.5
# Measured on one 38-minute match (2026-12-23): share of the time up to each step's end.
STEPS: dict[str, tuple[float, float, str]] = {
    "check": (0.0, 0.01, "録画と読み取り設定を確認しています"),
    "acquisition": (0.01, 0.68, "録画の画面を1秒ごとに読み取っています"),
    "display_measurements": (0.68, 0.81, "視点・スパイク・時計の表示を測っています"),
    "export": (0.81, 0.91, "共通タイムラインを作っています（数分かかります）"),
    "second_features": (0.91, 0.99, "生存人数・弾数・キルログを読み取っています"),
    "packages": (0.99, 1.0, "ラウンドと正式な記録をまとめています"),
}


@dataclass(frozen=True, slots=True)
class TimelineAssets:
    """Private reading material of the timeline, named by one JSON file.

    None of it ships with the application. Relative paths start at the file's folder.
    """

    path: Path
    files: dict[str, Path]
    knowledge_cache: Path
    recording_catalog: Path | None

    @classmethod
    def load(cls, path: Path) -> TimelineAssets:
        path = path.expanduser().resolve()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"共通タイムラインの素材設定を読み込めません: {path}") from error
        required = {"schema", *FILES, "knowledge_cache"}
        if (not isinstance(raw, dict) or raw.get("schema") != ASSETS_SCHEMA
                or not required <= set(raw) <= required | {"recording_catalog"}
                or not all(isinstance(value, str) and value for value in raw.values())):
            raise ValueError(
                f"共通タイムラインの素材設定の形式が違います（{ASSETS_SCHEMA}が必要です）: {path}")

        def located(name: str) -> Path:
            return (path.parent / Path(raw[name]).expanduser()).resolve()

        files = {name: located(name) for name in FILES}
        folders = [located(name) for name in ("knowledge_cache", "recording_catalog")
                   if name in raw]
        missing = [str(item) for item in files.values() if not item.is_file()]
        missing += [str(item) for item in folders if not item.is_dir()]
        if missing:
            raise ValueError("共通タイムラインの素材が見つかりません: " + "、".join(missing))
        check_reading_configuration(files["reader_config"])
        return cls(path, files, folders[0], folders[1] if len(folders) > 1 else None)

    def fingerprint(self) -> dict[str, str]:
        contents = dict(self.files)
        contents.update({
            f"knowledge_cache/{item.relative_to(self.knowledge_cache).as_posix()}": item
            for item in self.knowledge_cache.rglob("*") if item.is_file()
        })
        return {name: hashlib.sha256(item.read_bytes()).hexdigest()
                for name, item in sorted(contents.items())}

    def to_request(self) -> dict[str, str]:
        request = {name: str(item) for name, item in self.files.items()}
        request["knowledge_cache"] = str(self.knowledge_cache)
        if self.recording_catalog is not None:
            request["recording_catalog"] = str(self.recording_catalog)
        return request


class TimelineVideoProcessor:
    """Builds the packages in a separate process and keeps its work until they are used."""

    # Nearly all of the analysis time is spent here, so the progress bar gives it more.
    progress_end = 0.60
    match_metadata = {"analysis_origin": ANALYSIS_ORIGIN}

    def __init__(self, *, assets: TimelineAssets, work_root: Path, ffmpeg: str, ffprobe: str,
                 with_ai: bool = False,
                 worker: Callable[[dict[str, Any], Any, Any], None] = worker_main) -> None:
        self.assets = assets
        self.work_root = Path(work_root)
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.with_ai = with_ai  # only for the notice stored with the match
        self._worker = worker

    def fingerprint(self) -> dict[str, Any]:
        """What decides the result besides the recording and the build."""
        return {"origin": ANALYSIS_ORIGIN, "assets": self.assets.fingerprint()}

    def discard(self, match_id: str) -> None:
        """Delete the intermediate files of a match that no longer needs them."""
        root = self.work_root.resolve()
        work = (root / match_id).resolve()
        if work.parent != root or not work.is_dir():
            return
        try:
            shutil.rmtree(work)
        except OSError as error:
            LOGGER.warning("Timeline work could not be removed: %s: %s", work, error)

    def process(
        self,
        *,
        metadata: VideoMetadata,
        match_id: str,
        output_dir: Path,
        cancel_event: Event | None = None,
        progress_cb: Callable[[float, str], None] | None = None,
    ) -> HudVideoProcessingResult:
        """``output_dir`` is not used: it is emptied after each run, and a cancelled
        timeline must stay for the next one."""
        del output_dir
        if abs(metadata.video_start_sec) > MAXIMUM_START_SEC:
            raise HudVideoProcessingError(
                "共通タイムラインの解析は、映像が0秒から始まる録画だけに対応しています"
                f"（この録画は{metadata.video_start_sec:.2f}秒から始まります）")
        work = self.work_root / match_id
        work.mkdir(parents=True, exist_ok=True, mode=0o700)
        request = {
            "work": str(work), "video": str(metadata.path), "match_id": match_id,
            "ffmpeg": self.ffmpeg, "ffprobe": self.ffprobe,
            "assets": self.assets.to_request(),
            "metadata": {"fps": metadata.fps, "width": metadata.width,
                         "height": metadata.height, "duration_sec": metadata.duration_sec},
        }
        binding = {"video": str(metadata.path), "file_size": metadata.file_size,
                   "build": build_identity().source_sha256, **self.fingerprint()}
        self._bind(work, binding)
        result = work / RESULT_NAME
        if not result.exists():
            self._run(request, cancel_event or Event(), progress_cb or (lambda _v, _m: None))
        value = json.loads(result.read_text(encoding="utf-8"))
        packages = tuple(value["packages"])
        diagnostics = [
            EXPERIMENTAL_NOTICE,
            *(() if self.with_ai else (WITHOUT_AI_NOTICE,)),
            f"共通タイムライン: {value['seconds']}秒、{len(packages)}ラウンド"
            f"（開始と終了を確定 {value['rounds_confirmed']}）",
        ]
        return HudVideoProcessingResult(
            round_packages=packages, observations=(), hud_events=(), visual_events=(),
            diagnostics=tuple(diagnostics), sampled_frame_count=int(value["seconds"]),
        )

    @staticmethod
    def _bind(work: Path, binding: dict[str, Any]) -> None:
        path = work / "binding.json"
        if not path.exists():
            write_json_atomic(path, binding)
        elif json.loads(path.read_text(encoding="utf-8")) != binding:
            raise HudVideoProcessingError(
                "再開できません: 録画・読み取り設定・アプリの版のどれかが前回から変わっています。"
                "動画を選び直して、最初から解析してください")

    def _run(self, request: dict[str, Any], cancelled: Event,
             progress: Callable[[float, str], None]) -> None:
        context = multiprocessing.get_context("spawn")
        receiver, sender = context.Pipe(duplex=False)
        cancel = context.Event()
        process = context.Process(target=self._worker, args=(request, sender, cancel))
        shown: tuple[str, int] | None = None
        outcome: tuple[Any, ...] | None = None
        try:
            process.start()
            sender.close()
            while outcome is None:
                if cancelled.is_set():
                    raise InterruptedError("解析がキャンセルされました")
                if receiver.poll(0.2):
                    try:
                        message = receiver.recv()
                    except EOFError:
                        break
                    if message[0] != "progress":
                        outcome = message
                    elif message[1] in STEPS:
                        name, share = message[1], float(message[2])
                        low, high, text = STEPS[name]
                        if (name, int(share * 100)) != shown:
                            shown = name, int(share * 100)
                            measured = name not in {"check", "export", "packages"}
                            progress(low + (high - low) * share,
                                     f"{text}（{shown[1]}%）" if measured else text)
            process.join(10)
        finally:
            self._stop(process, cancel)
            receiver.close()
        if outcome is None:
            raise HudVideoProcessingError(
                "共通タイムラインの処理が途中で終了しました"
                f"（終了コード {process.exitcode}）。同じ解析を履歴から再開できます")
        if outcome[0] == "error":
            raise HudVideoProcessingError(str(outcome[1]))

    @staticmethod
    def _stop(process: Any, cancel: Any) -> None:
        if process.pid is None:
            return
        if process.is_alive():
            cancel.set()  # the worker also ends the processes it started
            process.join(10)
        if process.is_alive():
            process.terminate()
            process.join(5)
        if process.exitcode not in {0, CANCELLED_EXIT_CODE}:
            LOGGER.warning("Timeline process ended with exit code %s", process.exitcode)
