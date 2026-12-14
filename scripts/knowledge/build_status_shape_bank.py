"""Build a private status-word bank from explicitly supplied external fonts.

Requires the optional GUI dependencies for Qt's font rasterizer. Recording
images and labels are not accepted. This tool does not qualify recognition.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from valorant_ai_coach.hud.status_shapes import ALL_WORDS, BANK_NAME, MANIFEST_NAME, normalized_mask


def build(fonts: list[Path], output: Path) -> dict[str, Any]:
    output = output.resolve()
    if output.exists() or any((p / ".git").exists() for p in (output, *output.parents)):
        raise ValueError("A new directory outside Git is required")
    if not fonts or len({p.resolve() for p in fonts}) != len(fonts):
        raise ValueError("Distinct external font files required")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import __version__ as qt_binding_version
    from PySide6.QtCore import QPointF, qVersion
    from PySide6.QtGui import QGlyphRun, QGuiApplication, QImage, QPainter, QRawFont

    app = QGuiApplication.instance() or QGuiApplication([])
    assert app is not None
    pins = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in fonts}
    arrays, entries, faces = {}, [], []
    for path in fonts:
        for size in range(16, 25):
            raw = QRawFont(str(path), float(size))
            if (not raw.isValid()
                    or not all(raw.supportsCharacter(ord(c)) for w in ALL_WORDS for c in w)):
                raise ValueError("Every supplied font must directly support all status characters")
            if size == 16:
                faces.append({"name": path.name, "sha256": pins[path],
                              "family": raw.familyName(), "style": raw.styleName()})
            for word in sorted(ALL_WORDS):
                indexes = raw.glyphIndexesForString(word)
                advances = raw.advancesForGlyphIndexes(indexes)
                positions, x = [], 0.
                for advance in advances:
                    positions.append(QPointF(x, 0.))
                    x += advance.x()
                glyphs = QGlyphRun()
                glyphs.setRawFont(raw)
                glyphs.setGlyphIndexes(indexes)
                glyphs.setPositions(positions)
                image = QImage(300, 60, QImage.Format.Format_RGB888)
                image.fill(0)
                painter = QPainter(image)
                painter.setPen("white")
                painter.drawGlyphRun(QPointF(10., 40.), glyphs)
                painter.end()
                buffer = np.frombuffer(image.constBits(), np.uint8)
                pixels = buffer.reshape(60, image.bytesPerLine())[:, :900].reshape(60, 300, 3)
                gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
                mask = normalized_mask(np.asarray(gray > 128, dtype=np.uint8))
                if mask is None:
                    raise ValueError("Font did not produce a readable literal status shape")
                key = f"template_{len(entries):04d}"
                arrays[key] = mask
                entries.append({"key": key, "word": word, "font_sha256": pins[path],
                                "size": size, "family": raw.familyName(), "style": raw.styleName()})
    if any(hashlib.sha256(p.read_bytes()).hexdigest() != sha for p, sha in pins.items()):
        raise ValueError("Font changed during rendering")
    output.mkdir(parents=True, mode=0o700)
    np.savez_compressed(output / BANK_NAME, **arrays)
    manifest = {
        "schema": "synthetic_status_shape_bank_v2", "template_origin": "fixed_external_fonts",
        "recording_pixel_templates": 0, "fonts": faces, "templates": entries,
        "renderer": {"name": "Qt QRawFont direct glyphs", "qt": qVersion(),
                     "pyside": qt_binding_version, "binary_threshold": 128,
                     "builder_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},
        "sha256": hashlib.sha256((output / BANK_NAME).read_bytes()).hexdigest(),
        "formal_outputs": 0, "independently_qualified": 0,
    }
    (output / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                       encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--font", action="append", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = build(args.font, args.output)
    print(json.dumps({"templates": len(result["templates"]), "fonts": len(result["fonts"]),
                      "formal_outputs": 0, "independently_qualified": 0}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
