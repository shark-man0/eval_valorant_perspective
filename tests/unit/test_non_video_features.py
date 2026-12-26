"""Synthetic non-video application features: no recordings, screenshots or API calls."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from valorant_ai_coach.non_video.features import NonVideoFeatures, _atomic_write
from valorant_ai_coach.non_video.profiles import ProfileStore
from valorant_ai_coach.settings import AppSettings, SettingsStore
from valorant_ai_coach.storage.repository import SQLiteRepository


def fixture(tmp_path: Path) -> tuple[SQLiteRepository, NonVideoFeatures]:
    repo = SQLiteRepository(tmp_path / "store.db", clips_dir=tmp_path / "clips")
    repo.create_match("match1", tmp_path / "source.mp4", status="completed")
    repo.create_match("match2", tmp_path / "other.mp4", status="partial")
    repo.create_match("empty", tmp_path / "empty.mp4", status="completed")
    repo.save_analysis_result({
        "match_id": "match1", "round_no": 1, "evaluations": [
            {"evaluation_id": "e-good", "primary_rule_id": "AIM-02",
             "label": "good", "confidence": 0.95,
             "title": "<script>alert(1)</script>", "reason": "=HYPERLINK(\"x\")",
             "fact_refs": ["F1"], "evidence_range": {"start_sec": 29, "end_sec": 31},
             "improvement": None},
            {"evaluation_id": "e-unknown", "primary_rule_id": "MOV-01",
             "label": "unscored", "confidence": 0.3,
             "reason": "映像不足", "unscored_reason_code": "missing_required_fact",
             "missing_information": ["カメラ視点が不明"]},
        ]
    })
    repo.save_analysis_result({
        "match_id": "match2", "round_no": 3, "evaluations": [
            {"evaluation_id": "e-improve", "primary_rule_id": "AIM-02",
             "label": "improve", "confidence": 0.85,
             "reason": "静止が必要", "improvement": "停止して撃つ"},
        ]
    })
    return repo, NonVideoFeatures(repo)


def test_report_formats_are_safe_and_keep_original_evaluations(
    tmp_path: Path,
) -> None:
    repo, app = fixture(tmp_path)
    before = repo.list_evaluations("match1")
    for kind in ("html", "csv", "json"):
        destination = tmp_path / f"report.{kind}"
        app.export_report("match1", destination, kind)
        output = destination.read_text(encoding="utf-8")
        assert "sk-secret" not in output
        assert str(tmp_path) not in output
        if kind == "html":
            assert "<script>" not in output
            assert "&lt;script&gt;" in output
        if kind == "csv":
            values = list(csv.reader(output.splitlines()))
            reason_index = values[0].index("reason")
            assert values[1][reason_index].startswith("'=HYPERLINK")
        if kind == "json":
            data = json.loads(output)
            assert data["export_format_version"] == 1
            assert data["counts"] == {"good": 1, "improve": 0, "unscored": 1}
            assert data["evaluations"][1]["label"] == "unscored"
            assert data["evaluations"][1]["improvement"] is None
    assert before == repo.list_evaluations("match1")


def test_empty_match_and_incomplete_match_statistics(tmp_path: Path) -> None:
    _, app = fixture(tmp_path)
    stats = app.statistics()
    assert stats["match_count"] == 3
    assert stats["evaluable_match_count"] == 1
    assert stats["incomplete_match_count"] == 1
    assert stats["matches_without_evaluations"] == 1
    assert stats["counts"] == {"good": 1, "improve": 1, "unscored": 1}
    assert stats["good_share_of_scored"] == 0.5
    assert stats["by_rule"] == {"AIM-02": 2, "MOV-01": 1}


def test_search_combined_filters_and_stable_paging(tmp_path: Path) -> None:
    _, app = fixture(tmp_path)
    result = app.search(rule="AIM-02", label="good", keyword="HYPERLINK")
    assert [r["evaluation_id"] for r in result] == ["e-good"]
    assert app.search(rule="AIM-02", label="unscored") == []
    assert app.search(keyword="' OR 1=1 --") == []
    first_page = app.search(limit=1)
    second_page = app.search(limit=1, offset=1)
    assert first_page[0]["evaluation_id"] != second_page[0]["evaluation_id"]
    assert first_page == app.search(limit=1)
    assert app.search(category_rules=("MOV-01",))[0]["evaluation_id"] == "e-unknown"
    with pytest.raises(ValueError):
        app.search(limit=10000)


def test_comparison_never_invents_skill_score(tmp_path: Path) -> None:
    _, app = fixture(tmp_path)
    result = app.compare("match1", "match2")
    assert result["match1"]["counts"]["unscored"] == 1
    assert result["match2"]["status"] == "partial"
    assert "skill_score" not in str(result)
    with pytest.raises(ValueError):
        app.compare("match1", "match1")


def test_feedback_is_independent_persistent_and_cascades(tmp_path: Path) -> None:
    repo, app = fixture(tmp_path)
    original = repo.list_evaluations("match1")
    app.save_feedback("e-good", "inappropriate", "理由が弱い")
    app.save_feedback("e-good", "pending", "")
    reopened = NonVideoFeatures(SQLiteRepository(tmp_path / "store.db"))
    assert reopened.feedback("e-good")["verdict"] == "pending"
    assert reopened.feedback("e-good")["memo"] == ""
    assert original == repo.list_evaluations("match1")
    with pytest.raises(KeyError):
        app.save_feedback("not-an-evaluation", "valid", "")
    repo.delete_match("match1")
    assert app.feedback("e-good") is None


def test_usage_unknown_cost_and_restart_persistence(tmp_path: Path) -> None:
    _, app = fixture(tmp_path)
    app.record_usage("ai_coach", "mock-model", "response_received", 100, 50)
    app.record_usage("ai_coach", "mock-model", "transport_error")
    app.record_usage("ai_coach", "mock-model", "cache_hit", cache_hit=True)
    before = app.usage()
    assert all(entry["estimated_cost"] is None for entry in before)
    assert before[0]["cache_hit"] == 1
    assert before[0]["total_tokens"] is None
    rates = {"mock-model": {
        "input_per_million": 1.0, "output_per_million": 2.0, "currency": "USD"
    }}
    after = app.usage(rates)
    priced = next(entry for entry in after if entry["input_tokens"] == 100)
    assert priced["estimated_cost"] == pytest.approx(0.0002)
    assert priced["total_tokens"] == 150
    assert all(x["estimated_cost"] is None for x in after if x["input_tokens"] is None)
    assert len(NonVideoFeatures(SQLiteRepository(tmp_path / "store.db")).usage()) == 3
    with pytest.raises(ValueError):
        app.record_usage("ai_coach", "model", "ok", -1)


def insert_usage(app: NonVideoFeatures, rows: list[tuple[Any, ...]]) -> None:
    with app._connect() as db:
        db.executemany(
            """INSERT INTO api_usage_events(
               recorded_at,feature,model,status,input_tokens,output_tokens,cache_hit)
               VALUES(?,'ai_coach',?,'x',?,?,?)""",
            rows,
        )


def test_usage_totals_count_every_event_without_a_row_limit(tmp_path: Path) -> None:
    _, app = fixture(tmp_path)
    insert_usage(app, [
        (f"2026-11-{1 + i % 30:02}T12:00:00+00:00", "m", 1000 + i, 10, 0) for i in range(2500)
    ])
    rates = {"m": {"input_per_million": 1.0, "output_per_million": 2.0, "currency": "USD"}}
    totals = app.usage_totals(rates, month="2026-11")
    assert totals["event_count"] == totals["priced_count"] == 2500
    assert totals["input_tokens"] == sum(1000 + i for i in range(2500))
    pages = [app.usage(rates, offset=offset) for offset in (0, 2000)]
    assert [len(page) for page in pages] == [2000, 500]
    rows = [row for page in pages for row in page]
    assert len({row["id"] for row in rows}) == 2500
    assert totals["cost_by_currency"] == {
        "USD": pytest.approx(sum(row["estimated_cost"] for row in rows))
    }
    for page in ({"limit": 0}, {"limit": 2001}, {"offset": -1}):
        with pytest.raises(ValueError):
            app.usage(rates, **page)


def test_usage_totals_keep_unknown_apart_and_split_months_in_utc(tmp_path: Path) -> None:
    _, app = fixture(tmp_path)
    insert_usage(app, [
        ("2026-10-31T23:59:59.999999+00:00", "usd", 1_000_000, 0, 0),
        ("2026-11-01T00:00:00+00:00", "usd", 1_000_000, 1_000_000, 0),
        ("2026-11-30T23:59:59.999999+00:00", "jpy", 2_000_000, 0, 0),
        ("2026-11-15T00:00:00+00:00", "usd", None, None, 0),
        ("2026-11-15T00:00:00+00:00", "usd", 500, None, 0),
        ("2026-11-15T00:00:00+00:00", "no-price", 700, 7, 0),
        ("2026-11-15T00:00:00+00:00", "usd", None, None, 1),
        ("2026-12-01T00:00:00+00:00", "usd", 1_000_000, 0, 0),
    ])
    rates = {
        "usd": {"input_per_million": 1.0, "output_per_million": 2.0, "currency": "USD"},
        "jpy": {"input_per_million": 150.0, "output_per_million": 300.0, "currency": "JPY"},
    }
    assert app.usage_totals(rates, month="2026-11") == {
        "event_count": 6, "priced_count": 2, "cache_hit_count": 1, "unknown_count": 3,
        "input_tokens": 3_000_700, "output_tokens": 1_000_007,
        "cost_by_currency": {"JPY": 300.0, "USD": 3.0},
    }
    assert app.usage_totals(rates)["event_count"] == 8
    assert app.usage_totals(rates)["cost_by_currency"]["USD"] == 5.0
    empty = app.usage_totals(rates, month="2025-01")
    assert empty["event_count"] == 0 and empty["cost_by_currency"] == {}
    for month in ("2026-13", "2026-1", "2026-11-01"):
        with pytest.raises(ValueError):
            app.usage_totals(rates, month=month)


def test_atomic_file_write_failure_preserves_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    destination = tmp_path / "existing.json"
    destination.write_text('{"original":true}', encoding="utf-8")
    def fail(_src: Any, _dst: Any) -> None:
        raise PermissionError("denied")
    monkeypatch.setattr("valorant_ai_coach.non_video.features.os.replace", fail)
    with pytest.raises(PermissionError):
        _atomic_write(destination, '{"destroyed":true}')
    assert destination.read_text(encoding="utf-8") == '{"original":true}'
    assert sorted(p.name for p in tmp_path.iterdir()) == ["existing.json"]


def test_profile_roundtrip_key_omission_and_safe_import(
    tmp_path: Path,
) -> None:
    class Credentials:
        value: str | None = None
        def get_password(self, _a: str, _b: str) -> str | None:
            return self.value
        def set_password(self, _a: str, _b: str, password: str) -> None:
            self.value = password

    credentials = Credentials()
    store = SettingsStore(tmp_path / "settings.json", credential_backend=credentials)
    store.save(AppSettings.defaults(tmp_path))
    store.set_api_key("sk-test-secret-987654321")
    profiles = ProfileStore(store)
    profiles.create("標準")
    export = tmp_path / "profile.json"
    profiles.export_file("標準", export)
    contents = export.read_text(encoding="utf-8")
    assert "sk-test-secret" not in contents
    assert "api_key" not in contents
    assert "data_dir" not in contents
    profiles.rename("標準", "別設定")
    profiles.import_file(export, "取込")
    assert profiles.list_names() == ["別設定", "取込"]
    malformed = tmp_path / "malformed.json"
    malformed.write_text('{"version":1,"settings":{"data_dir":"/oops"}}', encoding="utf-8")
    with pytest.raises(ValueError):
        profiles.import_file(malformed, "危険")
    assert store.load().data_dir == tmp_path
    profiles.delete("別設定")


def test_an_imported_profile_cannot_choose_programs_or_switch_on_sending(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.json")
    store.save(AppSettings(data_dir=tmp_path, ffmpeg_path="my-ffmpeg"))
    profiles = ProfileStore(store)
    path = tmp_path / "from-elsewhere.json"
    path.write_text(json.dumps({"version": 1, "settings": {
        "ffmpeg_path": "other-program", "ffprobe_path": "other-program", "mock_ai": False,
        "ai_provider": "codex_cli", "codex_path": "other-program",
        "visual_semantic_enabled": True, "mock_case_id": "TC-030"}}), encoding="utf-8")
    profiles.import_file(path, "取込")

    class Backend:
        def update_settings(self, values: dict) -> None:
            store.update(values)

    profiles.activate("取込", Backend())
    active = store.load()
    assert (active.ffmpeg_path, active.ffprobe_path) == ("my-ffmpeg", "ffprobe")
    assert active.mock_ai and not active.visual_semantic_enabled
    assert (active.ai_provider, active.codex_path) == ("openai_api", "codex")
    assert active.mock_case_id == "TC-030"


def test_migration_preserves_existing_data_when_reopened(tmp_path: Path) -> None:
    repo, features = fixture(tmp_path)
    features.save_feedback("e-good", "valid", "OK")
    for _ in range(3):
        NonVideoFeatures(SQLiteRepository(repo.path))
    assert repo.list_evaluations("match1")[0]["evaluation_id"] == "e-good"
    with sqlite3.connect(repo.path) as con:
        assert con.execute("SELECT COUNT(*) FROM non_video_migrations").fetchone()[0] == 1
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
