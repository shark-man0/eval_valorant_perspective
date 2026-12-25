"""Render the word templates of ``knowledge.label_reader`` from an open font.

The Japanese client draws the region name above the minimap and the weapon name in
the inventory in a typeface whose shapes Noto Sans JP (SIL Open Font License 1.1)
reproduces closely. The words come from the committed knowledge file, so neither a
recording nor a game file is an input, and the output may be committed. The font
itself is not.

Pillow is a development-time dependency of this script only. Get the two fonts
(``Sans/SubsetOTF/JP`` of https://github.com/notofonts/noto-cjk), then:

    PYTHONPATH=src python3 scripts/knowledge/build_label_templates.py --fonts DIR

The font hashes are pinned: another font release needs new measurements first. Update
the file's hash in ``source_ledger_v1.json`` after a rebuild.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import zlib
from pathlib import Path
from typing import Any

import numpy as np

from valorant_ai_coach.knowledge.catalog import DEFAULT_VERSION, KNOWLEDGE_DIR
from valorant_ai_coach.knowledge.label_reader import TEMPLATE_SCHEMA, template_path
from valorant_ai_coach.resources import resource_path

FONT_SHA256 = {
    "NotoSansJP-Medium.otf": "f396a3b57256e4515be9cb41f7aac54766d654890082a9f1b5c2451b5c093d8a",
    "NotoSansJP-Bold.otf": "1b0edfb500b73a4fa8a4fcaae1bbbd403994e08e73e3e0da37e70d3853f42c5f",
}
# Font size and extra letter spacing in pixels at 1080p. Chosen on the frames that the
# repository contains (one match): the best mean correlation over the sizes tried.
STYLES = {
    "location": ("NotoSansJP-Medium.otf", 19.0, 0.0),
    "weapon": ("NotoSansJP-Bold.otf", 13.3, 1.7),
}
SUPERSAMPLE = 8
MARGIN = 2  # empty pixels kept around the ink: the strokes' surroundings count too


def render(text: str, font: Path, size: float, tracking: float) -> dict[str, Any]:
    """One word: its pixels, their offset from the text origin, and its advance."""
    from PIL import Image, ImageDraw, ImageFont  # development-time dependency

    face = ImageFont.truetype(str(font), size * SUPERSAMPLE)
    pad = 4
    width = round((size + tracking) * len(text)) + 2 * pad + 4
    height = round(size * 2)
    canvas = Image.new("L", (width * SUPERSAMPLE, height * SUPERSAMPLE))
    draw = ImageDraw.Draw(canvas)
    x = 0.0
    for character in text:
        draw.text((x + pad * SUPERSAMPLE, 0), character, font=face, fill=255)
        x += face.getlength(character) + tracking * SUPERSAMPLE
    image = np.asarray(canvas.resize((width, height), Image.Resampling.BOX), np.uint8)
    rows, columns = np.nonzero(image > 20)
    y0, y1 = max(0, int(rows.min()) - MARGIN), int(rows.max()) + 1 + MARGIN
    x0, x1 = max(0, int(columns.min()) - MARGIN), int(columns.max()) + 1 + MARGIN
    ink = image[y0:y1, x0:x1]
    return {
        "text": text, "advance": round(x / SUPERSAMPLE, 2), "offset": [x0 - pad, y0],
        "size": [ink.shape[1], ink.shape[0]],
        "pixels": base64.b64encode(zlib.compress(ink.tobytes(), 9)).decode("ascii"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fonts", type=Path, required=True)
    parser.add_argument("--version", default=DEFAULT_VERSION)
    parser.add_argument("--output", type=Path, help="default: the committed file")
    args = parser.parse_args()
    for name, expected in FONT_SHA256.items():
        if hashlib.sha256((args.fonts / name).read_bytes()).hexdigest() != expected:
            raise SystemExit(f"{name} is not the pinned font file")
    source = f"{KNOWLEDGE_DIR}/valorant_content_ja_{args.version}.json"
    data = resource_path(source).read_bytes()
    content = json.loads(data.decode("utf-8"))
    words = {
        "location": sorted({part for row in content["maps"] for callout in row[2]
                            for part in (callout[0], callout[1])}),
        "weapon": sorted({row[1] for row in content["weapons"]}),
    }
    styles = {}
    for kind, (font, size, tracking) in STYLES.items():
        styles[kind] = {
            "font": font, "font_sha256": FONT_SHA256[font], "size_px": size,
            "tracking_px": tracking,
            "words": [render(word, args.fonts / font, size, tracking) for word in words[kind]],
        }
    result = {
        "schema": TEMPLATE_SCHEMA, "language": "ja-JP", "game_version": args.version,
        "words_from": source, "words_sha256": hashlib.sha256(data).hexdigest(),
        "source_id": "noto_sans_jp", "styles": styles,
    }
    output = args.output or resource_path(source).parent / Path(template_path(args.version)).name
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(result, ensure_ascii=False, indent=1) + "\n")
    print(output, hashlib.sha256(output.read_bytes()).hexdigest())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
