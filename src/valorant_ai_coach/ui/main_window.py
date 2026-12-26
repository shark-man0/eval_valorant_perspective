from __future__ import annotations

import logging
import os
import threading
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from valorant_ai_coach.observability.sanitize import sanitize_text
from valorant_ai_coach.rules.selector import DEFAULT_DISPLAY_LIMIT

from .non_video_dialog import NonVideoDialog
from .settings_dialog import SettingsDialog
from .view_model import (
    clip_status,
    display_count_note,
    filter_evaluations,
    format_clock,
    format_match_summary,
    history_label,
    initial_label_filter,
    limit_per_round,
    local_time_text,
    result_video_note,
    status_text,
    time_range_text,
)
from .wording import unscored_reason_text
from .workers import AnalysisWorker, VideoProbeWorker

LOGGER = logging.getLogger(__name__)

# How long to wait for the source recording to open before saying that it did not.
SOURCE_OPEN_TIMEOUT_MS = 15_000


class _AudioProbeSignals(QObject):
    completed = Signal(str, object)
    failed = Signal(str, str)
    cancelled = Signal(str)


class _AudioProbeWorker(QRunnable):
    """Read audio stream descriptors without blocking the Qt event loop."""

    def __init__(self, backend: Any, video_path: Path, request_id: str) -> None:
        super().__init__()
        self.backend = backend
        self.video_path = Path(video_path)
        self.request_id = request_id
        self.cancel_event = threading.Event()
        self.signals = _AudioProbeSignals()

    def cancel(self) -> None:
        self.cancel_event.set()

    @Slot()
    def run(self) -> None:
        try:
            metadata = self.backend.probe_video(
                self.video_path,
                cancel_event=self.cancel_event,
            )
            if self.cancel_event.is_set():
                self.signals.cancelled.emit(self.request_id)
            else:
                self.signals.completed.emit(self.request_id, metadata)
        except InterruptedError:
            self.signals.cancelled.emit(self.request_id)
        except Exception as exc:
            if self.cancel_event.is_set():
                self.signals.cancelled.emit(self.request_id)
            else:
                self.signals.failed.emit(self.request_id, str(exc))


class MainWindow(QMainWindow):
    def __init__(self, backend: Any) -> None:
        super().__init__()
        self.backend = backend
        self.video_path: Path | None = None
        self.worker: AnalysisWorker | None = None
        self.probe_worker: VideoProbeWorker | None = None
        self._probe_request_id: str | None = None
        self.audio_probe_worker: _AudioProbeWorker | None = None
        self._audio_probe_request_id: str | None = None
        self._audio_tracks: tuple[Any, ...] = ()
        self._audio_track_cache: dict[Path, tuple[Any, ...]] = {}
        self._current_media_path: Path | None = None
        self._pending_audio_track_index: int | None = None
        self._player_audio_source_ready = False
        # First timestamp of each probed file: the player counts its position from there.
        self._container_starts: dict[Path, float] = {}
        self._result_source_path = ""
        self._pending_jump: tuple[Path, float] | None = None
        self._source_open_timer = QTimer(self)
        self._source_open_timer.setSingleShot(True)
        self._source_open_timer.timeout.connect(self._source_open_timed_out)
        self._replay_position = 0
        self._audio_track_refresh_attempts = 0
        self._audio_track_combos: list[QComboBox] = []
        self._close_after_worker = False
        self._allow_close = False
        self._development_viewer: ThreadingHTTPServer | None = None
        self.current_evaluations: list[Any] = []
        self._current_match_id: str | None = None
        self.pool = QThreadPool.globalInstance()

        self.setWindowTitle("VALORANT AI Coach")
        self.setMinimumSize(960, 680)
        self.resize(1280, 840)
        self.setStyleSheet(self._style_sheet())

        self.audio = QAudioOutput(self)
        self.audio.setVolume(0.8)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.audio)
        self.player.positionChanged.connect(self._position_changed)
        self.player.durationChanged.connect(self._duration_changed)
        self.player.errorOccurred.connect(self._media_error)
        self.player.mediaStatusChanged.connect(self._media_status_changed)
        for signal_name in ("audioTracksChanged", "tracksChanged"):
            signal = getattr(self.player, signal_name, None)
            if signal is not None and hasattr(signal, "connect"):
                signal.connect(self._player_audio_tracks_changed)

        self.pages = QStackedWidget()
        self.home_page = self._build_home()
        self.progress_page = self._build_progress()
        self.results_page = self._build_results()
        self.pages.addWidget(self.home_page)
        self.pages.addWidget(self.progress_page)
        self.pages.addWidget(self.results_page)
        self.setCentralWidget(self.pages)

        settings_action = QAction("設定", self)
        settings_action.setShortcut("Ctrl+,")
        settings_action.triggered.connect(self._open_settings)
        self.menuBar().addAction(settings_action)
        tools_action = QAction("履歴・統計ツール", self)
        tools_action.triggered.connect(self._open_non_video_tools)
        self.menuBar().addAction(tools_action)
        timeline_action = QAction("開発用: 共通タイムライン", self)
        timeline_action.triggered.connect(self._open_development_timeline)
        self.menuBar().addAction(timeline_action)
        map_library_action = QAction("開発用: Map解析一覧", self)
        map_library_action.triggered.connect(self._open_map_library)
        self.menuBar().addAction(map_library_action)
        map_analysis_action = QAction("開発用: Map解析を実行", self)
        map_analysis_action.triggered.connect(self._open_map_analysis)
        self.menuBar().addAction(map_analysis_action)
        map_timeline_action = QAction("開発用: Map軌跡", self)
        map_timeline_action.triggered.connect(
            lambda: self._open_development_timeline(with_map=True)
        )
        self.menuBar().addAction(map_timeline_action)
        comparison_action = QAction("開発用: 試合横断比較", self)
        comparison_action.triggered.connect(self._open_development_comparison)
        self.menuBar().addAction(comparison_action)
        self.statusBar().showMessage("準備完了")
        self._load_history()
        self._show_page(self.home_page)

        if backend.startup_warning:
            QTimer.singleShot(
                0,
                lambda: QMessageBox.warning(
                    self,
                    "設定を一時的に無効化しました",
                    "保存された設定で初期化できなかったため、この起動中は安全なMock設定を"
                    f"使用します。設定画面で修正してください。\n\n{sanitize_text(backend.startup_warning)}",
                ),
            )

    def _build_home(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(24, 20, 24, 20)
        title = QLabel("VALORANT AI Coach")
        title.setObjectName("pageTitle")
        subtitle = QLabel("録画から、再現可能なGOOD・改善点と根拠クリップを作成します")
        subtitle.setObjectName("muted")
        root.addWidget(title)
        root.addWidget(subtitle)

        action_row = QHBoxLayout()
        self.select_button = QPushButton("録画を選択")
        self.select_button.clicked.connect(self._select_video)
        self.start_button = QPushButton("解析を開始")
        self.start_button.setObjectName("primaryButton")
        self.start_button.setEnabled(False)
        self.start_button.clicked.connect(self._start_analysis)
        self.resume_button = QPushButton("選択した解析を再開")
        self.resume_button.setEnabled(False)
        self.resume_button.clicked.connect(self._resume_selected_analysis)
        self.delete_button = QPushButton("選択した履歴を削除")
        self.delete_button.setEnabled(False)
        self.delete_button.clicked.connect(self._delete_selected_match)
        self.mode_label = QLabel()
        self.mode_label.setObjectName("modeBadge")
        self._refresh_mode_label()
        action_row.addWidget(self.select_button)
        action_row.addWidget(self.start_button)
        action_row.addWidget(self.resume_button)
        action_row.addWidget(self.delete_button)
        action_row.addWidget(self.mode_label)
        action_row.addStretch()
        root.addLayout(action_row)

        self.file_label = QLabel("MP4 / MKV / MOV / AVI / WebM を選択してください")
        self.file_label.setWordWrap(True)
        self.metadata_label = QLabel("")
        self.metadata_label.setObjectName("muted")
        self.metadata_label.setWordWrap(True)
        root.addWidget(self.file_label)
        root.addWidget(self.metadata_label)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        history_box = QWidget()
        history_layout = QVBoxLayout(history_box)
        history_layout.setContentsMargins(0, 0, 8, 0)
        history_layout.addWidget(QLabel("解析履歴（ダブルクリックで開く）"))
        self.history = QListWidget()
        self.history.itemDoubleClicked.connect(self._open_history_item)
        self.history.currentItemChanged.connect(self._history_selection_changed)
        history_layout.addWidget(self.history)
        splitter.addWidget(history_box)
        self.home_video = QVideoWidget()
        self.home_video.setMinimumHeight(280)
        splitter.addWidget(self.home_video)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([390, 810])
        root.addWidget(splitter, 1)

        controls = QHBoxLayout()
        play = QPushButton("再生 / 一時停止")
        play.clicked.connect(self._toggle_playback)
        self.home_seek = QSlider(Qt.Orientation.Horizontal)
        self.home_seek.sliderMoved.connect(self.player.setPosition)
        self.home_time = QLabel("00:00 / 00:00")
        self.home_audio_track = self._new_audio_track_combo()
        controls.addWidget(play)
        controls.addWidget(self.home_seek, 1)
        controls.addWidget(self.home_audio_track)
        controls.addWidget(self.home_time)
        root.addLayout(controls)
        return page

    def _build_progress(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(40, 40, 40, 40)
        title = QLabel("録画を解析しています")
        title.setObjectName("pageTitle")
        self.progress_text = QLabel("準備しています…")
        self.progress_text.setWordWrap(True)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_log = QListWidget()
        cancel = QPushButton("キャンセル")
        cancel.clicked.connect(self._cancel_analysis)
        root.addWidget(title)
        root.addWidget(self.progress_text)
        root.addWidget(self.progress_bar)
        root.addWidget(QLabel("処理ログ"))
        root.addWidget(self.progress_log, 1)
        root.addWidget(cancel, 0, Qt.AlignmentFlag.AlignLeft)
        return page

    def _build_results(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(20, 16, 20, 20)
        header = QHBoxLayout()
        back = QPushButton("← ホーム")
        back.clicked.connect(lambda: self._show_page(self.home_page))
        self.result_title = QLabel("解析結果")
        self.result_title.setObjectName("pageTitle")
        header.addWidget(back)
        header.addWidget(self.result_title)
        header.addStretch()
        self.export_result_button = QPushButton("レポート出力")
        self.export_result_button.clicked.connect(self._export_current_match)
        header.addWidget(self.export_result_button)
        root.addLayout(header)

        self.count_note = QLabel()
        self.count_note.setObjectName("muted")
        self.count_note.setWordWrap(True)
        self.count_note.setVisible(False)
        root.addWidget(self.count_note)
        self.result_diagnostics = QLabel()
        self.result_diagnostics.setWordWrap(True)
        self.result_diagnostics.setObjectName("muted")
        self.result_diagnostics.setTextFormat(Qt.TextFormat.PlainText)
        self.result_diagnostics.setVisible(False)
        root.addWidget(self.result_diagnostics)
        self.match_summary = QLabel()
        self.match_summary.setObjectName("muted")
        self.match_summary.setWordWrap(True)
        self.match_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.match_summary.setVisible(False)
        root.addWidget(self.match_summary)
        self.round_observations = QTreeWidget()
        self.round_observations.setObjectName("roundObservations")
        self.round_observations.setHeaderLabels(
            ["区間 / 観測時刻", "境界状態 / タイマー", "HP", "味方スコア", "敵スコア"]
        )
        self.round_observations.setMaximumHeight(240)
        self.round_observations.setVisible(False)
        root.addWidget(self.round_observations)

        filters = QHBoxLayout()
        self.label_filter = QComboBox()
        self.label_filter.addItem("評価（GOOD / 改善）", "scored")
        self.label_filter.addItem("GOOD", "good")
        self.label_filter.addItem("改善", "improve")
        self.label_filter.addItem("要確認（低信頼）", "review")
        self.label_filter.addItem("診断: UNSCORED", "unscored")
        self.label_filter.addItem("すべて", "all")
        self.category_filter = QComboBox()
        self.category_filter.addItem("すべてのカテゴリ", "all")
        self.round_filter = QComboBox()
        self.round_filter.addItem("すべてのラウンド", -1)
        self.label_filter.currentIndexChanged.connect(self._render_cards)
        self.category_filter.currentIndexChanged.connect(self._render_cards)
        self.round_filter.currentIndexChanged.connect(self._render_cards)
        filters.addWidget(QLabel("表示"))
        filters.addWidget(self.label_filter)
        filters.addWidget(self.category_filter)
        filters.addWidget(self.round_filter)
        filters.addStretch()
        root.addLayout(filters)

        content = QSplitter(Qt.Orientation.Horizontal)
        video_box = QWidget()
        video_layout = QVBoxLayout(video_box)
        self.result_player = QVideoWidget()
        self.result_player.setMinimumSize(420, 260)
        self.result_video_note = QLabel()
        self.result_video_note.setObjectName("videoNote")
        self.result_video_note.setWordWrap(True)
        self.result_video_note.setTextFormat(Qt.TextFormat.PlainText)
        self.result_video_note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.result_video_area = QStackedWidget()
        self.result_video_area.addWidget(self.result_video_note)
        self.result_video_area.addWidget(self.result_player)
        video_layout.addWidget(self.result_video_area, 1)
        self.result_media_label = QLabel()
        self.result_media_label.setObjectName("muted")
        self.result_media_label.setWordWrap(True)
        self.result_media_label.setTextFormat(Qt.TextFormat.PlainText)
        video_layout.addWidget(self.result_media_label)
        controls = QHBoxLayout()
        play = QPushButton("再生 / 一時停止")
        play.clicked.connect(self._toggle_playback)
        self.replay_button = QPushButton("先頭から")
        self.replay_button.clicked.connect(self._replay)
        self.result_seek = QSlider(Qt.Orientation.Horizontal)
        self.result_seek.sliderMoved.connect(self.player.setPosition)
        self.result_time = QLabel("00:00 / 00:00")
        self.result_audio_track = self._new_audio_track_combo()
        controls.addWidget(play)
        controls.addWidget(self.replay_button)
        controls.addWidget(self.result_seek, 1)
        controls.addWidget(self.result_audio_track)
        controls.addWidget(self.result_time)
        video_layout.addLayout(controls)
        content.addWidget(video_box)

        self.cards_container = QWidget()
        self.cards_layout = QVBoxLayout(self.cards_container)
        self.cards_layout.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.cards_container)
        content.addWidget(scroll)
        content.setSizes([570, 650])
        root.addWidget(content, 1)
        return page

    def _select_video(self) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self,
            "VALORANT録画を選択",
            "",
            "動画 (*.mp4 *.mkv *.mov *.avi *.webm);;すべてのファイル (*)",
        )
        if not selected:
            return
        if self.probe_worker is not None:
            self.probe_worker.cancel()
        if self.audio_probe_worker is not None:
            self.audio_probe_worker.cancel()
        self._audio_probe_request_id = None
        self._clear_audio_track_metadata()
        self._cancel_source_jump()
        self.player.stop()
        self._player_audio_source_ready = False
        self._current_media_path = None
        self.player.setSource(QUrl())
        selected_path = Path(selected)
        request_id = uuid.uuid4().hex
        self._probe_request_id = request_id
        self.video_path = None
        self.select_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.resume_button.setEnabled(False)
        self.delete_button.setEnabled(False)
        self.file_label.setText(str(selected_path))
        self.metadata_label.setText("動画メタデータを取得しています…")
        self.probe_worker = VideoProbeWorker(self.backend, selected_path, request_id)
        self.probe_worker.signals.completed.connect(self._on_probe_completed)
        self.probe_worker.signals.failed.connect(self._on_probe_failed)
        self.probe_worker.signals.cancelled.connect(self._on_probe_cancelled)
        self.pool.start(self.probe_worker)

    def _on_probe_completed(self, request_id: str, selected: str, metadata: Any) -> None:
        if request_id != self._probe_request_id:
            return
        self.probe_worker = None
        self._probe_request_id = None
        if self._finish_pending_close():
            return
        self.select_button.setEnabled(True)
        self._history_selection_changed(self.history.currentItem(), None)
        self.video_path = Path(selected)
        audio = "あり" if metadata.has_audio else "なし"
        self.metadata_label.setText(
            f"{metadata.width}×{metadata.height} / {metadata.fps:.2f} fps / "
            f"{metadata.duration_sec:.1f}秒 / {metadata.video_codec} / 音声 {audio} / "
            f"{metadata.file_size / (1024 * 1024):.1f} MB"
        )
        self.start_button.setEnabled(True)
        self.player.setVideoOutput(self.home_video)
        source = self.video_path.resolve()
        self._current_media_path = source
        self._audio_track_cache[source] = tuple(getattr(metadata, "audio_tracks", ()) or ())
        self._container_starts[source] = float(getattr(metadata, "container_start_sec", 0.0))
        self._player_audio_source_ready = False
        self.player.setSource(QUrl.fromLocalFile(str(self.video_path)))
        self._set_audio_track_metadata(self._audio_track_cache[source])

    def _on_probe_failed(self, request_id: str, message: str, details: str) -> None:
        if request_id != self._probe_request_id:
            return
        LOGGER.error("Video probe failed: %s\n%s", message, details)
        self.probe_worker = None
        self._probe_request_id = None
        self.video_path = None
        self._current_media_path = None
        self._clear_audio_track_metadata()
        self.start_button.setEnabled(False)
        self.metadata_label.setText("動画メタデータを取得できませんでした")
        if self._finish_pending_close():
            return
        self.select_button.setEnabled(True)
        self._history_selection_changed(self.history.currentItem(), None)
        QMessageBox.critical(self, "動画を開けません", sanitize_text(message))

    def _on_probe_cancelled(self, request_id: str) -> None:
        if request_id != self._probe_request_id:
            return
        self.probe_worker = None
        self._probe_request_id = None
        if self._finish_pending_close():
            return
        self.select_button.setEnabled(True)
        self._history_selection_changed(self.history.currentItem(), None)
        self.metadata_label.setText("動画メタデータ取得をキャンセルしました")

    def _start_analysis(self) -> None:
        if self.video_path is None:
            return
        self._launch_analysis(self.video_path)

    def _launch_analysis(
        self, video_path: Path, *, match_id: str | None = None, resume: bool = False
    ) -> None:
        if self.probe_worker is not None:
            return
        settings = self.backend.get_settings()
        if not settings.mock_ai and not self.backend.has_api_key():
            QMessageBox.warning(
                self,
                "APIキーが必要です",
                "設定画面でAPIキーを登録するか、Mock AIを有効にしてください。",
            )
            return
        self.player.pause()
        self._prepare_progress("動画前処理を開始しています…")
        self._show_page(self.progress_page)
        self.worker = AnalysisWorker(
            self.backend,
            video_path,
            match_id=match_id,
            resume=resume,
        )
        self.worker.signals.progress.connect(self._on_progress)
        self.worker.signals.completed.connect(self._on_completed)
        self.worker.signals.failed.connect(self._on_failed)
        self.worker.signals.cancelled.connect(self._on_cancelled)
        self.pool.start(self.worker)

    def _resume_selected_analysis(self) -> None:
        item = self.history.currentItem()
        if item is None:
            return
        match_id = str(item.data(Qt.ItemDataRole.UserRole))
        source_path = Path(str(item.data(Qt.ItemDataRole.UserRole + 2)))
        if not source_path.is_file():
            QMessageBox.warning(
                self,
                "解析を再開できません",
                f"元動画が見つかりません。\n{source_path.name}",
            )
            return
        self.video_path = source_path
        self.file_label.setText(str(source_path))
        self._launch_analysis(source_path, match_id=match_id, resume=True)

    def _cancel_analysis(self) -> None:
        if self.worker is not None:
            self.worker.cancel()
            self.progress_text.setText("安全な区切りでキャンセルしています…")

    def _prepare_progress(self, message: str) -> None:
        self.progress_bar.setValue(0)
        self.progress_text.setText(message)
        self.progress_log.clear()
        self.progress_log.addItem(f"  0%  {message}")

    def _on_progress(self, value: int, text: str) -> None:
        bounded = max(0, min(100, value))
        self.progress_bar.setValue(bounded)
        self.progress_text.setText(text)
        entry = f"{bounded:3d}%  {text}"
        last = self.progress_log.item(self.progress_log.count() - 1)
        if last is None or last.text() != entry:
            self.progress_log.addItem(entry)
            while self.progress_log.count() > 200:
                self.progress_log.takeItem(0)
            self.progress_log.scrollToBottom()

    def _on_completed(self, match_id: str) -> None:
        self.worker = None
        if self._finish_pending_close():
            return
        self._load_history()
        self._show_results(match_id)

    def _on_cancelled(self) -> None:
        self.worker = None
        if self._finish_pending_close():
            return
        self.statusBar().showMessage("解析をキャンセルしました")
        self._load_history()
        self._show_page(self.home_page)

    def _on_failed(self, message: str, details: str) -> None:
        LOGGER.error("Analysis failed: %s\n%s", message, details)
        self.worker = None
        if self._finish_pending_close():
            return
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Critical)
        dialog.setWindowTitle("解析に失敗しました")
        dialog.setText(sanitize_text(message))
        dialog.setInformativeText("設定、FFmpeg/FFprobe、ログを確認してください。")
        dialog.exec()
        self._load_history()
        self._show_page(self.home_page)

    def _load_history(self) -> None:
        self.history.clear()
        for match in self.backend.list_matches():
            metadata = match.get("metadata", {})
            duration = float(metadata.get("duration_sec", 0.0))
            label = (
                f"{history_label(metadata)}{local_time_text(str(match['created_at']))}\n"
                f"{Path(str(match['source_video_path'])).name}  "
                f"{duration:.0f}秒  [{status_text(str(match['status']))}]"
            )
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, str(match["match_id"]))
            item.setData(Qt.ItemDataRole.UserRole + 1, str(match["status"]))
            item.setData(Qt.ItemDataRole.UserRole + 2, str(match["source_video_path"]))
            self.history.addItem(item)
        self.resume_button.setEnabled(False)
        self.delete_button.setEnabled(False)

    def _history_selection_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if current is None or self.worker is not None or self.probe_worker is not None:
            self.resume_button.setEnabled(False)
            self.delete_button.setEnabled(False)
            return
        match_id = str(current.data(Qt.ItemDataRole.UserRole))
        self.delete_button.setEnabled(True)
        self.resume_button.setEnabled(self.backend.can_resume(match_id))

    def _delete_selected_match(self) -> None:
        if self.worker is not None or self.probe_worker is not None:
            return
        item = self.history.currentItem()
        if item is None:
            return
        match_id = str(item.data(Qt.ItemDataRole.UserRole))
        source_path = Path(str(item.data(Qt.ItemDataRole.UserRole + 2)))
        answer = QMessageBox.question(
            self,
            "解析履歴を削除しますか",
            (
                f"{source_path.name} の解析結果、根拠フレーム、生成クリップを削除します。\n"
                "元の録画ファイルは削除しません。この操作は取り消せません。"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.player.stop()
        try:
            self.backend.delete_match(match_id)
        except Exception as exc:
            LOGGER.exception("Could not delete match %s", match_id)
            QMessageBox.critical(self, "解析履歴を削除できません", sanitize_text(str(exc)))
            return
        self.current_evaluations = []
        self._load_history()
        self.statusBar().showMessage("解析履歴を削除しました（元動画は保持されています）", 8000)

    def _open_history_item(self, item: QListWidgetItem) -> None:
        self._show_results(str(item.data(Qt.ItemDataRole.UserRole)))

    def _show_results(self, match_id: str) -> None:
        try:
            result = self.backend.get_match_result(match_id)
        except Exception as exc:
            LOGGER.exception("Could not open match result %s", match_id)
            QMessageBox.critical(self, "解析結果を開けません", sanitize_text(str(exc)))
            return
        self._cancel_source_jump()
        self.player.stop()
        self._player_audio_source_ready = False
        self._current_media_path = None
        self.player.setSource(QUrl())
        if self.audio_probe_worker is not None:
            self.audio_probe_worker.cancel()
        self._audio_probe_request_id = None
        self._clear_audio_track_metadata()
        self._current_match_id = match_id
        display_evaluations = getattr(result, "display_evaluations", None)
        self.current_evaluations = list(
            result.evaluations if display_evaluations is None else display_evaluations
        )
        self.current_round_partitions = getattr(result, "round_partitions", ())
        context = [
            value
            for value in (
                "試験中の解析" if getattr(result, "experimental", False) else None,
                f"Map: {result.map_name}"
                if result.map_name not in {None, "", "unknown"} else None,
                f"Agent: {result.player_agent}"
                if result.player_agent not in {None, "", "unknown"} else None,
                "一部のラウンドまたはクリップで失敗"
                if result.status == "partial"
                else None,
                "解析に失敗（履歴から再開可能）"
                if result.status == "failed"
                else None,
            )
            if value
        ]
        suffix = f" — {' / '.join(context)}" if context else ""
        self.result_title.setText(
            f"GOOD {result.good_count} / 改善 {result.improve_count} / "
            f"UNSCORED {result.unscored_count}"
            f"（画面表示 {len(self.current_evaluations)} / 保存 {len(result.evaluations)}）{suffix}"
        )
        count_note = display_count_note(len(self.current_evaluations), len(result.evaluations))
        self.count_note.setText(count_note)
        self.count_note.setVisible(bool(count_note))
        self._result_source_path = str(result.source_video_path)
        self._set_replay_position(0)
        shown = (*result.evaluations, *self.current_evaluations)
        self._show_video_note(result_video_note(
            has_clips=any(item.clip_path or item.example_clips for item in shown),
            has_jumps=any(item.source_jumps for item in shown),
            source_found=self._source_problem() is None,
        ))
        diagnostics = getattr(result, "diagnostics", ())
        self.result_diagnostics.setText("\n".join(diagnostics[:8]))
        self.result_diagnostics.setVisible(bool(diagnostics))
        summary = format_match_summary(
            getattr(result, "match_aggregation", None),
            getattr(result, "match_aggregation_error", None),
        )
        self.match_summary.setText(sanitize_text(summary))
        self.match_summary.setVisible(bool(summary))
        self.category_filter.blockSignals(True)
        self.round_filter.blockSignals(True)
        self.category_filter.clear()
        self.category_filter.addItem("すべてのカテゴリ", "all")
        for category in sorted({item.category for item in result.evaluations}):
            self.category_filter.addItem(category, category)
        self.round_filter.clear()
        partitions = {item.round_no: item for item in self.current_round_partitions}
        has_practical = any(item.is_practical for item in partitions.values())
        self.round_filter.addItem("すべての区間" if has_practical else "すべてのラウンド", -1)
        for round_no in sorted(
            {item.round_no for item in result.evaluations if item.round_no is not None}
            | {item.round_no for item in self.current_round_partitions}
        ):
            partition = partitions.get(round_no)
            label = "区間" if partition is not None and partition.is_practical else "ラウンド"
            self.round_filter.addItem(f"{label} {round_no}", round_no)
        self.category_filter.blockSignals(False)
        self.round_filter.blockSignals(False)
        self.label_filter.setCurrentIndex(max(0, self.label_filter.findData(
            initial_label_filter(self.current_evaluations)
        )))
        self._render_cards()
        self._show_page(self.results_page)

    def _render_round_observations(self) -> None:
        self.round_observations.clear()
        selected = self.round_filter.currentData()
        statuses = {"confirmed": "確定", "provisional": "暫定", "unknown": "不明"}
        for partition in getattr(self, "current_round_partitions", ()):
            if selected not in (None, -1, partition.round_no):
                continue
            uncertain = any(status != "confirmed" for status in
                            (partition.start_status, partition.end_status))
            label = "暫定区間" if uncertain else "区間"
            item = QTreeWidgetItem([
                f"{label} {partition.round_no}："
                f"{partition.start_sec:.3f}–{partition.end_sec:.3f}秒",
                f"開始:{statuses.get(partition.start_status, '不明')} / "
                f"終了:{statuses.get(partition.end_status, '不明')}",
            ])
            item.setToolTip(0, "境界未確定のため採点保留" if uncertain else "正式境界を検出")
            for observation in partition.observations:
                item.addChild(QTreeWidgetItem([
                    f"{observation.time_sec:.3f}秒", observation.timer_display or "—",
                    "—" if observation.hp is None else str(observation.hp),
                    "—" if observation.score_ally is None else str(observation.score_ally),
                    "—" if observation.score_enemy is None else str(observation.score_enemy),
                ]))
            self.round_observations.addTopLevelItem(item)
        for column in (0, 1):
            self.round_observations.resizeColumnToContents(column)
        self.round_observations.setVisible(self.round_observations.topLevelItemCount() > 0)

    def _render_cards(self) -> None:
        self._render_round_observations()
        while self.cards_layout.count() > 1:
            child = self.cards_layout.takeAt(0)
            if child is not None and (widget := child.widget()) is not None:
                widget.deleteLater()
        label_filter = self.label_filter.currentData()
        category = self.category_filter.currentData()
        round_no = self.round_filter.currentData()
        displayed = 0
        # Every evaluation is stored and exported; the view shows the first ones per Round.
        backend = getattr(self, "backend", None)
        limit = int(getattr(backend, "display_rules_per_round", DEFAULT_DISPLAY_LIMIT))
        shown, hidden = limit_per_round(
            filter_evaluations(
                self.current_evaluations,
                label=label_filter,
                category=category,
                round_no=round_no,
            ),
            limit,
        )
        for evaluation in shown:
            self.cards_layout.insertWidget(
                self.cards_layout.count() - 1, self._evaluation_card(evaluation)
            )
            displayed += 1
        if hidden:
            rest = "、".join(
                f"Round {number} は {count} 件" for number, count in sorted(hidden.items())
            )
            note = QLabel(
                f"Roundごとに{limit}件まで表示しています。ほかに{rest}あります"
                "（保存済みで、JSON出力に含まれます）。"
            )
            note.setObjectName("muted")
            note.setWordWrap(True)
            self.cards_layout.insertWidget(self.cards_layout.count() - 1, note)
        if displayed == 0:
            empty = QLabel("この条件に一致する評価はありません。")
            empty.setObjectName("muted")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.cards_layout.insertWidget(0, empty)

    def _evaluation_card(self, evaluation: Any) -> QWidget:
        card = QFrame()
        card.setObjectName("evaluationCard")
        card.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(card)
        colors = {"good": "#58d68d", "improve": "#ffb454", "unscored": "#9ca3af"}
        names = {"good": "GOOD", "improve": "IMPROVE", "unscored": "UNSCORED"}
        head = QLabel(f"{names[evaluation.label]}  {evaluation.title}")
        head.setStyleSheet(f"font-size: 17px; font-weight: 700; color: {colors[evaluation.label]};")
        layout.addWidget(head)
        round_text = f"Round {evaluation.round_no}" if evaluation.round_no else "Match"
        related = (
            f" / 関連: {', '.join(evaluation.related_rule_ids)}"
            if evaluation.related_rule_ids
            else ""
        )
        meta = QLabel(
            f"{evaluation.rule_id}{related} / {evaluation.category} / {round_text} / "
            f"{evaluation.decision_source}"
            + ("" if evaluation.confidence is None else f" / 信頼度 {evaluation.confidence:.0%}")
        )
        meta.setObjectName("muted")
        meta.setWordWrap(True)
        layout.addWidget(meta)
        fact_text = "、".join(evaluation.fact_names) or f"{len(evaluation.fact_refs)}件"
        provenance = [
            line
            for line in (
                f"該当時刻: {time_range_text(evaluation.time_range)}"
                if evaluation.time_range
                else None,
                f"使った事実: {fact_text}"
                if evaluation.fact_refs
                else None,
                clip_status(evaluation),
            )
            if line
        ]
        provenance_label = QLabel(" / ".join(provenance))
        provenance_label.setObjectName("muted")
        provenance_label.setWordWrap(True)
        if evaluation.fact_refs:
            provenance_label.setToolTip("Fact ID: " + ", ".join(evaluation.fact_refs))
        layout.addWidget(provenance_label)
        if evaluation.needs_review:
            review = QLabel("要確認: 信頼度0.75未満の参考評価です")
            review.setObjectName("reviewBadge")
            layout.addWidget(review)
        situation = QLabel(f"状況: {evaluation.situation}")
        situation.setWordWrap(True)
        layout.addWidget(situation)
        if evaluation.evidence:
            evidence = QLabel("根拠:\n" + "\n".join(f"• {line}" for line in evaluation.evidence))
            evidence.setWordWrap(True)
            layout.addWidget(evidence)
        reason = QLabel(f"理由: {evaluation.reason}")
        reason.setWordWrap(True)
        layout.addWidget(reason)
        if evaluation.improvement:
            improvement = QLabel(f"次回: {evaluation.improvement}")
            improvement.setWordWrap(True)
            improvement.setObjectName("improvement")
            layout.addWidget(improvement)
        if evaluation.missing_information:
            missing = QLabel(
                "不足情報:\n" + "\n".join(f"• {line}" for line in evaluation.missing_information)
            )
            missing.setWordWrap(True)
            layout.addWidget(missing)
        if evaluation.unscored_reason_code:
            code = QLabel(
                f"採点しなかった理由: {unscored_reason_text(evaluation.unscored_reason_code)}"
            )
            code.setObjectName("muted")
            code.setWordWrap(True)
            code.setToolTip(f"診断コード: {evaluation.unscored_reason_code}")
            layout.addWidget(code)
        if evaluation.requires_round_context:
            context = QLabel("この評価は短いクリップだけでなくラウンド全体の文脈を参照しています")
            context.setWordWrap(True)
            context.setObjectName("muted")
            layout.addWidget(context)
        if (
            hasattr(self, "backend")
            and callable(getattr(self.backend, "get_feedback", None))
            and evaluation.evaluation_id
        ):
            try:
                stored_feedback = self.backend.get_feedback(evaluation.evaluation_id) or {}
            except Exception:
                LOGGER.warning("Could not read evaluation feedback", exc_info=True)
                stored_feedback = {}
            feedback_row = QHBoxLayout()
            verdict = QComboBox()
            for name, verdict_code in (
                ("未登録・削除", ""), ("妥当", "valid"),
                ("不適切", "inappropriate"), ("判断保留", "pending")
            ):
                verdict.addItem(name, verdict_code)
            selected = verdict.findData(stored_feedback.get("verdict", ""))
            if selected >= 0:
                verdict.setCurrentIndex(selected)
            memo = QLineEdit(str(stored_feedback.get("memo", "")))
            memo.setMaxLength(4000)
            memo.setPlaceholderText("評価へのメモ（元のAI評価は変更されません）")
            save = QPushButton("意見を保存")
            save.clicked.connect(
                lambda _checked=False, identity=evaluation.evaluation_id,
                select=verdict, note=memo:
                self._save_card_feedback(identity, str(select.currentData()), note.text())
            )
            feedback_row.addWidget(verdict)
            feedback_row.addWidget(memo, 1)
            feedback_row.addWidget(save)
            layout.addLayout(feedback_row)
        if evaluation.clip_path:
            play = QPushButton("根拠クリップを再生")
            play.clicked.connect(
                lambda _checked=False, path=evaluation.clip_path: self._play_clip(path)
            )
            layout.addWidget(play, 0, Qt.AlignmentFlag.AlignLeft)
        for text, clip_path in getattr(evaluation, "example_clips", ()):
            example = QPushButton(text)
            example.clicked.connect(
                lambda _checked=False, path=clip_path: self._play_clip(path)
            )
            layout.addWidget(example, 0, Qt.AlignmentFlag.AlignLeft)
        for jump in evaluation.source_jumps:
            show = QPushButton(jump.text)
            show.clicked.connect(
                lambda _checked=False, moment=jump.time_sec: self._play_source_at(moment)
            )
            layout.addWidget(show, 0, Qt.AlignmentFlag.AlignLeft)
        return card

    def _save_card_feedback(self, evaluation_id: str, verdict: str, memo: str) -> None:
        try:
            if verdict:
                self.backend.save_feedback(evaluation_id, verdict, memo)
            else:
                self.backend.delete_feedback(evaluation_id)
            self.statusBar().showMessage("評価への意見を保存しました（元の評価は不変）", 5000)
        except Exception as exc:
            QMessageBox.warning(self, "フィードバックの保存に失敗", sanitize_text(str(exc)))

    def _export_current_match(self) -> None:
        if not self._current_match_id:
            QMessageBox.warning(self, "出力できません", "解析結果が選択されていません")
            return
        formats = "HTML (*.html);;CSV (*.csv);;JSON (*.json)"
        destination, selected = QFileDialog.getSaveFileName(
            self, "評価レポートを書き出し", "valorant-report.html", formats
        )
        if not destination:
            return
        extension = {"HTML (*.html)": "html", "CSV (*.csv)": "csv",
                     "JSON (*.json)": "json"}[selected]
        try:
            self.backend.export_report(self._current_match_id, Path(destination), extension)
            self.statusBar().showMessage("評価レポートを書き出しました", 5000)
        except Exception as exc:
            QMessageBox.critical(self, "レポートの保存に失敗", sanitize_text(str(exc)))

    def _open_non_video_tools(self) -> None:
        if self.worker is not None or self.probe_worker is not None:
            QMessageBox.information(self, "処理中", "解析・動画確認中は履歴ツールを開けません")
            return
        try:
            NonVideoDialog(self.backend, self).exec()
            self._refresh_mode_label()
            self._load_history()
        except Exception as exc:
            LOGGER.exception("Could not open non-video tools")
            QMessageBox.critical(self, "ツールを開けません", sanitize_text(str(exc)))

    def _play_clip(self, path: str) -> None:
        clip = Path(path)
        if not clip.is_file():
            QMessageBox.warning(
                self, "クリップを再生できません", "クリップファイルが見つかりません"
            )
            return
        self._cancel_source_jump()
        self._open_result_media(clip)
        self._show_result_video("根拠クリップを再生しています")
        self._set_replay_position(0)
        self.player.play()

    def _open_result_media(self, path: Path) -> None:
        self.player.setVideoOutput(self.result_player)
        self._current_media_path = path.resolve()
        self._player_audio_source_ready = False
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        cached_tracks = self._audio_track_cache.get(self._current_media_path)
        if cached_tracks is None:
            self._clear_audio_track_metadata()
            self._start_audio_probe(path)
        else:
            self._set_audio_track_metadata(cached_tracks)

    def _show_video_note(self, text: str) -> None:
        """Use the video area for a sentence instead of an empty black picture."""
        self.result_video_note.setText(text)
        self.result_video_area.setCurrentWidget(self.result_video_note)
        self.result_media_label.setText("")

    def _show_result_video(self, caption: str) -> None:
        self.result_media_label.setText(caption)
        self.result_video_area.setCurrentWidget(self.result_player)

    def _uncover_result_video(self) -> None:
        """A note must not cover the picture of a file that is about to play."""
        if self._current_media_path is not None:
            self.result_video_area.setCurrentWidget(self.result_player)

    def _set_replay_position(self, position: int) -> None:
        self._replay_position = position
        self.replay_button.setText("この場面の頭から" if position else "先頭から")

    def _source_problem(self) -> str | None:
        """Why the source recording cannot be opened, or None."""
        source = Path(self._result_source_path)
        try:
            if not source.is_file():
                return "元動画が見つかりません。移動や削除をしていないか確かめてください。"
            if not os.access(source, os.R_OK):
                return "元動画を読む権限がありません。"
        except OSError:
            return "元動画の場所を開けません。"
        return None

    def _play_source_at(self, time_sec: float) -> None:
        """Play the source recording from a stored time. Results and clips are untouched."""
        problem = self._source_problem()
        if problem is not None:
            QMessageBox.warning(
                self, "元動画を再生できません",
                f"{problem}\n{Path(self._result_source_path).name}\n\n"
                "保存した評価とクリップはそのまま残っています。",
            )
            return
        source = Path(self._result_source_path)
        self._cancel_source_jump()
        self._pending_jump = (source.resolve(), time_sec)
        self._source_open_timer.start(SOURCE_OPEN_TIMEOUT_MS)
        if self._current_media_path != source.resolve() or not self._media_is_open():
            self.player.stop()
            self._open_result_media(source)
            self._show_video_note("元動画を開いています…")
        self._finish_source_jump()

    def _media_is_open(self) -> bool:
        return self.player.mediaStatus() not in {
            QMediaPlayer.MediaStatus.NoMedia,
            QMediaPlayer.MediaStatus.LoadingMedia,
            QMediaPlayer.MediaStatus.InvalidMedia,
        }

    def _finish_source_jump(self, *, wait_for_probe: bool = True) -> None:
        """Seek once the recording is open and its first timestamp is known."""
        if self._pending_jump is None:
            return
        source, moment = self._pending_jump
        if source != self._current_media_path or not self._media_is_open():
            return
        first = self._container_starts.get(source)
        if first is None and wait_for_probe and self.audio_probe_worker is not None:
            return
        self._cancel_source_jump()
        # Stored times are container timestamps; the player starts at 0 on the first one.
        position = max(0, round((moment - (first or 0.0)) * 1000))
        if 0 < self.player.duration() <= position:
            self._fail_source_jump(
                f"元動画に {format_clock(moment)} の場面がありません。"
                "解析したあとに動画が変わった可能性があります。"
            )
            return
        if not self.player.isSeekable():
            self._fail_source_jump("この動画は、途中の場面から再生できません。")
            return
        caption = f"元動画を {format_clock(moment)} から再生しています"
        if first is None:
            caption += "（動画の情報を読めなかったため、位置がずれることがあります）"
        self._show_result_video(caption)
        self._set_replay_position(position)
        self.player.setPosition(position)
        self.player.play()

    def _cancel_source_jump(self) -> None:
        self._pending_jump = None
        self._source_open_timer.stop()

    def _fail_source_jump(self, reason: str) -> None:
        self._cancel_source_jump()
        self.player.stop()
        self._show_video_note(f"{reason}\n\n保存した評価とクリップはそのまま残っています。")

    def _source_open_timed_out(self) -> None:
        self._finish_source_jump(wait_for_probe=False)
        if self._pending_jump is not None:
            self._fail_source_jump("元動画を開けませんでした（時間がかかりすぎています）。")

    def _show_page(self, page: QWidget) -> None:
        self.pages.setCurrentWidget(page)
        if page is self.home_page:
            self._cancel_source_jump()
            self.player.setVideoOutput(self.home_video)
            if self.video_path is not None:
                self.player.stop()
                self._current_media_path = self.video_path.resolve()
                self._player_audio_source_ready = False
                self.player.setSource(QUrl.fromLocalFile(str(self.video_path)))
                cached_tracks = self._audio_track_cache.get(self._current_media_path)
                if cached_tracks is None:
                    self._clear_audio_track_metadata()
                    self._start_audio_probe(self.video_path)
                else:
                    self._set_audio_track_metadata(cached_tracks)
        elif page is self.results_page:
            self.player.setVideoOutput(self.result_player)

    def _toggle_playback(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self._uncover_result_video()
            self.player.play()

    def _replay(self) -> None:
        self._uncover_result_video()
        self.player.setPosition(self._replay_position)
        self.player.play()

    def _position_changed(self, position: int) -> None:
        self.home_seek.setValue(position)
        self.result_seek.setValue(position)
        text = f"{self._format_millis(position)} / {self._format_millis(self.player.duration())}"
        self.home_time.setText(text)
        self.result_time.setText(text)

    def _duration_changed(self, duration: int) -> None:
        self.home_seek.setRange(0, duration)
        self.result_seek.setRange(0, duration)
        self._position_changed(self.player.position())

    def _media_error(self, _error: QMediaPlayer.Error, error_string: str) -> None:
        if error_string:
            self.statusBar().showMessage(f"動画再生エラー: {sanitize_text(error_string)}", 8000)
        if self._pending_jump is not None:
            self._fail_source_jump("元動画を再生できませんでした。")

    def _new_audio_track_combo(self) -> QComboBox:
        combo = QComboBox()
        combo.setMinimumContentsLength(18)
        combo.setToolTip("再生する音声トラック")
        combo.setVisible(False)
        combo.currentIndexChanged.connect(
            lambda _index, selected=combo: self._audio_track_selected(selected)
        )
        self._audio_track_combos.append(combo)
        return combo

    def _start_audio_probe(self, video_path: Path) -> None:
        if self.audio_probe_worker is not None:
            self.audio_probe_worker.cancel()
        self._clear_audio_track_metadata()
        request_id = uuid.uuid4().hex
        self._audio_probe_request_id = request_id
        worker = _AudioProbeWorker(self.backend, video_path, request_id)
        worker.signals.completed.connect(self._on_audio_probe_completed)
        worker.signals.failed.connect(self._on_audio_probe_failed)
        worker.signals.cancelled.connect(self._on_audio_probe_cancelled)
        self.audio_probe_worker = worker
        self._audio_track_refresh_attempts = 0
        self.pool.start(worker)

    def _on_audio_probe_completed(self, request_id: str, metadata: Any) -> None:
        worker = self.audio_probe_worker
        if (
            request_id != self._audio_probe_request_id
            or worker is None
            or worker.request_id != request_id
        ):
            self._release_audio_probe_worker(request_id)
            self._finish_pending_close()
            return
        source = worker.video_path.resolve()
        self.audio_probe_worker = None
        self._audio_probe_request_id = None
        tracks = tuple(getattr(metadata, "audio_tracks", ()) or ())
        self._audio_track_cache[source] = tracks
        self._container_starts[source] = float(getattr(metadata, "container_start_sec", 0.0))
        if source == self._current_media_path:
            self._set_audio_track_metadata(tracks)
        self._finish_source_jump()
        self._finish_pending_close()

    def _on_audio_probe_failed(self, request_id: str, message: str) -> None:
        if request_id != self._audio_probe_request_id:
            self._release_audio_probe_worker(request_id)
            self._finish_pending_close()
            return
        LOGGER.warning("Could not read audio track metadata: %s", message)
        self.audio_probe_worker = None
        self._audio_probe_request_id = None
        self._clear_audio_track_metadata()
        self._finish_source_jump()
        self._finish_pending_close()

    def _on_audio_probe_cancelled(self, request_id: str) -> None:
        self._release_audio_probe_worker(request_id)
        if request_id == self._audio_probe_request_id:
            self._audio_probe_request_id = None
            self._clear_audio_track_metadata()
        self._finish_pending_close()

    def _release_audio_probe_worker(self, request_id: str) -> None:
        if (
            self.audio_probe_worker is not None
            and self.audio_probe_worker.request_id == request_id
        ):
            self.audio_probe_worker = None

    def _clear_audio_track_metadata(self) -> None:
        self._audio_tracks = ()
        self._pending_audio_track_index = None
        for combo in self._audio_track_combos:
            combo.blockSignals(True)
            combo.clear()
            combo.setVisible(False)
            combo.setEnabled(False)
            combo.blockSignals(False)

    def _set_audio_track_metadata(self, tracks: tuple[Any, ...]) -> None:
        self._audio_tracks = tuple(tracks)
        self._populate_audio_track_combos()
        self._pending_audio_track_index = (
            self._initial_audio_track_index() if self._audio_tracks else None
        )
        self._refresh_player_audio_tracks()

    def _populate_audio_track_combos(self) -> None:
        multiple_tracks = len(self._audio_tracks) > 1
        for combo in self._audio_track_combos:
            combo.blockSignals(True)
            combo.clear()
            if multiple_tracks:
                for ordinal, track in enumerate(self._audio_tracks):
                    combo.addItem(self._audio_track_label(track, ordinal), int(track.index))
            combo.setVisible(multiple_tracks)
            combo.setEnabled(False)
            combo.blockSignals(False)
        if multiple_tracks:
            selected = self._initial_audio_track_index()
            for combo in self._audio_track_combos:
                combo.blockSignals(True)
                index = combo.findData(selected)
                combo.setCurrentIndex(max(0, index))
                combo.blockSignals(False)

    @staticmethod
    def _audio_track_label(track: Any, ordinal: int) -> str:
        details = [str(value) for value in (track.title, track.language, track.codec) if value]
        suffix = f" — {' / '.join(details)}" if details else ""
        default = " (container default)" if track.is_default is True else ""
        return f"Track {ordinal + 1}{suffix}{default}"

    def _initial_audio_track_index(self) -> int:
        preferred = self._saved_audio_track_index()
        by_index = {int(track.index): track for track in self._audio_tracks}
        if preferred in by_index:
            return int(preferred)
        for track in self._audio_tracks:
            if track.is_default is True:
                return int(track.index)
        return int(self._audio_tracks[0].index)

    def _saved_audio_track_index(self) -> int | None:
        settings = self.backend.get_settings()
        value = settings.preferred_audio_track_index
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def _audio_track_selected(self, combo: QComboBox) -> None:
        if len(self._audio_tracks) < 2 or not combo.isEnabled():
            return
        selected = combo.currentData()
        if not isinstance(selected, int):
            return
        try:
            self._save_audio_track_preference(selected)
        except Exception as exc:
            LOGGER.exception("Could not save preferred audio track")
            self.statusBar().showMessage(
                f"音声トラック設定を保存できません: {sanitize_text(str(exc))}", 8000
            )
            previous = self._pending_audio_track_index
            if previous is not None:
                self._set_audio_combo_selection(previous)
            return
        self._set_audio_combo_selection(selected)
        self._pending_audio_track_index = selected
        if self._activate_player_audio_track(selected):
            self._pending_audio_track_index = None

    def _save_audio_track_preference(self, index: int | None) -> None:
        self.backend.set_preferred_audio_track_index(index)

    def _set_audio_combo_selection(self, stream_index: int) -> None:
        for combo in self._audio_track_combos:
            combo.blockSignals(True)
            selected = combo.findData(stream_index)
            if selected >= 0:
                combo.setCurrentIndex(selected)
            combo.blockSignals(False)

    def _media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        ready_statuses = {
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        }
        self._player_audio_source_ready = status in ready_statuses
        self._refresh_player_audio_tracks()
        self._finish_source_jump()

    def _player_audio_tracks_changed(self, *_args: Any) -> None:
        self._refresh_player_audio_tracks()

    def _refresh_player_audio_tracks(self) -> None:
        if not self._audio_tracks:
            return
        if not self._player_audio_source_ready:
            return
        list_tracks = getattr(self.player, "audioTracks", None)
        set_active = getattr(self.player, "setActiveAudioTrack", None)
        if not callable(list_tracks) or not callable(set_active):
            self._set_audio_controls_enabled(False)
            return
        try:
            available = list_tracks() or ()
            available_count = len(available)
        except (RuntimeError, TypeError):
            available_count = 0
        if available_count != len(self._audio_tracks):
            self._set_audio_controls_enabled(False)
            self._schedule_audio_track_refresh()
            return
        self._set_audio_controls_enabled(len(self._audio_tracks) > 1)
        if (
            self._pending_audio_track_index is not None
            and self._activate_player_audio_track(self._pending_audio_track_index)
        ):
            self._pending_audio_track_index = None

    def _set_audio_controls_enabled(self, enabled: bool) -> None:
        for combo in self._audio_track_combos:
            combo.setEnabled(enabled and combo.count() > 1)

    def _schedule_audio_track_refresh(self) -> None:
        if self._audio_track_refresh_attempts >= 20:
            return
        self._audio_track_refresh_attempts += 1
        QTimer.singleShot(100, self._refresh_player_audio_tracks)

    def _activate_player_audio_track(self, stream_index: int) -> bool:
        if not self._player_audio_source_ready:
            return False
        list_tracks = getattr(self.player, "audioTracks", None)
        set_active = getattr(self.player, "setActiveAudioTrack", None)
        if not callable(list_tracks) or not callable(set_active):
            return False
        try:
            if len(list_tracks()) != len(self._audio_tracks):
                return False
            ordinal = next(
                offset
                for offset, track in enumerate(self._audio_tracks)
                if int(track.index) == stream_index
            )
            set_active(ordinal)
        except (StopIteration, RuntimeError, TypeError, ValueError):
            return False
        return True

    def _open_settings(self) -> None:
        if (
            self.worker is not None
            or self.probe_worker is not None
            or self.audio_probe_worker is not None
        ):
            QMessageBox.information(self, "処理中", "動画確認・解析中は設定を変更できません")
            return
        dialog = SettingsDialog(self.backend, self, audio_tracks=self._audio_tracks)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if len(self._audio_tracks) > 1:
                self._pending_audio_track_index = self._initial_audio_track_index()
                self._set_audio_combo_selection(self._pending_audio_track_index)
                self._refresh_player_audio_tracks()
            self._refresh_mode_label()
            self._load_history()

    def _refresh_mode_label(self) -> None:
        settings = self.backend.get_settings()
        if settings.hud_mode == "timeline":
            judge = "AI採点なし" if settings.mock_ai else f"OpenAI: {settings.model_id}"
            self.mode_label.setText(f"共通タイムライン（試験中）/ {judge}")
            return
        ai_mode = "Mock AI" if settings.mock_ai else f"OpenAI: {settings.model_id}"
        hud_mode = "Mock HUD" if settings.hud_mode == "mock" else "実HUD"
        self.mode_label.setText(f"{ai_mode} / {hud_mode}")

    def _open_development_timeline(self, *, with_map: bool = False) -> None:
        bundle, _ = QFileDialog.getOpenFileName(
            self, "開発用タイムライン JSON を選択", "", "JSON (*.json)"
        )
        if not bundle:
            return
        policy, _ = QFileDialog.getOpenFileName(
            self, "録画の Source policy JSON を選択", "", "JSON (*.json)"
        )
        if not policy:
            return
        map_report = None
        if with_map:
            selected, _ = QFileDialog.getOpenFileName(
                self, "開発用Map観測レポート JSON を選択", "", "JSON (*.json)"
            )
            if not selected:
                return
            map_report = Path(selected)
        try:
            from valorant_ai_coach.temporal.viewer import make_server

            server = (
                make_server(Path(bundle), Path(policy), map_report_path=map_report)
                if map_report is not None else make_server(Path(bundle), Path(policy))
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            QMessageBox.warning(self, "開発用タイムラインを開けません", sanitize_text(str(exc)))
            return
        self._start_development_viewer(server)

    def _open_map_library(self) -> None:
        directory = os.environ.get("VALORANT_MAP_LIBRARY") or QFileDialog.getExistingDirectory(
            self, "開発用Mapライブラリを選択",
        )
        if not directory:
            return
        try:
            from valorant_ai_coach.application.map_library import (
                list_map_packages,
                open_map_package,
            )

            entries = list_map_packages(Path(directory))
            if not entries:
                self.statusBar().showMessage("このライブラリに完了したMap解析はありません")
                return
            choices = [f"{index:02d}  {entry.label}" for index, entry in enumerate(entries, 1)]
            picked, accepted = QInputDialog.getItem(
                self, "開発用Map解析", "録画を選択", choices, editable=False,
            )
            if not accepted:
                return
            server = open_map_package(entries[choices.index(picked)].receipt)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            QMessageBox.warning(self, "Map解析を開けません", sanitize_text(str(exc)))
            return
        self._start_development_viewer(server)

    def _open_map_analysis(self) -> None:
        from valorant_ai_coach.application.map_library import open_map_package
        from valorant_ai_coach.ui.map_analysis_dialog import MapAnalysisDialog

        dialog = MapAnalysisDialog(Path(self.backend.get_settings().data_dir), self)
        dialog.exec()
        selected = dialog.selected_receipt
        dialog.deleteLater()
        if selected is None:
            return
        try:
            server = open_map_package(selected)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            QMessageBox.warning(self, "Map解析を開けません", sanitize_text(str(exc)))
            return
        self._start_development_viewer(server)

    def _open_development_comparison(self) -> None:
        manifest, _ = QFileDialog.getOpenFileName(
            self, "開発用の試合横断比較 manifest JSON を選択", "", "JSON (*.json)"
        )
        if not manifest:
            return
        try:
            from valorant_ai_coach.temporal.comparison_viewer import make_comparison_server

            server = make_comparison_server(Path(manifest))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            QMessageBox.warning(self, "試合横断比較を開けません", sanitize_text(str(exc)))
            return
        self._start_development_viewer(server)

    def _start_development_viewer(self, server: ThreadingHTTPServer) -> None:
        self._stop_development_viewer()
        self._development_viewer = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = QUrl(str(server.viewer_url))  # type: ignore[attr-defined]
        if not QDesktopServices.openUrl(url):
            self._stop_development_viewer()
            QMessageBox.warning(self, "開発用ビューア", "ブラウザを開けませんでした")
            return
        self.statusBar().showMessage("開発用タイムラインをローカルブラウザで開きました")

    def _stop_development_viewer(self) -> None:
        server = self._development_viewer
        self._development_viewer = None
        if server is not None:
            server.shutdown()
            server.server_close()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt API
        if self._allow_close:
            self.player.stop()
            self._stop_development_viewer()
            event.accept()
            return
        if (
            self.worker is not None
            or self.probe_worker is not None
            or self.audio_probe_worker is not None
        ):
            if self._close_after_worker:
                event.ignore()
                return
            answer = QMessageBox.question(
                self,
                "処理を中断しますか",
                "動画確認または解析中です。安全にキャンセルして終了しますか？",
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            if self.worker is not None:
                self.worker.cancel()
            if self.probe_worker is not None:
                self.probe_worker.cancel()
            if self.audio_probe_worker is not None:
                self.audio_probe_worker.cancel()
            self._close_after_worker = True
            self.progress_text.setText("処理を中断してから終了します…")
            event.ignore()
            return
        self.player.stop()
        self._stop_development_viewer()
        event.accept()

    def _finish_pending_close(self) -> bool:
        """Close only after the background worker has stopped touching app state."""

        if not self._close_after_worker:
            return False
        if (
            self.worker is not None
            or self.probe_worker is not None
            or self.audio_probe_worker is not None
        ):
            return True
        self._close_after_worker = False
        self._allow_close = True
        self.player.stop()
        QTimer.singleShot(0, self.close)
        return True

    @staticmethod
    def _format_millis(value: int) -> str:
        seconds = max(0, value // 1000)
        return f"{seconds // 60:02d}:{seconds % 60:02d}"

    @staticmethod
    def _style_sheet() -> str:
        return """
            QMainWindow, QWidget { background: #111827; color: #e5e7eb; }
            QMenuBar, QStatusBar { background: #0b1220; color: #d1d5db; }
            QLabel#pageTitle { font-size: 25px; font-weight: 700; color: #f9fafb; }
            QLabel#muted { color: #9ca3af; }
            QLabel#modeBadge, QLabel#reviewBadge {
                color: #bfdbfe; background: #1e3a5f; border-radius: 5px; padding: 5px 9px;
            }
            QLabel#videoNote { color: #9ca3af; background: #0b1220; padding: 24px; }
            QLabel#privacyNotice { color: #fde68a; background: #3a2f12; padding: 10px; }
            QLabel#improvement { color: #d1fae5; background: #14352b; padding: 8px; }
            QPushButton { background: #263449; border: 1px solid #3d4c63; padding: 7px 12px; }
            QPushButton:hover { background: #34445c; }
            QPushButton:disabled { color: #6b7280; background: #1f2937; }
            QPushButton#primaryButton {
                background: #2563eb; border-color: #3b82f6; font-weight: 700;
            }
            QLineEdit, QComboBox, QListWidget, QScrollArea {
                background: #182233; border: 1px solid #334155; padding: 5px;
            }
            QFrame#evaluationCard { background: #172033; border: 1px solid #334155; padding: 6px; }
            QProgressBar { border: 1px solid #334155; text-align: center; }
            QProgressBar::chunk { background: #2563eb; }
        """


__all__ = ["MainWindow"]
