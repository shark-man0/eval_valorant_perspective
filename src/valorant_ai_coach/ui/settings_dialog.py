from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from valorant_ai_coach.observability.sanitize import sanitize_text


class SettingsDialog(QDialog):
    def __init__(
        self,
        backend: Any,
        parent: QWidget | None = None,
        *,
        audio_tracks: tuple[Any, ...] = (),
    ) -> None:
        super().__init__(parent)
        self.backend = backend
        settings = backend.get_settings()
        self._saved_audio_track_index = self._load_audio_track_preference(settings)
        self.setWindowTitle("設定")
        self.setMinimumWidth(680)

        privacy = QLabel(
            "Mock AIがオフのときは、候補ルールの判定に必要なゲーム画面の画像・イベント・Factのみを"
            "OpenAIへ送信します（OpenAI API、またはCodex CLIを通したChatGPT）。"
            "元動画全体は送信しません。\n"
            "画像に写ったプレイヤー名やチャットは、送信前に隠します。ただし、一部が残ることが"
            "あります。候補画像をVision APIへ送信する場合も同じです。"
        )
        privacy.setWordWrap(True)
        privacy.setObjectName("privacyNotice")

        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key.setPlaceholderText(
            "登録済み・変更しない場合は空欄" if backend.has_api_key() else "OS資格情報ストアへ保存"
        )
        self.model_id = QLineEdit(settings.model_id)
        self.ai_provider = QComboBox()
        self.ai_provider.addItem("OpenAI API（APIキーが必要。利用料金がかかります）", "openai_api")
        self.ai_provider.addItem("Codex CLI（ChatGPTの契約の枠を使います）", "codex_cli")
        self.ai_provider.setCurrentIndex(
            max(0, self.ai_provider.findData(settings.ai_provider))
        )
        self.codex_model_id = QLineEdit(settings.codex_model_id)
        self.codex_path = QLineEdit(settings.codex_path)
        self.mock_ai = QCheckBox("AIへ送信せず、正本テストデータで評価する")
        self.mock_ai.setChecked(settings.mock_ai)

        self.hud_mode = QComboBox()
        self.hud_mode.addItem("Mock Round Package", "mock")
        self.hud_mode.addItem("実HUD（校正済み設定が必要）", "real")
        self.hud_mode.addItem("共通タイムライン（試験中）", "timeline")
        index = self.hud_mode.findData(settings.hud_mode)
        self.hud_mode.setCurrentIndex(max(0, index))
        self.mock_case_id = QLineEdit(settings.mock_case_id)
        self.mock_case_id.setPlaceholderText("例: TC-029")
        self.hud_layout_path = QLineEdit(settings.hud_layout_path)
        self.hud_layout_path.setPlaceholderText("空欄なら保存先/hud_layout.json")
        self.hud_template_profile_path = QLineEdit(
            getattr(settings, "hud_template_profile_path", "")
        )
        self.hud_template_profile_path.setPlaceholderText(
            "空欄ならHUDレイアウトに対応する設定を自動選択"
        )
        self.timeline_assets_path = QLineEdit(getattr(settings, "timeline_assets_path", ""))
        self.timeline_assets_path.setPlaceholderText("共通タイムラインで使う素材の場所を記録したJSON")
        self.round_boundary_mode = QComboBox()
        self.round_boundary_mode.addItem("Strict：正式境界のみ", "strict")
        self.round_boundary_mode.addItem("Practical：暫定区間を利用", "practical")
        self.round_boundary_mode.setCurrentIndex(max(0, self.round_boundary_mode.findData(
            getattr(settings, "round_boundary_mode", "strict")
        )))
        self.unedited_input_contract = QLineEdit(
            getattr(settings, "unedited_input_contract_path", "")
        )
        self.unedited_input_contract.setPlaceholderText("対象動画の未編集保証を記録したJSON")
        self.native_png_budget = QSpinBox()
        self.native_png_budget.setRange(64, 65536)
        self.native_png_budget.setSingleStep(256)
        self.native_png_budget.setValue(getattr(settings, "native_png_budget_mb", 8192))
        self.visual_profile_path = QLineEdit(getattr(settings, "visual_profile_path", ""))
        from valorant_ai_coach.maps.registry import MapRegistry

        self.manual_map_id = QComboBox()
        self.manual_map_id.addItem("自動検出（未解決なら位置依存解析を停止）", "")
        for map_id, entry in MapRegistry().data["maps"].items():
            if entry.get("production", False):
                self.manual_map_id.addItem(map_id, map_id)
        saved_map = getattr(settings, "manual_map_id", "")
        if saved_map and self.manual_map_id.findData(saved_map) < 0:
            self.manual_map_id.addItem(saved_map, saved_map)
        self.manual_map_id.setCurrentIndex(max(0, self.manual_map_id.findData(saved_map)))
        self.map_client_build = QLineEdit(getattr(settings, "map_client_build", ""))
        self.map_client_build.setPlaceholderText("録画時のbuild（不明なら空欄）")
        self.visual_semantic_enabled = QCheckBox("候補画像を別のVision APIへ送信する（有料）")
        self.visual_semantic_enabled.setChecked(getattr(settings, "visual_semantic_enabled", False))
        self.visual_semantic_model = QLineEdit(getattr(settings, "visual_semantic_model", ""))
        self.visual_semantic_model.setPlaceholderText("画像入力・Structured Outputs対応モデル")

        self.ffmpeg_path = QLineEdit(settings.ffmpeg_path)
        self.ffprobe_path = QLineEdit(settings.ffprobe_path)
        self.data_dir = QLineEdit(settings.data_dir)
        self.delete_temp = QCheckBox()
        self.delete_temp.setChecked(settings.delete_temp_frames)
        self.debug_logging = QCheckBox()
        self.debug_logging.setChecked(settings.debug_logging)

        self.preferred_audio_track = QComboBox()
        self.preferred_audio_track.addItem("自動（コンテナ既定、なければ先頭）", None)
        for ordinal, track in enumerate(audio_tracks):
            details = [str(value) for value in (track.title, track.language, track.codec) if value]
            suffix = f" — {' / '.join(details)}" if details else ""
            default = " (container default)" if track.is_default is True else ""
            self.preferred_audio_track.addItem(
                f"Track {ordinal + 1}{suffix}{default}", int(track.index)
            )
        if (
            self._saved_audio_track_index is not None
            and self.preferred_audio_track.findData(self._saved_audio_track_index) < 0
        ):
            self.preferred_audio_track.addItem(
                f"保存済みトラック {self._saved_audio_track_index}（現在の動画では未確認）",
                self._saved_audio_track_index,
            )
        selected_audio_index = self.preferred_audio_track.findData(self._saved_audio_track_index)
        self.preferred_audio_track.setCurrentIndex(max(0, selected_audio_index))
        self._show_audio_preference = len(audio_tracks) > 1 or (
            self._saved_audio_track_index is not None
        )

        form = QFormLayout()
        form.addRow("Mock AI", self.mock_ai)
        form.addRow("AIの呼び出し方", self.ai_provider)
        form.addRow("OpenAI APIキー", self.api_key)
        form.addRow("OpenAIモデル", self.model_id)
        form.addRow("Codex CLIのモデル", self.codex_model_id)
        form.addRow("Codex CLI", self._file_field(
            self.codex_path, "Codex CLIを選択", "すべて (*)"
        ))
        codex_notice = QLabel(
            "Codex CLIは、先にインストールし、ターミナルで codex login を実行して"
            "ChatGPTのアカウントでログインしておく必要があります。1 Roundに2〜3分ほどかかります。"
            "19 Roundの試合1つで、Plusの5時間の枠を約半分使いました。"
        )
        codex_notice.setWordWrap(True)
        form.addRow(codex_notice)
        form.addRow("HUD解析", self.hud_mode)
        form.addRow("共通タイムラインの素材", self._file_field(
            self.timeline_assets_path, "共通タイムラインの素材設定を選択", "JSON (*.json)"
        ))
        timeline_notice = QLabel(
            "共通タイムラインは試験中です。結果の正しさは独立した録画で確認できていません。"
            "Mock AIがオンの間は、AIが必要なルールを採点保留にします。統計には含めません。"
            "38分の録画で約30分かかり、途中で約12GBの空き容量を使います。"
        )
        timeline_notice.setWordWrap(True)
        form.addRow(timeline_notice)
        form.addRow("Round分割", self.round_boundary_mode)
        form.addRow("未編集動画の入力契約", self._file_field(
            self.unedited_input_contract, "対象動画の入力契約を選択", "JSON (*.json)"
        ))
        form.addRow("PNG保存入口の上限（MiB）", self.native_png_budget)
        boundary_notice = QLabel(
            "Practicalは実HUD解析で利用できます。暫定区間の観測を保存し、"
            "境界が未確定の区間は採点を保留します。入力契約は対象動画と照合します。"
            "Practicalでは全フレームのPNG一時保存を行いません。"
        )
        boundary_notice.setWordWrap(True)
        form.addRow(boundary_notice)
        form.addRow("Mockケース", self.mock_case_id)
        form.addRow(
            "Visualプロファイル",
            self._file_field(self.visual_profile_path, "Visualプロファイルを選択", "JSON (*.json)"),
        )
        form.addRow("Visual Semantic", self.visual_semantic_enabled)
        form.addRow("Map選択", self.manual_map_id)
        form.addRow("Map検証用build", self.map_client_build)
        form.addRow("Visual専用モデル", self.visual_semantic_model)
        form.addRow(
            "HUDレイアウト",
            self._file_field(
                self.hud_layout_path, "HUDレイアウトを選択", "JSON (*.json);;すべて (*)"
            ),
        )
        form.addRow(
            "HUD参照画像設定",
            self._file_field(self.hud_template_profile_path,
                             "HUD参照画像設定を選択", "JSON (*.json)"),
        )
        form.addRow(
            "FFmpeg",
            self._file_field(self.ffmpeg_path, "FFmpegを選択", "実行ファイル (*.exe);;すべて (*)"),
        )
        form.addRow(
            "FFprobe",
            self._file_field(
                self.ffprobe_path, "FFprobeを選択", "実行ファイル (*.exe);;すべて (*)"
            ),
        )
        form.addRow("データ保存先", self._directory_field(self.data_dir))
        form.addRow("一時フレームを削除", self.delete_temp)
        form.addRow("デバッグログ", self.debug_logging)
        if self._show_audio_preference:
            form.addRow("再生する音声トラック", self.preferred_audio_track)

        hud_note = QLabel(
            "実HUD解析には校正済みテンプレートプロファイルが必要です。HUDレイアウトを"
            "空欄にすると、保存先/data_dir/hud_layout.json があれば使い、なければ"
            "同梱の1080p ROIを使用します。"
        )
        hud_note.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)

        # The fields are taller than a laptop's screen; without scrolling the notes
        # between them were squeezed until they could not be read.
        fields = QWidget()
        content = QVBoxLayout(fields)
        content.addWidget(privacy)
        content.addLayout(form)
        content.addWidget(hud_note)
        content.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(fields)
        layout = QVBoxLayout(self)
        layout.addWidget(scroll)
        layout.addWidget(buttons)
        height = content.heightForWidth(700) + 80
        self.resize(720, min(height, int(self.screen().availableGeometry().height() * 0.9)))

    def _file_field(self, field: QLineEdit, title: str, file_filter: str) -> QWidget:
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(field, 1)
        button = QPushButton("参照…")
        button.clicked.connect(lambda: self._browse_file(field, title, file_filter))
        layout.addWidget(button)
        return container

    def _directory_field(self, field: QLineEdit) -> QWidget:
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(field, 1)
        button = QPushButton("参照…")
        button.clicked.connect(lambda: self._browse_directory(field))
        layout.addWidget(button)
        return container

    def _browse_file(self, field: QLineEdit, title: str, file_filter: str) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self, title, field.text() or str(Path.home()), file_filter
        )
        if selected:
            field.setText(selected)

    def _browse_directory(self, field: QLineEdit) -> None:
        selected = QFileDialog.getExistingDirectory(
            self, "データ保存先を選択", field.text() or str(Path.home())
        )
        if selected:
            field.setText(selected)

    @staticmethod
    def _load_audio_track_preference(settings: Any) -> int | None:
        value = getattr(settings, "preferred_audio_track_index", None)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def _save(self) -> None:
        values = {
            "data_dir": self.data_dir.text().strip(),
            "ffmpeg_path": self.ffmpeg_path.text().strip() or "ffmpeg",
            "ffprobe_path": self.ffprobe_path.text().strip() or "ffprobe",
            "model_id": self.model_id.text().strip(),
            "mock_ai": self.mock_ai.isChecked(),
            "ai_provider": str(self.ai_provider.currentData()),
            "codex_path": self.codex_path.text().strip() or "codex",
            "codex_model_id": self.codex_model_id.text().strip(),
            "hud_mode": str(self.hud_mode.currentData()),
            "hud_layout_path": self.hud_layout_path.text().strip(),
            "hud_template_profile_path": self.hud_template_profile_path.text().strip(),
            "timeline_assets_path": self.timeline_assets_path.text().strip(),
            "round_boundary_mode": self.round_boundary_mode.currentData(),
            "unedited_input_contract_path": self.unedited_input_contract.text().strip(),
            "native_png_budget_mb": self.native_png_budget.value(),
            "visual_profile_path": self.visual_profile_path.text().strip(),
            "manual_map_id": self.manual_map_id.currentData(),
            "map_client_build": self.map_client_build.text().strip(),
            "visual_semantic_enabled": self.visual_semantic_enabled.isChecked(),
            "visual_semantic_model": self.visual_semantic_model.text().strip(),
            "mock_case_id": self.mock_case_id.text().strip(),
            "delete_temp_frames": self.delete_temp.isChecked(),
            "debug_logging": self.debug_logging.isChecked(),
        }
        if self._show_audio_preference:
            values["preferred_audio_track_index"] = self.preferred_audio_track.currentData()
        if not values["data_dir"]:
            QMessageBox.warning(self, "設定を確認してください", "データ保存先が空です")
            return
        try:
            self.backend.update_settings(values, api_key=self.api_key.text().strip() or None)
        except Exception as exc:  # Keep settings failures inside the dialog.
            QMessageBox.critical(self, "設定を保存できません", sanitize_text(str(exc)))
            return
        self.accept()


__all__ = ["SettingsDialog"]
