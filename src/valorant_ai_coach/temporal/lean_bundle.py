"""Read a canonical timeline bundle without its embedded Map observation payloads.

A canonical ``timeline_PRIVATE.json`` holds, next to the per-second states the evaluation
uses, the full Map observation payloads of every second (``seconds[].map_observations``),
of every native frame (``native_frames.*.map``) and the shared ``observations`` table.
They are about nine tenths of the file (2.4 GB of 2.7 GB on a full match), and the
evaluation reads none of them: Map results reach it through the separate development
Map report, bound to the same file by its SHA-256.

``load_lean_bundle`` streams the file with the standard library decoder, one second,
frame or observation at a time, and leaves those payloads out, so memory stays near the
size of what is kept rather than several times the file size. Every dropped field is
listed under ``lean_omitted_fields`` so a reader that needed one fails loudly instead of
seeing an empty value.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

OMITTED_SECOND_FIELDS = ("map_observations",)
OMITTED_FRAME_FIELDS = ("map",)
OMITTED_TOP_LEVEL = ("observations",)
_CHUNK = 1 << 22
_WHITESPACE = " \t\n\r"


def _complete_utf8(data: bytes) -> int:
    """Length of the longest prefix that does not end inside a UTF-8 sequence."""
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 != 0x80:  # ASCII or the lead byte of a sequence
            size = 1 if byte < 0x80 else 2 if byte >> 5 == 0b110 else (
                3 if byte >> 4 == 0b1110 else 4)
            return len(data) - back if size > back else len(data)
    return len(data)


class _Reader:
    """Incremental JSON tokens over a text stream, using ``raw_decode`` for values."""

    def __init__(self, stream: IO[bytes]) -> None:
        self._stream = stream
        self._pending = b""  # an incomplete UTF-8 sequence carried to the next block
        self._decoder = json.JSONDecoder()
        self._buffer = ""
        self._pos = 0
        self._eof = False
        self.sha256 = hashlib.sha256()

    def _fill(self) -> bool:
        if self._eof:
            return False
        block = self._stream.read(_CHUNK)
        self.sha256.update(block)
        data = self._pending + block
        if not block:
            self._eof = True
            cut = len(data)  # anything left must now decode completely
        else:
            cut = _complete_utf8(data)
        self._pending = data[cut:]
        self._buffer = self._buffer[self._pos:] + data[:cut].decode("utf-8")
        self._pos = 0
        return True

    def _peek(self) -> str:
        while True:
            while self._pos < len(self._buffer) and self._buffer[self._pos] in _WHITESPACE:
                self._pos += 1
            if self._pos < len(self._buffer):
                return self._buffer[self._pos]
            if not self._fill():
                raise ValueError("Unexpected end of JSON")

    def expect(self, char: str) -> None:
        if self._peek() != char:
            raise ValueError(f"Expected {char!r} in the timeline JSON")
        self._pos += 1

    def take(self, char: str) -> bool:
        if self._peek() == char:
            self._pos += 1
            return True
        return False

    def value(self) -> Any:
        self._peek()
        while True:
            try:
                value, end = self._decoder.raw_decode(self._buffer, self._pos)
            except json.JSONDecodeError:
                if not self._fill():
                    raise
                continue
            # A value that ends exactly at the end of the buffer may continue (a number
            # split across blocks): read more and decode it again.
            if end == len(self._buffer) and not self._eof and self._fill():
                continue
            self._pos = end
            return value

    def items(self) -> Iterator[None]:
        """Positions the reader at each element of the array that starts here."""
        self.expect("[")
        if self.take("]"):
            return
        while True:
            yield None
            if self.take("]"):
                return
            self.expect(",")

    def members(self) -> Iterator[str]:
        """Each key of the object that starts here; the caller then reads its value."""
        self.expect("{")
        if self.take("}"):
            return
        while True:
            key = self.value()
            if not isinstance(key, str):
                raise ValueError("Object keys must be strings")
            self.expect(":")
            yield key
            if self.take("}"):
                return
            self.expect(",")

    def finish(self) -> None:
        if self._peek_end():
            return
        raise ValueError("Unexpected data after the timeline JSON")

    def _peek_end(self) -> bool:
        try:
            self._peek()
        except ValueError:
            return True
        return False

    def drain(self) -> None:
        while self._fill():
            pass


def _open(path: Path) -> IO[bytes]:
    if path.suffix == ".gz":
        return gzip.GzipFile(filename=path, mode="rb")  # type: ignore[return-value]
    return path.open("rb")


def read_lean_bundle(stream: IO[bytes]) -> tuple[dict[str, Any], str]:
    """The bundle without its Map payloads, and the SHA-256 of all bytes read."""
    reader = _Reader(stream)
    bundle: dict[str, Any] = {}
    omitted: list[str] = []
    for key in reader.members():
        if key == "seconds":
            seconds = []
            for _ in reader.items():
                row = reader.value()
                if isinstance(row, dict):
                    for field in OMITTED_SECOND_FIELDS:
                        row.pop(field, None)
                seconds.append(row)
            bundle[key] = seconds
            omitted.extend(f"seconds[].{f}" for f in OMITTED_SECOND_FIELDS)
        elif key == "native_frames":
            frames: dict[str, Any] = {}
            for frame_key in reader.members():
                frame = reader.value()
                if isinstance(frame, dict):
                    for field in OMITTED_FRAME_FIELDS:
                        frame.pop(field, None)
                frames[frame_key] = frame
            bundle[key] = frames
            omitted.extend(f"native_frames.*.{f}" for f in OMITTED_FRAME_FIELDS)
        elif key in OMITTED_TOP_LEVEL:
            for _ in reader.members():
                reader.value()  # decoded one entry at a time and released
            omitted.append(key)
        else:
            bundle[key] = reader.value()
    reader.finish()
    reader.drain()
    bundle["lean_omitted_fields"] = omitted
    return bundle, reader.sha256.hexdigest()


def load_lean_bundle(path: Path) -> tuple[dict[str, Any], str]:
    """``read_lean_bundle`` of a ``.json`` or ``.json.gz`` file.

    The returned SHA-256 is of the bytes read: the file itself, or the decompressed JSON
    for ``.gz``.
    """
    with _open(path) as stream:
        return read_lean_bundle(stream)
