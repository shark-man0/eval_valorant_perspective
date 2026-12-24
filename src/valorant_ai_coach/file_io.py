"""Small file helpers shared by the package.

``temporal``, ``hud``, ``visual``, ``ally_entry``, ``video`` and ``rounds`` keep their own
copies on purpose: hashes of those source files are stored in checkpoints, reviewed
quality reports and measurement caches, so editing one of them invalidates saved work.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any

_CHUNK = 8 * 1024 * 1024


def sha256_file(path: Path) -> str:
    """SHA-256 of a file of any size, read in blocks."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(_CHUNK):
            digest.update(block)
    return digest.hexdigest()


def write_json_atomic(path: Path, value: Any, *, indent: int | None = None) -> None:
    """Replace ``path`` in one step, so that a crash leaves the old file or the new one."""
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=indent)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json_lines(path: Path) -> list[str]:
    """The lines of a JSON-lines file.

    ``str.splitlines`` also breaks at U+0085, U+2028 and U+2029, which JSON written with
    ``ensure_ascii=False`` keeps as they are inside a string.
    """
    lines = path.read_text(encoding="utf-8").split("\n")
    return lines[:-1] if lines[-1] == "" else lines
