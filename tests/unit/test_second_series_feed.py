"""``--feed-only`` rows replace the kill feed of the same native sample."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from valorant_ai_coach.knowledge.kill_feed import READER_VERSION
from valorant_ai_coach.rules.second_series import load_second_records


def _sample(tick: int) -> dict[str, object]:
    return {"native_pts_tick": tick, "acquired_frame_sha256": f"{tick:064x}",
            "source_sha256": "a" * 64}


def _entry(killer_team: str, victim_team: str, victim: str | None, score: float,
           killer: bool = False) -> dict[str, object]:
    return {"killer_team": killer_team, "victim_team": victim_team, "killer": None,
            "victim": victim, "victim_score": score, "recorder_killer": killer,
            "recorder_victim": False}


def test_feed_rows_replace_the_feed_and_keep_victims_only_when_entries_agree(
    tmp_path: Path,
) -> None:
    rows = [
        {"sample": _sample(0), "sec": 0.0, "feed": [_entry("ally", "enemy", "Jett", 0.9)]},
        {"sample": _sample(1), "sec": 1.0, "feed": [_entry("enemy", "ally", "Sova", 0.9)]},
        {"sample": _sample(2), "sec": 2.0, "feed": [_entry("ally", "enemy", "Fade", 0.9)]},
        {"sample": _sample(3), "sec": 3.0, "feed": [_entry("ally", "enemy", "Fade", 0.9)]},
    ]
    newer = [
        # same entries' teams: the frame is new, the older victim identity is kept
        {"sample": _sample(0), "sec": 0.0, "feed": [_entry("ally", "enemy", None, 0.0, True)],
         "feed_reader": READER_VERSION},
        # different entries: the newer read stands alone
        {"sample": _sample(1), "sec": 1.0, "feed": [_entry("ally", "enemy", None, 0.0),
                                                    _entry("enemy", "ally", None, 0.0)]},
        # the newer read found the feed unreadable
        {"sample": _sample(3), "sec": 3.0, "feed": None},
    ]
    features, feed = tmp_path / "f.jsonl", tmp_path / "feed.jsonl"
    features.write_text("\n".join(json.dumps(r) for r in rows), "utf-8")
    feed.write_text("\n".join(json.dumps(r) for r in newer), "utf-8")
    loaded = [r.observation.feed for r in load_second_records(features, feed_path=feed)]
    assert loaded[0] is not None and loaded[1] is not None and loaded[2] is not None
    assert [(k.victim, k.recorder_killer) for k in loaded[0]] == [("Jett", True)]
    assert [(k.killer_team, k.victim) for k in loaded[1]] == [("ally", None), ("enemy", None)]
    assert [k.victim for k in loaded[2]] == ["Fade"]  # no newer read: unchanged
    assert loaded[3] is None


def test_only_a_frame_reader_says_whose_entry_it_is(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    marked = [_entry("ally", "enemy", "Jett", 0.9, True)]
    rows = [
        {"sample": _sample(0), "sec": 0.0, "feed": marked},
        {"sample": _sample(1), "sec": 1.0, "feed": marked, "feed_reader": READER_VERSION},
        {"sample": _sample(2), "sec": 2.0, "feed": marked},
        {"sample": _sample(3), "sec": 3.0, "feed": marked},
    ]
    newer = [
        {"sample": _sample(2), "sec": 2.0, "feed": marked, "feed_reader": READER_VERSION},
        {"sample": _sample(3), "sec": 3.0, "feed": marked, "feed_reader": "kill_feed_v2"},
    ]
    features, feed = tmp_path / "f.jsonl", tmp_path / "feed.jsonl"
    features.write_text("\n".join(json.dumps(r) for r in rows), "utf-8")
    feed.write_text("\n".join(json.dumps(r) for r in newer), "utf-8")
    loaded = load_second_records(features, feed_path=feed)
    kills = [kill for record in loaded for kill in record.observation.feed or ()]
    assert [(k.killer_team, k.victim) for k in kills] == [("ally", "Jett")] * 4
    assert [(k.frame_read, k.recorder_killer) for k in kills] == [
        (False, False), (True, True), (True, True), (False, False)]
    assert [record.feed_frame_unread for record in loaded] == [True, False, False, True]
    assert "キルフィード2行" in caplog.text


def test_a_missing_reread_file_is_an_error(tmp_path: Path) -> None:
    features = tmp_path / "f.jsonl"
    features.write_text(json.dumps({"sample": _sample(0), "sec": 0.0}), "utf-8")
    with pytest.raises(FileNotFoundError):
        load_second_records(features, feed_path=tmp_path / "none.jsonl")
