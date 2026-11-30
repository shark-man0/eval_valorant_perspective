from __future__ import annotations

import gzip
import hashlib
import io
import json
from pathlib import Path

import pytest

from valorant_ai_coach.temporal import lean_bundle


def _bundle() -> dict:
    return {
        "version": "development_application_timeline_v1", "formal_outputs": 0,
        "source": {"source_id": "s", "name": "試合 ① 🎯 é"},  # 2, 3 and 4 byte sequences
        "seconds": [{"timestamp": i, "value": 12345.678 + i, "flag": i % 2 == 0,
                     "map_observations": {"payload": list(range(50))}, "note": None}
                    for i in range(40)],
        "native_frames": {f"k{i}": {"sample": {"tick": 10 ** 12 + i},
                                    "map": {"big": "x" * 300}} for i in range(30)},
        "observations": {f"o{i}": {"rows": [1.5, -2e-3, "é"]} for i in range(25)},
        "events": {"a": [1, 2, 3]}, "empty_list": [], "empty_map": {},
    }


def _expected(bundle: dict) -> dict:
    expected = json.loads(json.dumps(bundle))
    for row in expected["seconds"]:
        row.pop("map_observations")
    for frame in expected["native_frames"].values():
        frame.pop("map")
    expected.pop("observations")
    return expected


@pytest.mark.parametrize("chunk", [1, 7, 64, 1 << 22])
def test_lean_read_equals_the_full_read_without_map_payloads(monkeypatch, chunk: int) -> None:
    monkeypatch.setattr(lean_bundle, "_CHUNK", chunk)  # values split at every position
    raw = json.dumps(_bundle(), ensure_ascii=False, indent=1).encode("utf-8")
    bundle, sha = lean_bundle.read_lean_bundle(io.BytesIO(raw))
    omitted = bundle.pop("lean_omitted_fields")
    assert bundle == _expected(_bundle())
    assert set(omitted) == {"seconds[].map_observations", "native_frames.*.map",
                            "observations"}
    assert sha == hashlib.sha256(raw).hexdigest()


def test_gzip_files_are_read_and_hashed_after_decompression(tmp_path: Path) -> None:
    raw = json.dumps(_bundle()).encode("utf-8")
    path = tmp_path / "timeline_PRIVATE.json.gz"
    path.write_bytes(gzip.compress(raw))
    bundle, sha = lean_bundle.load_lean_bundle(path)
    assert sha == hashlib.sha256(raw).hexdigest()
    assert len(bundle["seconds"]) == 40


@pytest.mark.parametrize("text", ['{"seconds": [1, 2', '{"a": 1} {"b": 2}', '[1, 2]',
                                  '{"a": 1,}'])
def test_broken_or_extra_json_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        lean_bundle.read_lean_bundle(io.BytesIO(text.encode("utf-8")))


def test_a_broken_utf8_ending_is_refused() -> None:
    raw = json.dumps({"a": "試合"}, ensure_ascii=False).encode("utf-8")
    with pytest.raises(UnicodeDecodeError):
        lean_bundle.read_lean_bundle(io.BytesIO(raw[:-3]))
