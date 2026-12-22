import gzip
import hashlib
import json
from pathlib import Path
from typing import BinaryIO

import pytest

from scripts.round_context import extract_minimap_features as extractor


def arguments(root: Path, output: Path) -> list[str]:
    return ["--video", str(root / "video"), "--source-id", "match",
            "--scratch", str(root / "scratch"), "--out", str(output)]


@pytest.mark.parametrize("inside", [False, True])
def test_output_and_unrelated_files_survive(tmp_path: Path, monkeypatch, inside: bool) -> None:
    work = tmp_path / "scratch" / "match"
    crops = work / "crops"
    crops.mkdir(parents=True)
    (crops / "notes.txt").write_bytes(b"keep")
    (work / "notes.txt").write_bytes(b"keep")
    video = tmp_path / "video"
    video.write_bytes(b"original")
    output = (work / "results" if inside else tmp_path) / "features.gz"
    output.parent.mkdir(exist_ok=True)
    previous_partial = output.with_suffix(".gz.part")
    previous_partial.write_bytes(b"keep")

    def decode(raw: BinaryIO, folder: Path, budget: float) -> bool:
        assert raw.read() == b"original"
        (folder / "stream.json").write_text(
            '{"start_pts_tick": 0, "time_base": "1/30"}', encoding="utf-8",
        )
        (folder / "rows.jsonl").write_text('{"pts": 0, "gold": [], "red": []}\n', encoding="utf-8")
        (crops / "0.png").write_bytes(b"generated")
        return True

    monkeypatch.setattr(extractor, "decode", decode)
    for _ in range(2):
        assert extractor.main(arguments(tmp_path, output)) == 0
        with gzip.open(output, "rt", encoding="utf-8") as handle:
            header, row = map(json.loads, handle)
        assert header["source_sha256"] == hashlib.sha256(video.read_bytes()).hexdigest()
        assert header["keyframes"] == 1 and row["pts"] == 0
        assert not (crops / "0.png").exists()
        assert (crops / "notes.txt").read_bytes() == b"keep"
        assert (work / "notes.txt").read_bytes() == b"keep"
        assert previous_partial.read_bytes() == b"keep"


@pytest.mark.parametrize("expected", [None, b"AAAA", b"BBBB"])
@pytest.mark.parametrize("decoded", [False, True])
def test_replaced_video_does_not_modify_checkpoint(tmp_path: Path, monkeypatch,
                                                   expected: bytes | None, decoded: bool) -> None:
    work = tmp_path / "scratch" / "match"
    output = tmp_path / "features.gz"
    output.write_bytes(b"previous result")
    video = tmp_path / "video"
    video.write_bytes(b"AAAA")
    argv = arguments(tmp_path, output)
    assert extractor.main([*argv, "--budget", "0"]) == 3
    rows = work / "rows.jsonl"
    rows.write_bytes(b'{"pts": 123}\n')
    if decoded:
        (work / "decoded").touch()
    video.write_bytes(b"BBBB")
    monkeypatch.setattr(extractor, "decode", lambda *_: pytest.fail("decoded changed bytes"))
    if expected:
        argv.extend(["--expected-sha256", hashlib.sha256(expected).hexdigest()])
    with pytest.raises(SystemExit, match="Source bytes differ"):
        extractor.main(argv)
    assert rows.read_bytes() == b'{"pts": 123}\n'
    saved_hash = (work / extractor.SHA_FILE).read_text(encoding="utf-8")
    assert saved_hash == hashlib.sha256(b"AAAA").hexdigest()
    assert output.read_bytes() == b"previous result"


def test_wrong_catalog_hash_refused_before_budget_pause(tmp_path: Path) -> None:
    (tmp_path / "video").write_bytes(b"wrong")
    argv = arguments(tmp_path, tmp_path / "features.gz")
    with pytest.raises(SystemExit, match="catalog"):
        extractor.main([*argv, "--budget", "0", "--expected-sha256", "a" * 64])
    assert not (tmp_path / "scratch/match" / extractor.SHA_FILE).exists()


@pytest.mark.parametrize("name", ["rows.jsonl", "crops/result.gz", ".minimap-features.lock"])
def test_output_cannot_replace_checkpoint(tmp_path: Path, name: str) -> None:
    (tmp_path / "video").write_bytes(b"video")
    work = tmp_path / "scratch" / "match"
    with pytest.raises(SystemExit) as error:
        extractor.main(arguments(tmp_path, work / name))
    assert error.value.code == 2
    assert not (work / extractor.SHA_FILE).exists()


def test_resumed_video_matches_uninterrupted_decode(tmp_path: Path) -> None:
    av = pytest.importorskip("av")
    import numpy as np

    video = tmp_path / "video"
    # Binary MP4 container and video packets, following the extractor's PyAV convention.
    open_container = av.open
    with open_container(str(video), "w", format="mp4") as container:
        stream = container.add_stream("mpeg4", rate=1)
        stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
        stream.codec_context.gop_size = 1
        encode_video = stream.encode
        for level in (0, 80, 160):
            pixels = np.full((48, 64, 3), level, dtype=np.uint8)
            frame = av.VideoFrame.from_ndarray(pixels, format="bgr24")
            for packet in encode_video(frame):
                container.mux(packet)
        for packet in encode_video():
            container.mux(packet)

    output = tmp_path / "scratch/match/result.gz"
    argv = arguments(tmp_path, output)
    assert extractor.main([*argv, "--budget", "0"]) == 3  # hash saved
    assert extractor.main([*argv, "--budget", "0"]) == 3  # first keyframe saved
    rows_path = tmp_path / "scratch/match/rows.jsonl"
    assert len(rows_path.read_text(encoding="utf-8").splitlines()) == 1
    assert extractor.main(argv) == 0
    baseline = tmp_path / "uninterrupted.gz"
    assert extractor.main(arguments(tmp_path, baseline)) == 0
    result = gzip.decompress(output.read_bytes())
    assert result == gzip.decompress(baseline.read_bytes())
    header, *rows = map(json.loads, result.splitlines())
    assert header["keyframes"] == len({row["pts"] for row in rows}) == len(rows) == 3


def test_unbound_checkpoint_is_preserved(tmp_path: Path) -> None:
    (tmp_path / "video").write_bytes(b"new")
    work = tmp_path / "scratch" / "match"
    work.mkdir(parents=True)
    rows = work / "rows.jsonl"
    rows.write_bytes(b"old rows")
    with pytest.raises(SystemExit, match="no source hash"):
        extractor.main(arguments(tmp_path, tmp_path / "result.gz"))
    assert rows.read_bytes() == b"old rows"
    assert not (work / extractor.SHA_FILE).exists()


def test_legacy_rows_are_not_certified_by_rehashing_the_video(tmp_path: Path) -> None:
    (tmp_path / "video").write_bytes(b"original")
    work = tmp_path / "scratch/match"
    work.mkdir(parents=True)
    (work / "source_sha256.txt").write_text(
        hashlib.sha256(b"original").hexdigest(), encoding="utf-8",
    )
    (work / "rows.jsonl").write_bytes(b"possibly mixed rows")
    output = tmp_path / "result.gz"
    with pytest.raises(SystemExit, match="legacy scratch checkpoint"):
        extractor.main(arguments(tmp_path, output))
    assert not output.exists()
    assert (work / "rows.jsonl").read_bytes() == b"possibly mixed rows"
