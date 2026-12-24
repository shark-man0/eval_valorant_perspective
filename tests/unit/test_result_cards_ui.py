"""Result card rendering (needs PySide6; offscreen)."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QComboBox,
    QLabel,
    QPushButton,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)

from valorant_ai_coach.ui.contracts import EvaluationView, SourceJump  # noqa: E402
from valorant_ai_coach.ui.main_window import MainWindow  # noqa: E402


def evaluation(label: str, evaluation_id: str, **overrides: object) -> EvaluationView:
    values: dict[str, object] = {
        "evaluation_id": evaluation_id,
        "label": label,
        "title": f"title-{evaluation_id}",
        "rule_id": "AIM-02",
        "related_rule_ids": (),
        "situation": "場面",
        "evidence": ("00:30  観測事実（hud）",),
        "missing_information": ("不足A",) if label == "unscored" else (),
        "reason": "理由",
        "improvement": "次回" if label == "improve" else None,
        "confidence": 0.9,
        "category": "Aim",
        "round_no": 1,
        "requires_round_context": False,
        "decision_source": "deterministic",
        "clip_path": None,
        "needs_review": False,
        "unscored_reason_code": "low_confidence" if label == "unscored" else None,
        "fact_refs": ("F010", "F011") if label != "unscored" else (),
        "fact_names": ("武器",) if label != "unscored" else (),
        "time_range": (30.0, 31.5) if label != "unscored" else None,
    }
    values.update(overrides)
    return EvaluationView(**values)  # type: ignore[arg-type]


class Harness:
    """The real card-rendering methods of MainWindow, without building the whole window.

    MainWindow() creates a QAudioOutput, which aborts in containers with no audio server
    (and is irrelevant to card rendering). The filter combo boxes mirror MainWindow's.
    """

    _render_cards = MainWindow._render_cards
    _render_round_observations = MainWindow._render_round_observations
    _evaluation_card = MainWindow._evaluation_card

    def __init__(self) -> None:
        self.app = QApplication.instance() or QApplication([])
        self.round_observations = QTreeWidget()
        self.container = QWidget()
        self.cards_layout = QVBoxLayout(self.container)
        self.cards_layout.addStretch()
        self.label_filter = QComboBox()
        for text, data in (
            ("評価（GOOD / 改善）", "scored"),
            ("GOOD", "good"),
            ("改善", "improve"),
            ("要確認（低信頼）", "review"),
            ("診断: UNSCORED", "unscored"),
            ("すべて", "all"),
        ):
            self.label_filter.addItem(text, data)
        self.category_filter = QComboBox()
        self.category_filter.addItem("すべてのカテゴリ", "all")
        self.round_filter = QComboBox()
        self.round_filter.addItem("すべてのラウンド", -1)
        self.source_moments: list[float] = []
        self.current_evaluations: tuple[EvaluationView, ...] = (
            evaluation("good", "g1", clip_path="/clips/g1.mp4"),
            evaluation("improve", "i1"),
            evaluation("unscored", "u1"),
        )

    def _play_clip(self, _path: str) -> None:
        return None

    def _play_source_at(self, time_sec: float) -> None:
        self.source_moments.append(time_sec)


@pytest.fixture
def window() -> Harness:
    harness = Harness()
    yield harness
    harness.container.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    harness.app.processEvents()


def card_texts(main: Harness) -> list[str]:
    texts = []
    for index in range(main.cards_layout.count()):
        widget = main.cards_layout.itemAt(index).widget()
        if widget is not None and widget.objectName() == "evaluationCard":
            texts.append("\n".join(label.text() for label in widget.findChildren(QLabel)))
    return texts


def select_label(main: Harness, value: str) -> None:
    main.label_filter.setCurrentIndex(main.label_filter.findData(value))
    main._render_cards()


def test_default_view_shows_scored_cards_only(window: Harness) -> None:
    select_label(window, "scored")
    texts = card_texts(window)
    assert len(texts) == 2
    assert not any("UNSCORED" in text for text in texts)


def test_unscored_filter_shows_only_unscored_with_missing_information(window: Harness) -> None:
    select_label(window, "unscored")
    (text,) = card_texts(window)
    assert "UNSCORED" in text
    assert "不足A" in text
    assert "採点しなかった理由: 読み取りの信頼度が足りませんでした" in text
    assert "low_confidence" not in text


def test_card_shows_time_range_facts_and_clip_status(window: Harness) -> None:
    select_label(window, "good")
    (text,) = card_texts(window)
    assert "該当時刻: 00:30–00:32（30.0–31.5秒）" in text
    assert "使った事実: 武器" in text
    assert "F010" not in text
    assert "クリップあり" in text
    select_label(window, "improve")
    (text,) = card_texts(window)
    assert "クリップなし" in text


def test_clip_button_exists_only_when_a_clip_is_stored(window: Harness) -> None:
    def buttons(label: str) -> int:
        select_label(window, label)
        widget = window.cards_layout.itemAt(0).widget()
        return len(widget.findChildren(QPushButton)) if widget is not None else -1

    assert buttons("good") == 1
    assert buttons("improve") == 0
    assert buttons("unscored") == 0


def test_the_source_button_is_separate_from_the_clip_and_passes_the_stored_time(
    window: Harness,
) -> None:
    window.current_evaluations = (
        evaluation(
            "good", "g1", clip_path="/clips/g1.mp4",
            source_jumps=(SourceJump("元動画で根拠の場面を見る（00:30）", 30.123456),),
        ),
    )
    select_label(window, "good")
    card = window.cards_layout.itemAt(0).widget()
    buttons = {button.text(): button for button in card.findChildren(QPushButton)}
    assert set(buttons) == {"根拠クリップを再生", "元動画で根拠の場面を見る（00:30）"}
    buttons["元動画で根拠の場面を見る（00:30）"].click()
    assert window.source_moments == [30.123456]


def test_no_match_shows_the_empty_message(window: Harness) -> None:
    window.category_filter.addItem("Other", "Other")
    window.category_filter.setCurrentIndex(window.category_filter.findData("Other"))
    window._render_cards()
    assert card_texts(window) == []
    first = window.cards_layout.itemAt(0).widget()
    assert isinstance(first, QLabel)
    assert "一致する評価はありません" in first.text()


def test_provisional_partition_is_visible_and_does_not_fill_missing_hp() -> None:
    from valorant_ai_coach.ui.contracts import RoundObservationView, RoundPartitionView

    window = Harness()
    window.current_round_partitions = (
        RoundPartitionView(1, 1., 3., 'provisional', 'unknown', (
            RoundObservationView(2., '1:39', None, 0, 1),
        )),
    )
    window._render_round_observations()
    parent = window.round_observations.topLevelItem(0)
    assert '暫定区間' in parent.text(0)
    assert parent.text(1) == '開始:暫定 / 終了:不明'
    assert parent.child(0).text(1) == '1:39'
    assert parent.child(0).text(2) == '—'
    window.container.close()


def test_a_round_shows_twelve_cards_and_says_how_many_stored_ones_are_not_shown(
    window: Harness,
) -> None:
    window.current_evaluations = tuple(
        evaluation("good", f"g{n}", round_no=2) for n in range(15)
    ) + (evaluation("improve", "other-round", round_no=3),)
    select_label(window, "scored")
    assert len(card_texts(window)) == 13  # 12 from Round 2, 1 from Round 3
    notes = [
        label.text() for label in window.container.findChildren(QLabel)
        if "Roundごとに12件まで表示" in label.text()
    ]
    assert len(notes) == 1 and "Round 2 は 3 件" in notes[0]


def test_a_match_verdict_card_has_no_confidence_and_plays_its_examples(window: Harness) -> None:
    window.current_evaluations = (
        evaluation(
            "improve", "", title="試合全体: ヘッドライン維持", round_no=None, confidence=None,
            time_range=None, fact_refs=(),
            example_clips=(("Round 1 のクリップを再生", "/clips/a.mp4"),
                           ("Round 4 のクリップを再生", "/clips/b.mp4")),
        ),
    )
    select_label(window, "scored")
    (text,) = card_texts(window)
    assert "Match" in text and "信頼度" not in text and "クリップあり" in text
    card = window.cards_layout.itemAt(0).widget()
    assert [button.text() for button in card.findChildren(QPushButton)] == [
        "Round 1 のクリップを再生", "Round 4 のクリップを再生",
    ]
