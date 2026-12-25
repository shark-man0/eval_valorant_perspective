from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
import uuid
from bisect import bisect_left
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any

from valorant_ai_coach.diagnostics.runtime_timing import timing_stage
from valorant_ai_coach.parallel import default_workers

if TYPE_CHECKING:
    from .native import NativeSourceFrame

LOGGER = logging.getLogger(__name__)


class VideoProbeError(RuntimeError):
    pass


class VideoCancelled(InterruptedError):
    pass


class _ProcessCancelled(InterruptedError):
    pass


def _subprocess_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.pop("OPENAI_API_KEY", None)
    return environment


def _run_cancellable_process(
    command: list[str], timeout_sec: float, cancel_event: Event | None = None
) -> subprocess.CompletedProcess[str]:
    if cancel_event is not None and cancel_event.is_set():
        raise _ProcessCancelled("処理がキャンセルされました")
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_subprocess_environment(),
        )
    except OSError as exc:
        LOGGER.error("Could not start %s: %s", command[0], exc)
        raise
    deadline = time.monotonic() + timeout_sec
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise _ProcessCancelled("処理がキャンセルされました")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout_sec)
            try:
                stdout, stderr = process.communicate(timeout=min(0.1, remaining))
            except subprocess.TimeoutExpired:
                continue
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    except BaseException:
        if process.poll() is None:
            process.terminate()
        try:
            process.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
        raise


@dataclass(frozen=True, slots=True)
class AudioTrackMetadata:
    index: int
    codec: str
    language: str | None = None
    title: str | None = None
    is_default: bool | None = None


@dataclass(frozen=True, slots=True)
class VideoMetadata:
    path: Path
    duration_sec: float
    width: int
    height: int
    fps: float
    video_codec: str
    audio_codec: str | None
    has_audio: bool
    file_size: int
    audio_tracks: tuple[AudioTrackMetadata, ...] = ()
    video_start_sec: float = 0.0
    video_duration_sec: float | None = None
    # First timestamp of the whole file. Players count their position from here.
    container_start_sec: float = 0.0

    @property
    def presentation_end_sec(self) -> float:
        # MP4/MOV stream durations are elapsed time. Matroska can omit this field
        # and report its ending timestamp in the format duration instead.
        if self.video_duration_sec is None:
            return self.duration_sec
        return self.video_start_sec + self.video_duration_sec


@dataclass(frozen=True, slots=True)
class FrameSample:
    time_sec: float
    path: Path
    source_pts_ticks: int | None = None
    source_time_base: str | None = None
    source_video_sha256: str | None = None
    source_image_sha256: str | None = None

    def __post_init__(self) -> None:
        fields = (self.source_pts_ticks, self.source_time_base,
                  self.source_video_sha256, self.source_image_sha256)
        if all(value is None for value in fields):
            return
        if (type(self.source_pts_ticks) is not int or self.source_pts_ticks < 0
                or not isinstance(self.source_time_base, str)
                or any(not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{64}', value) is None
                       for value in (self.source_video_sha256, self.source_image_sha256))):
            raise ValueError('complete decoder source identity required')
        try:
            base = Fraction(self.source_time_base)
        except (ValueError, ZeroDivisionError) as exc:
            raise ValueError('invalid decoder timebase') from exc
        if (base <= 0 or not math.isfinite(self.time_sec)
                or abs(float(self.source_pts_ticks * base) - self.time_sec) > .00000051):
            raise ValueError('decoder source PTS differs from sampled timestamp')


def _positive_number(value: Any) -> float:
    try:
        parsed = float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError, TypeError, OverflowError):
        return 0.0
    return parsed if math.isfinite(parsed) and parsed > 0 else 0.0


def _finite_number(value: Any) -> float:
    try:
        parsed = float(value)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def _audio_track(stream: dict[str, Any], fallback_index: int) -> AudioTrackMetadata:
    try:
        index = int(stream.get("index", -1))
        if index < 0:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        index = fallback_index

    tags = stream.get("tags")
    tags_by_name = (
        {str(key).casefold(): value for key, value in tags.items()}
        if isinstance(tags, dict)
        else {}
    )

    def optional_tag(name: str) -> str | None:
        value = tags_by_name.get(name)
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    disposition = stream.get("disposition")
    default_value = disposition.get("default") if isinstance(disposition, dict) else None
    if default_value is None:
        is_default = None
    else:
        is_default = str(default_value).strip().casefold() in {"1", "true", "yes"}

    return AudioTrackMetadata(
        index=index,
        codec=str(stream.get("codec_name") or "unknown"),
        language=optional_tag("language"),
        title=optional_tag("title"),
        is_default=is_default,
    )


def _shown_packets(packets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The packets that are shown, in display order, in the form of decoded frames."""
    shown = [packet for packet in packets if "D" not in packet["flags"]]
    return [{"best_effort_timestamp": packet["pts"],
             "best_effort_timestamp_time": packet["pts_time"]}
            for packet in sorted(shown, key=lambda packet: int(packet["pts"]))]


class VideoService:
    """Read media metadata with ffprobe and extract requested OpenCV frames."""

    def __init__(
        self,
        ffprobe_path: str = "ffprobe",
        *,
        ffmpeg_path: str | None = None,
        timeout_sec: float = 45.0,
        pts_timeout_sec: float = 1800.0,
        times_from_packets: bool = False,
        capture_factory: Callable[[str], Any] | None = None,
        cv2_module: Any | None = None,
    ) -> None:
        self.ffprobe_path = str(ffprobe_path or "ffprobe")
        self.ffmpeg_path = ffmpeg_path
        self.timeout_sec = max(1.0, float(timeout_sec))
        # PTS scanning decodes the entire recording, unlike the metadata probe.
        # Keep a separate bounded budget for slower hosts, with the same cancellation.
        self.pts_timeout_sec = max(1.0, float(pts_timeout_sec))
        # Reading the packets takes seconds where decoding takes minutes. It returns the
        # same times only for a recording whose every packet decodes to one frame.
        self.times_from_packets = times_from_packets
        self._capture_factory = capture_factory
        self._cv2 = cv2_module
        self._pts_cache: tuple[tuple[str, int, int], tuple[float, ...]] | None = None
        self._tick_cache: tuple[
            tuple[str, int, int], tuple[int, ...], str, str,
        ] | None = None

    def presentation_times(
        self, path: Path, *, cancel_event: Event | None = None
    ) -> tuple[float, ...]:
        """Display-order frame timestamps in container time, not frame_index/fps.

        They come from decoding every frame, or with ``times_from_packets`` from the
        packets alone.
        """
        path = self._require_video(path)
        stat = path.stat()
        key = (str(path), stat.st_size, stat.st_mtime_ns)
        if self._pts_cache is not None and self._pts_cache[0] == key:
            return self._pts_cache[1]
        if self.times_from_packets:
            selection = ["-show_packets", "-show_streams", "-show_entries",
                         "packet=pts_time,pts,flags:stream=time_base"]
        else:
            # The decoder returns the same frames in the same order for any thread count.
            selection = [
                "-threads", str(default_workers()),
                "-show_frames", "-show_streams", "-show_entries",
                "frame=best_effort_timestamp_time,best_effort_timestamp:stream=time_base",
            ]
        try:
            result = _run_cancellable_process(
                [self.ffprobe_path, "-v", "error", "-select_streams", "v:0", *selection,
                 "-of", "json", str(path)],
                max(self.timeout_sec, self.pts_timeout_sec), cancel_event,
            )
            if result.returncode:
                raise VideoProbeError("動画のpresentation timestampを取得できません")
            payload = json.loads(result.stdout)
            if self.times_from_packets:
                payload["frames"] = _shown_packets(payload["packets"])
            points = tuple(float(frame["best_effort_timestamp_time"])
                           for frame in payload["frames"])
            if (not points or any(not math.isfinite(t) or t < 0 for t in points)
                    or any(b <= a for a, b in zip(points, points[1:], strict=False))):
                raise ValueError("invalid presentation timeline")
            self._tick_cache = None
            streams = payload.get('streams', [])
            if (len(streams) == 1 and 'time_base' in streams[0]
                    and all('best_effort_timestamp' in f for f in payload['frames'])):
                base = Fraction(streams[0]['time_base'])
                ticks = tuple(int(f['best_effort_timestamp']) for f in payload['frames'])
                if (base <= 0 or any(t < 0 for t in ticks)
                        or any(b <= a for a, b in zip(ticks, ticks[1:], strict=False))
                        or any(abs(float(t * base) - p) > .00000051
                               for t, p in zip(ticks, points, strict=True))):
                    raise ValueError('invalid exact presentation timeline')
                digest = hashlib.sha256()
                with path.open('rb') as source:
                    for block in iter(lambda: source.read(1024 * 1024), b''):
                        digest.update(block)
                current = path.stat()
                if (current.st_size, current.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                    raise ValueError('source changed during presentation probe')
                self._tick_cache = (key, ticks, str(base), digest.hexdigest())
        except _ProcessCancelled as exc:
            raise VideoCancelled("PTS取得がキャンセルされました") from exc
        except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError,
                subprocess.TimeoutExpired) as exc:
            raise VideoProbeError(f"PTS取得に失敗しました: {exc}") from exc
        self._pts_cache = (key, points)
        return points

    def native_window(
        self,
        path: Path,
        *,
        start_sec: float,
        end_sec: float | None,
        source_video_sha256: str,
        ffmpeg_path: str | None = None,
        png_prediction: str = "none",
        max_png_bytes: int | None = None,
    ) -> AbstractContextManager[tuple[NativeSourceFrame, ...]]:
        """Explicit native input; end_sec=None means EOF, without changing sampling."""
        from .native import decode_native_window

        executable = ffmpeg_path or self.ffmpeg_path or shutil.which('ffmpeg')
        if executable is None:
            raise VideoProbeError('ffmpeg is required for verified native decoding')
        return decode_native_window(
            self._require_video(path), start_sec=start_sec, end_sec=end_sec,
            source_video_sha256=source_video_sha256, ffmpeg=executable,
            ffprobe=self.ffprobe_path, timeout_sec=self.pts_timeout_sec,
            png_prediction=png_prediction, max_png_bytes=max_png_bytes,
        )

    def native_replay(
        self, path: Path, *, source_video_sha256: str,
        max_buffer_bytes: int = 64 * 1024 * 1024,
    ) -> AbstractContextManager[tuple[NativeSourceFrame, ...]]:
        """Whole-source bounded replay; recognition retains one continuous call."""
        from .native_replay import decode_native_replay

        executable = self.ffmpeg_path or shutil.which('ffmpeg')
        if executable is None:
            raise VideoProbeError('ffmpeg is required for verified native replay')
        return decode_native_replay(
            self._require_video(path), source_video_sha256=source_video_sha256,
            ffmpeg=executable, ffprobe=self.ffprobe_path,
            max_buffer_bytes=max_buffer_bytes, timeout_sec=self.pts_timeout_sec,
        )

    @staticmethod
    def _require_video(path: Path) -> Path:
        value = Path(path).expanduser().resolve()
        if not value.is_file():
            raise VideoProbeError(f"動画ファイルが見つかりません: {value}")
        if value.suffix.lower() not in {".mp4", ".mkv", ".mov", ".avi", ".webm"}:
            raise VideoProbeError("対応していない動画形式です（mp4/mkv等を選択してください）")
        return value

    def probe(self, path: Path, *, cancel_event: Event | None = None) -> VideoMetadata:
        with timing_stage("metadata_open"):
            return self._probe(path, cancel_event=cancel_event)

    def _ffprobe_json(self, command: list[str], cancel_event: Event | None) -> dict[str, Any]:
        """Run ffprobe and read its JSON, once more if a successful run left no JSON.

        That was seen once, on a Windows runner, for a file that reads normally. The cause
        is unknown, so what the run left is logged. A failure that ffprobe reports is final.
        """
        for attempt in (1, 2):
            completed = _run_cancellable_process(command, self.timeout_sec, cancel_event)
            if completed.returncode != 0:
                detail = (completed.stderr or "").strip()[-1200:]
                raise VideoProbeError(f"ffprobeで動画を読み取れません: {detail}")
            try:
                payload = json.loads(completed.stdout)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                return payload
            LOGGER.warning(
                "ffprobe succeeded without JSON (attempt %d of 2): %d characters, "
                "starting %r; stderr %r",
                attempt, len(completed.stdout), completed.stdout[:80],
                (completed.stderr or "")[-300:],
            )
        raise VideoProbeError("ffprobeの出力を読み取れません（2回試しました）")

    def _probe(self, path: Path, *, cancel_event: Event | None = None) -> VideoMetadata:
        video_path = self._require_video(path)
        command = [
            self.ffprobe_path,
            "-v",
            "error",
            "-show_entries",
            (
                "format=start_time,duration,size:"
                "stream=index,codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,"
                "start_time,duration:"
                "stream_disposition=default:stream_tags=language,title"
            ),
            "-of",
            "json",
            str(video_path),
        ]
        try:
            payload = self._ffprobe_json(command, cancel_event)
        except _ProcessCancelled as exc:
            raise VideoCancelled("ffprobeがキャンセルされました") from exc
        except subprocess.TimeoutExpired as exc:
            raise VideoProbeError("ffprobeがタイムアウトしました") from exc
        except OSError as exc:
            raise VideoProbeError(
                f"ffprobeを実行できません（{self.ffprobe_path}）: {exc}"
            ) from exc

        streams = payload.get("streams") or []
        valid_streams = [stream for stream in streams if isinstance(stream, dict)]
        video_stream = next(
            (s for s in valid_streams if s.get("codec_type") == "video"), None
        )
        if video_stream is None:
            raise VideoProbeError("動画ストリームが見つかりません")
        audio_streams = [s for s in valid_streams if s.get("codec_type") == "audio"]
        audio_tracks = tuple(
            _audio_track(stream, fallback_index=index)
            for index, stream in enumerate(audio_streams)
        )
        audio_stream = audio_streams[0] if audio_streams else None
        format_info = payload.get("format") or {}
        try:
            duration = float(format_info.get("duration", 0))
            width = int(video_stream.get("width", 0))
            height = int(video_stream.get("height", 0))
        except (TypeError, ValueError) as exc:
            raise VideoProbeError("ffprobeのメタデータが不正です") from exc
        if not math.isfinite(duration) or duration <= 0 or width <= 0 or height <= 0:
            raise VideoProbeError("動画の長さまたは解像度を取得できません")

        try:
            size = int(format_info.get("size") or video_path.stat().st_size)
        except (TypeError, ValueError, OSError):
            size = video_path.stat().st_size
        fps = (_positive_number(video_stream.get("avg_frame_rate"))
               or _positive_number(video_stream.get("r_frame_rate")))
        return VideoMetadata(
            path=video_path,
            duration_sec=duration,
            width=width,
            height=height,
            fps=fps,
            video_codec=str(video_stream.get("codec_name") or "unknown"),
            audio_codec=(
                str(audio_stream.get("codec_name") or "unknown") if audio_stream else None
            ),
            has_audio=bool(audio_tracks),
            file_size=max(0, size),
            audio_tracks=audio_tracks,
            video_start_sec=_positive_number(video_stream.get("start_time")),
            video_duration_sec=_positive_number(video_stream.get("duration")) or None,
            container_start_sec=_finite_number(format_info.get("start_time")),
        )

    def extract_frames(
        self,
        path: Path,
        timestamps_sec: Sequence[float],
        output_dir: Path,
        *,
        max_frames: int = 600,
        jpeg_quality: int = 92,
        max_dimension: int | None = 1600,
        metadata: VideoMetadata | None = None,
        cancel_event: Event | None = None,
    ) -> list[FrameSample]:
        with timing_stage("decode"):
            return self._extract_frames(
                path,
                timestamps_sec,
                output_dir,
                max_frames=max_frames,
                jpeg_quality=jpeg_quality,
                max_dimension=max_dimension,
                metadata=metadata,
                cancel_event=cancel_event,
            )

    def _extract_frames(
        self,
        path: Path,
        timestamps_sec: Sequence[float],
        output_dir: Path,
        *,
        max_frames: int = 600,
        jpeg_quality: int = 92,
        max_dimension: int | None = 1600,
        metadata: VideoMetadata | None = None,
        cancel_event: Event | None = None,
    ) -> list[FrameSample]:
        video_path = self._require_video(path)
        if cancel_event is not None and cancel_event.is_set():
            raise VideoCancelled("フレーム抽出がキャンセルされました")
        if len(timestamps_sec) > max_frames:
            raise ValueError(f"1回の抽出上限を超えています（最大 {max_frames} フレーム）")
        if not timestamps_sec:
            return []
        if metadata is None:
            metadata = self.probe(video_path, cancel_event=cancel_event)
        elif Path(metadata.path).expanduser().resolve() != video_path:
            raise ValueError("メタデータの動画パスが入力動画と一致しません")
        times: list[float] = []
        for value in timestamps_sec:
            point = float(value)
            if not math.isfinite(point) or point < 0:
                raise ValueError("フレーム時刻は0以上の有限値で指定してください")
            times.append(min(point, metadata.presentation_end_sec))

        cv2_module: Any = self._cv2
        if cv2_module is None:
            try:
                import cv2 as imported_cv2
            except ImportError as exc:
                raise RuntimeError("OpenCVがインストールされていません") from exc
            cv2_module = imported_cv2
        capture_factory = self._capture_factory or cv2_module.VideoCapture
        # Custom capture backends retain their own timestamp contract (used by tests).
        pts = (self.presentation_times(video_path, cancel_event=cancel_event)
               if self._capture_factory is None else ())
        output = Path(output_dir).expanduser().resolve()
        output.mkdir(parents=True, exist_ok=True)
        capture = capture_factory(str(video_path))
        if not capture.isOpened():
            capture.release()
            raise RuntimeError(f"OpenCVで動画を開けません: {video_path}")

        samples: list[FrameSample] = []
        staged_paths: list[tuple[Path, Path, float]] = []
        identities: list[dict[str, Any]] = []
        staging_dir = output / f".frames-{uuid.uuid4().hex}.staging"
        staging_dir.mkdir(parents=False, exist_ok=False)
        partial: Path | None = None
        try:
            for index, timestamp in enumerate(times):
                if cancel_event is not None and cancel_event.is_set():
                    raise VideoCancelled("フレーム抽出がキャンセルされました")
                if pts:
                    right = min(bisect_left(pts, timestamp), len(pts) - 1)
                    selected = min({max(0, right - 1), right},
                                   key=lambda i: (abs(pts[i] - timestamp), i))
                    next_frame = int(capture.get(cv2_module.CAP_PROP_POS_FRAMES))
                    if 0 <= selected - next_frame <= 120:
                        # Nearby samples decode forward; repeated keyframe seeks
                        # otherwise decode the same GOP hundreds of times.
                        for _ in range(selected - next_frame):
                            if cancel_event is not None and cancel_event.is_set():
                                raise VideoCancelled("フレーム抽出がキャンセルされました")
                            if not capture.grab():
                                raise VideoProbeError("フレームを順次デコードできません")
                    elif not capture.set(cv2_module.CAP_PROP_POS_FRAMES, selected):
                        raise VideoProbeError("指定フレームへシークできません")
                else:
                    capture.set(cv2_module.CAP_PROP_POS_MSEC, timestamp * 1000.0)
                ok, frame = capture.read()
                if cancel_event is not None and cancel_event.is_set():
                    raise VideoCancelled("フレーム抽出がキャンセルされました")
                if not ok or frame is None:
                    continue
                shape = getattr(frame, "shape", None)
                if (
                    max_dimension is not None
                    and max_dimension > 0
                    and isinstance(shape, tuple)
                    and len(shape) >= 2
                    and max(int(shape[0]), int(shape[1])) > max_dimension
                    and hasattr(cv2_module, "resize")
                ):
                    height, width = int(shape[0]), int(shape[1])
                    scale = max_dimension / max(height, width)
                    resized = (max(1, round(width * scale)), max(1, round(height * scale)))
                    frame = cv2_module.resize(
                        frame,
                        resized,
                        interpolation=getattr(cv2_module, "INTER_AREA", 3),
                    )
                frame_index = int(capture.get(cv2_module.CAP_PROP_POS_FRAMES)) - 1
                fps = float(capture.get(cv2_module.CAP_PROP_FPS) or metadata.fps or 0)
                if pts:
                    if frame_index < 0 or frame_index >= len(pts):
                        raise VideoProbeError("デコードフレームとPTSの対応が不正です")
                    actual_time = pts[frame_index]
                else:
                    actual_time = frame_index / fps if frame_index >= 0 and fps > 0 else timestamp
                target = output / f"frame_{index:05d}_{actual_time:010.3f}.jpg"
                staged = staging_dir / target.name
                partial = staging_dir / f".{target.stem}.{uuid.uuid4().hex}.partial.jpg"
                written = bool(
                    cv2_module.imwrite(
                        str(partial),
                        frame,
                        [cv2_module.IMWRITE_JPEG_QUALITY, max(50, min(100, jpeg_quality))],
                    )
                )
                if not written:
                    raise RuntimeError(f"フレームを書き込めません: {target}")
                if cancel_event is not None and cancel_event.is_set():
                    raise VideoCancelled("フレーム抽出がキャンセルされました")
                partial.replace(staged)
                partial = None
                staged_paths.append((staged, target, max(0.0, actual_time)))
                identity: dict[str, Any] = {}
                source_stat = video_path.stat()
                tick_cache = self._tick_cache
                if (pts and tick_cache is not None and tick_cache[0] == (
                    str(video_path), source_stat.st_size, source_stat.st_mtime_ns,
                )):
                    identity = {
                        'source_pts_ticks': tick_cache[1][frame_index],
                        'source_time_base': tick_cache[2],
                        'source_video_sha256': tick_cache[3],
                        'source_image_sha256': hashlib.sha256(staged.read_bytes()).hexdigest(),
                    }
                identities.append(identity)
            self._publish_staged_frames(staged_paths, cancel_event)
            samples = [
                FrameSample(time_sec=time_sec, path=target, **identity)
                for (_, target, time_sec), identity in zip(staged_paths, identities, strict=True)
            ]
        except BaseException:
            if partial is not None:
                try:
                    partial.unlink(missing_ok=True)
                except OSError as exc:
                    LOGGER.warning("Frame temporary cleanup failed for %s: %s", partial, exc)
            raise
        finally:
            capture.release()
            self._best_effort_remove_tree(staging_dir)
        return samples

    @staticmethod
    def _publish_staged_frames(
        staged_paths: list[tuple[Path, Path, float]], cancel_event: Event | None
    ) -> None:
        """Publish a complete frame batch, restoring every prior target on failure."""

        backups: list[tuple[Path, Path]] = []
        published: list[Path] = []
        try:
            for staged, target, _time_sec in staged_paths:
                if cancel_event is not None and cancel_event.is_set():
                    raise VideoCancelled("フレーム抽出がキャンセルされました")
                if target.exists():
                    backup = target.with_name(f".{target.name}.{uuid.uuid4().hex}.backup")
                    target.replace(backup)
                    backups.append((target, backup))
                staged.replace(target)
                published.append(target)
                if cancel_event is not None and cancel_event.is_set():
                    raise VideoCancelled("フレーム抽出がキャンセルされました")
        except BaseException:
            for target in published:
                try:
                    target.unlink(missing_ok=True)
                except OSError as exc:
                    LOGGER.warning("Frame rollback could not remove %s: %s", target, exc)
            for target, backup in reversed(backups):
                if backup.exists():
                    try:
                        backup.replace(target)
                    except OSError as exc:
                        LOGGER.warning("Frame rollback could not restore %s: %s", target, exc)
            raise
        else:
            for _target, backup in backups:
                try:
                    backup.unlink(missing_ok=True)
                except OSError as exc:
                    LOGGER.warning("Superseded frame cleanup failed for %s: %s", backup, exc)

    @staticmethod
    def _best_effort_remove_tree(path: Path) -> None:
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            LOGGER.warning("Frame staging cleanup failed for %s: %s", path, exc)
