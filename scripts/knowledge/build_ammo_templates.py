"""Build the private magazine-digit templates from TRAIN crop archives.

Same procedure as ``build_score_templates.py``: development-time labels from
the Tesseract CLI (a crop is used only when Tesseract returns exactly one digit
per segmented glyph), per-digit medians, TRAIN-only sources enforced against
the dataset registry, lineage in the manifest. Explicit hash-bound provisional
TRAIN annotations may override OCR; UNKNOWN regions are excluded. The app never
calls Tesseract.

    PYTHONPATH=src python3 scripts/knowledge/build_ammo_templates.py \
        --cache CACHE --registry dataset_registry.json --catalog CATALOG \
        --video-hashes HASHES CROPS/*.zip
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np

from valorant_ai_coach.knowledge.ammo_reader import (
    GLYPH_SIZE,
    MANIFEST_NAME,
    TEMPLATE_NAME,
    magazine_glyphs,
    normalise,
    reserve_glyphs,
)
from valorant_ai_coach.knowledge.ammo_training_labels import ReviewedAmmoLabels
from valorant_ai_coach.knowledge.template_lineage import train_sources
from valorant_ai_coach.learning.archives import CropArchive
from valorant_ai_coach.recordings.catalog import RecordingCatalog


def tesseract_digits(gray_window: np.ndarray, workdir: Path, factor: int = 3) -> str:
    big = 255 - cv2.resize(gray_window, None, fx=factor, fy=factor,
                           interpolation=cv2.INTER_CUBIC)
    path = workdir / "w.png"
    cv2.imwrite(str(path), big)
    result = subprocess.run(
        ["tesseract", str(path), "-", "--psm", "7", "-c", "tessedit_char_whitelist=0123456789"],
        capture_output=True, text=True, encoding="utf-8", check=False)
    return result.stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--stride", type=int, default=3, help="use every Nth sample")
    parser.add_argument("--registry", type=Path, required=True,
                        help="continual-learning dataset_registry.json; only TRAIN is accepted")
    parser.add_argument("--catalog", type=Path, required=True,
                        help="recording catalog root (journal.jsonl); learning split must be TRAIN")
    parser.add_argument("--video-hashes", type=Path)
    parser.add_argument("--reviewed-labels", type=Path,
                        help="hash-bound provisional TRAIN crop annotations; requires stride 1")
    parser.add_argument("archives", type=Path, nargs="+")
    args = parser.parse_args()
    if args.stride < 1:
        parser.error("--stride must be positive")
    if args.reviewed_labels is not None and args.stride != 1:
        parser.error("--reviewed-labels requires --stride 1")
    resolved = args.cache.resolve()
    if any((p / ".git").exists() for p in (resolved, *resolved.parents)):
        parser.error("keep TRAIN templates and fitting diagnostics outside Git")
    out = args.cache / "hud_templates"
    if (out / TEMPLATE_NAME).exists() or (out / MANIFEST_NAME).exists():
        parser.error("keep existing ammo models intact; choose a new private cache")
    if shutil.which("tesseract") is None:
        raise SystemExit("tesseract CLI not found (development-time dependency)")
    hashes = (json.loads(args.video_hashes.read_text(encoding="utf-8"))
              if args.video_hashes else None)
    sources, lineage = train_sources(args.registry, args.archives,
                                     catalog=RecordingCatalog(args.catalog), video_hashes=hashes)
    if len({s.source_id for s in sources}) != len(sources):
        raise ValueError("One TRAIN archive per source is required")
    reviewed = (None if args.reviewed_labels is None
                else ReviewedAmmoLabels(args.reviewed_labels, sources))
    archive_shas = {s.source_id: s.archive_sha256 for s in sources}
    stacks: dict[int, list[np.ndarray]] = {d: [] for d in range(10)}
    reserve_stacks: dict[int, list[np.ndarray]] = {d: [] for d in range(10)}
    crops_seen = labelled = reserve_labelled = 0
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for path in sorted(args.archives):
            archive = CropArchive(path)
            archive_sha = archive_shas[archive.video_id]
            for index, sample in enumerate(archive.iter_samples(("ammo",))):
                if index % args.stride or "ammo" not in sample.crops:
                    continue
                small, small_boxes = reserve_glyphs(sample.crops["ammo"])
                has_reserve, reserve_text = ((False, None) if reviewed is None else reviewed.text(
                    archive_sha, sample.sec, "reserve", sample.crops["ammo"]))
                if (has_reserve and reserve_text is not None
                        and len(reserve_text) != len(small_boxes)):
                    raise ValueError("Reviewed reserve value and segmented glyph count differ")
                if 1 <= len(small_boxes) <= 3:
                    text = ((reserve_text or "") if has_reserve
                            else tesseract_digits(small, work, factor=4))
                    if len(text) == len(small_boxes) and text.isdigit():
                        reserve_labelled += 1
                        for char, box in zip(text, small_boxes, strict=True):
                            reserve_stacks[int(char)].append(normalise(small, box))
                gray, boxes = magazine_glyphs(sample.crops["ammo"])
                has_magazine, magazine_text = ((False, None) if reviewed is None else reviewed.text(
                    archive_sha, sample.sec, "magazine", sample.crops["ammo"]))
                if has_magazine and magazine_text is not None and len(magazine_text) != len(boxes):
                    raise ValueError("Reviewed magazine value and segmented glyph count differ")
                if not 1 <= len(boxes) <= (3 if has_magazine else 2):
                    continue
                crops_seen += 1
                text = ((magazine_text or "") if has_magazine else tesseract_digits(gray, work))
                if len(text) != len(boxes) or not text.isdigit():
                    continue
                labelled += 1
                for char, box in zip(text, boxes, strict=True):
                    stacks[int(char)].append(normalise(gray, box))
            archive.close()
    # Recheck the actual input bytes and current catalog after reading the crops.
    catalog = RecordingCatalog(args.catalog)
    current_sources, current_lineage = train_sources(
        args.registry, args.archives, catalog=catalog, video_hashes=hashes)
    if (sources != current_sources
            or lineage["registry_sha256"] != current_lineage["registry_sha256"]):
        raise ValueError("TRAIN inputs changed during fitting")
    lineage = current_lineage
    review_meta = None if reviewed is None else reviewed.finish()
    out = args.cache / "hud_templates"
    out.mkdir(parents=True, exist_ok=True)
    diagnostic = {"glyphs_per_digit": {str(d): len(v) for d, v in stacks.items()},
                  "reserve_glyphs_per_digit": {str(d): len(v) for d, v in reserve_stacks.items()},
                  "lineage": lineage, "reviewed_labels": review_meta,
                  "formal_outputs": 0, "independently_qualified": 0}
    (out / "fit_counts_PRIVATE.json").write_text(json.dumps(diagnostic, indent=2) + "\n",
                                                encoding="utf-8")
    for name, table in (("magazine", stacks), ("reserve", reserve_stacks)):
        missing = [d for d, stack in table.items() if len(stack) < 5]
        if missing:
            raise SystemExit(f"too few labelled {name} glyphs for digits {missing}")
    digits = np.stack([np.median(np.stack(stacks[d]), axis=0)
                       for d in range(10)]).astype(np.float32)
    reserve = np.stack([np.median(np.stack(reserve_stacks[d]), axis=0)
                        for d in range(10)]).astype(np.float32)
    assert digits.shape == reserve.shape == (10, GLYPH_SIZE[1], GLYPH_SIZE[0])
    buffer = io.BytesIO()
    np.savez(buffer, digits=digits, reserve=reserve)
    data = buffer.getvalue()
    (out / TEMPLATE_NAME).write_bytes(data)
    manifest = {
        "name": TEMPLATE_NAME,
        "sha256": hashlib.sha256(data).hexdigest(),
        "labelled_crops": labelled,
        "segmented_crops": crops_seen,
        "glyphs_per_digit": {str(d): len(stacks[d]) for d in range(10)},
        "reserve_labelled_crops": reserve_labelled,
        "reserve_glyphs_per_digit": {str(d): len(reserve_stacks[d]) for d in range(10)},
        "archives": len(args.archives),
        "stride": args.stride,
        "builder_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "lineage": lineage,
        "reviewed_labels": review_meta,
        "origin": ("DEVELOPMENT/TRAIN recordings, labelled by Tesseract with "
                   "explicit provisional TRAIN overrides when supplied "
                   "(private; derived from game footage)"),
    }
    (out / MANIFEST_NAME).write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    parents = [s.catalog_recording_id for s in sources]
    if reviewed is not None:
        parents.append(catalog.register_artifact(
            kind="labels", parents=reviewed.parents, path=reviewed.path,
            producer={"name": "provisional_TRAIN_ammo_crop_labels_v1",
                      "label_source": reviewed.label_source, "status": "provisional"}))
    producer = {"name": "TRAIN_ammo_digit_templates_v1",
                "implementation_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "manifest_sha256": hashlib.sha256((out / MANIFEST_NAME).read_bytes()).hexdigest()}
    receipt = hashlib.sha256(json.dumps(producer, sort_keys=True).encode("utf-8")).hexdigest()
    catalog.register_artifact(
        kind="model", parents=parents, path=out / TEMPLATE_NAME,
        artifact_id=f"model_{manifest['sha256'][:12]}_{receipt[:12]}", producer=producer)
    print(json.dumps(manifest["glyphs_per_digit"]), labelled, crops_seen,
          json.dumps(manifest["reserve_glyphs_per_digit"]), reserve_labelled)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
