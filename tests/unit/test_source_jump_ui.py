"""Playing the source recording from a stored evaluation time (needs PySide6; offscreen)."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtMultimedia import QMediaPlayer  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from valorant_ai_coach.settings import AppSettings, SettingsStore  # noqa: E402
from valorant_ai_coach.ui.backend import BackendFacade  # noqa: E402
from valorant_ai_coach.ui.main_window import MainWindow  # noqa: E402
from valorant_ai_coach.video import AudioTrackMetadata  # noqa: E402

Status = QMediaPlayer.MediaStatus


class MemoryCredentials:
    def get_password(self, _service: str, _username: str) -> str | None:
        return None

    def set_password(self, _service: str, _username: str, _password: str) -> None:
        return None


class FakePlayer:
    """The part of QMediaPlayer that playback uses, with the state set by the test."""

    def __init__(self, *, length_ms: int = 60_000, seekable: bool = True) -> None:
        self.status = Status.NoMedia
        self.length_ms, self.seekable = length_ms, seekable
        self.sources: list[Path] = []
        self.positions: list[int] = []
        self.active_tracks: list[int] = []
        self.playing = False

    def setVideoOutput(self, _output: object) -> None: ...  # noqa: N802

    def setSource(self, source: object) -> None:  # noqa: N802
        self.sources.append(Path(source.toLocalFile()))  # type: ignore[attr-defined]
        self.status = Status.LoadingMedia

    def setPosition(self, position: int) -> None:  # noqa: N802
        self.positions.append(position)

    def mediaStatus(self) -> Status:  # noqa: N802
        return self.status

    def duration(self) -> int:
        return self.length_ms

    def isSeekable(self) -> bool:  # noqa: N802
        return self.seekable

    def audioTracks(self) -> list[int]:  # noqa: N802
        return [0, 1]

    def setActiveAudioTrack(self, index: int) -> None:  # noqa: N802
        self.active_tracks.append(index)

    def play(self) -> None:
        self.playing = True

    def stop(self) -> None:
        self.playing = False


@pytest.fixture
def window(tmp_path: Path) -> Iterator[MainWindow]:
    app = QApplication.instance() or QApplication([])
    store = SettingsStore(tmp_path / "settings.json", credential_backend=MemoryCredentials())
    store.save(AppSettings.defaults(tmp_path / "data"))
    value = MainWindow(BackendFacade(store))
    yield value
    value.close()
    value.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def prepare(window: MainWindow, tmp_path: Path, player: FakePlayer, first_sec: float = 0.0) -> Path:
    """A result whose recording exists and has already been probed."""
    source = tmp_path / "match.mp4"
    source.write_bytes(b"video")
    window._result_source_path = str(source)
    window._audio_track_cache[source.resolve()] = ()
    window._container_starts[source.resolve()] = first_sec
    window.player = player  # type: ignore[assignment]
    return source.resolve()


def opened(window: MainWindow, player: FakePlayer) -> None:
    player.status = Status.LoadedMedia
    window._media_status_changed(Status.LoadedMedia)


def test_it_seeks_only_after_the_recording_has_opened(window: MainWindow, tmp_path: Path) -> None:
    player = FakePlayer()
    source = prepare(window, tmp_path, player)
    window._play_source_at(30.1234)
    assert player.sources == [source] and player.positions == [] and not player.playing
    opened(window, player)
    assert player.positions == [30123] and player.playing
    assert window.result_video_area.currentWidget() is window.result_player
    assert window.result_media_label.text() == "元動画を 00:30 から再生しています"
    window._replay()
    assert player.positions == [30123, 30123]
    window._media_status_changed(Status.BufferedMedia)
    assert len(player.positions) == 2  # one press moves once

    window._play_source_at(45.0)
    assert player.sources == [source] and player.positions[-1] == 45000  # not opened again


def test_the_position_counts_from_the_first_timestamp_of_the_file(
    window: MainWindow, tmp_path: Path
) -> None:
    player = FakePlayer()
    prepare(window, tmp_path, player, first_sec=2.977)
    window._play_source_at(8.5)
    opened(window, player)
    assert player.positions == [5523]


def test_the_status_of_the_clip_being_left_does_not_move_the_clip(
    window: MainWindow, tmp_path: Path
) -> None:
    player = FakePlayer()
    source = prepare(window, tmp_path, player)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"clip")
    window._audio_track_cache[clip.resolve()] = ()
    window._play_clip(str(clip))
    opened(window, player)
    player.stop = lambda: window._media_status_changed(Status.LoadedMedia)  # type: ignore
    window._play_source_at(12.0)
    assert player.positions == []
    opened(window, player)
    assert player.sources == [clip.resolve(), source] and player.positions == [12000]


def test_playing_a_clip_drops_a_jump_that_has_not_finished(
    window: MainWindow, tmp_path: Path
) -> None:
    player = FakePlayer()
    prepare(window, tmp_path, player)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"clip")
    window._audio_track_cache[clip.resolve()] = ()
    window._play_source_at(12.0)
    window._play_clip(str(clip))
    opened(window, player)
    assert player.positions == [] and not window._source_open_timer.isActive()
    assert window.result_media_label.text() == "根拠クリップを再生しています"
    assert window.replay_button.text() == "先頭から"


def test_the_saved_audio_track_is_used_for_the_source_too(
    window: MainWindow, tmp_path: Path
) -> None:
    window.backend.set_preferred_audio_track_index(2)
    player = FakePlayer()
    source = prepare(window, tmp_path, player)
    window._audio_track_cache[source] = (
        AudioTrackMetadata(1, "aac", None, "game", True),
        AudioTrackMetadata(2, "aac", None, "voice", False),
    )
    window._play_source_at(12.0)
    opened(window, player)
    assert player.active_tracks == [1] and window.result_audio_track.currentData() == 2


def test_a_missing_recording_is_explained_and_the_clip_keeps_playing(
    window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    player = FakePlayer()
    source = prepare(window, tmp_path, player)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"clip")
    window._audio_track_cache[clip.resolve()] = ()
    window._play_clip(str(clip))
    source.unlink()
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, title, text: shown.append((title, text)))
    window._play_source_at(12.0)
    assert [title for title, _ in shown] == ["元動画を再生できません"]
    assert "見つかりません" in shown[0][1] and str(tmp_path) not in shown[0][1]
    assert player.playing and player.sources == [clip.resolve()]


def test_a_time_after_the_end_is_explained(window: MainWindow, tmp_path: Path) -> None:
    player = FakePlayer(length_ms=10_000)
    prepare(window, tmp_path, player)
    window._play_source_at(75.0)
    opened(window, player)
    assert player.positions == [] and not player.playing
    assert window.result_video_area.currentWidget() is window.result_video_note
    assert "元動画に 01:15 の場面がありません" in window.result_video_note.text()
    window._replay()
    assert player.playing
    assert window.result_video_area.currentWidget() is window.result_player


def test_a_recording_that_cannot_seek_is_explained(window: MainWindow, tmp_path: Path) -> None:
    player = FakePlayer(seekable=False)
    prepare(window, tmp_path, player)
    window._play_source_at(5.0)
    opened(window, player)
    assert player.positions == []
    assert "途中の場面から再生できません" in window.result_video_note.text()


def test_an_error_while_opening_is_explained(window: MainWindow, tmp_path: Path) -> None:
    player = FakePlayer()
    prepare(window, tmp_path, player)
    window._play_source_at(5.0)
    window._media_error(QMediaPlayer.Error.FormatError, "")
    assert "元動画を再生できませんでした" in window.result_video_note.text()
    opened(window, player)
    assert player.positions == []


def test_a_player_that_never_opens_the_recording_is_given_up(
    window: MainWindow, tmp_path: Path
) -> None:
    player = FakePlayer()
    prepare(window, tmp_path, player)
    window._play_source_at(5.0)
    assert window._source_open_timer.isActive()
    window._source_open_timed_out()
    assert "元動画を開けませんでした" in window.result_video_note.text()
    assert window._pending_jump is None


def test_without_file_information_it_still_plays_and_says_the_place_may_be_off(
    window: MainWindow, tmp_path: Path
) -> None:
    player = FakePlayer()
    source = prepare(window, tmp_path, player)
    del window._container_starts[source]
    window._play_source_at(5.0)
    opened(window, player)
    assert player.positions == [5000]
    assert "位置がずれることがあります" in window.result_media_label.text()


def wait_until(condition: Callable[[], bool], seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.01)
    assert condition()


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs FFmpeg"
)
def test_a_real_recording_that_starts_late_is_opened_at_the_stored_time(
    window: MainWindow, tmp_path: Path
) -> None:
    source = tmp_path / "late.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=160x90:r=10:d=12",
         "-c:v", "mpeg4", "-g", "10", "-output_ts_offset", "3", str(source)],
        check=True, timeout=60,
    )
    window._result_source_path = str(source)
    window._play_source_at(8.5)
    wait_until(lambda: window._pending_jump is None)
    assert window._container_starts[source.resolve()] == pytest.approx(3.0, abs=0.05)
    assert window.result_media_label.text() == "元動画を 00:08 から再生しています"
    assert window._replay_position == pytest.approx(5500, abs=50)
    wait_until(lambda: window.player.position() >= 5400)
    window.player.stop()
    wait_until(lambda: window.audio_probe_worker is None)
