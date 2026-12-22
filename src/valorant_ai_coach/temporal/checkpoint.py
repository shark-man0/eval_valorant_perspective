"""Private, exact-binding native observation checkpoints for development runs.

Every save writes a new, content-addressed pass file and then replaces the manifest,
which is the only commit point. A crash at any moment leaves the manifest naming a
whole older generation or a whole newer one; the pass file of the other generation is
never read and is removed by the next successful save.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from .evidence import digest

SCHEMA = "native_observation_checkpoint_v2"
_TEMPORARY = re.compile(r"\..+\.[0-9a-f]{32}\.tmp")


class ObservationCheckpoint:
    def __init__(self, directory: Path, binding: dict[str, Any]):
        self.directory = directory.expanduser().resolve()
        if self.directory.exists() and not self.directory.is_dir():
            raise ValueError("Checkpoint path must be a directory")
        if any((p / ".git").exists() for p in (self.directory, *self.directory.parents)):
            raise ValueError("Private checkpoint directory outside Git required")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.manifest_path = self.directory / "manifest_PRIVATE.json"
        if self.manifest_path.exists():
            manifest = self._read(self.manifest_path)
            if (
                manifest.get("schema") != SCHEMA
                or manifest.get("binding") != binding
            ):
                raise ValueError("Checkpoint binding mismatch")
            if not isinstance(manifest.get("epoch"), str) or len(manifest["epoch"]) != 32:
                raise ValueError("Invalid checkpoint epoch")
            if not isinstance(manifest.get("passes"), dict):
                raise ValueError("Invalid checkpoint manifest")
        else:
            # A crash before the first commit can leave only an unfinished write.
            if any(not _TEMPORARY.fullmatch(p.name) for p in self.directory.iterdir()):
                raise ValueError("Unmanifested checkpoint data")
            manifest = {
                "schema": SCHEMA,
                "binding": binding,
                "epoch": uuid.uuid4().hex,
                "passes": {},
            }
            self._atomic_json(self.manifest_path, manifest)
        self.manifest = manifest

    @property
    def epoch(self) -> str:
        value = self.manifest["epoch"]
        assert isinstance(value, str)
        return value

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("Invalid or truncated checkpoint") from exc
        if not isinstance(value, dict):
            raise ValueError("Invalid checkpoint object")
        return value

    @staticmethod
    def _payload(value: dict[str, Any]) -> bytes:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")

    @classmethod
    def _atomic_json(cls, path: Path, value: dict[str, Any]) -> None:
        cls._atomic_bytes(path, cls._payload(value))

    @staticmethod
    def _atomic_bytes(path: Path, payload: bytes) -> None:
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as handle:
                os.chmod(temporary, 0o600)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        if os.name == "posix":
            # The renamed entry must be on disk before anything that refers to it.
            descriptor = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    @staticmethod
    def _pass_file(name: str, sha256: str) -> str:
        return f"{name}.{sha256}_PRIVATE.json"

    def _remove_superseded(self, name: str, current: str) -> None:
        """Drop other generations of one pass and unfinished writes, after a commit."""
        generation = re.compile(re.escape(name) + r"\.[0-9a-f]{64}_PRIVATE\.json")
        for path in self.directory.iterdir():
            if path.name != current and (
                generation.fullmatch(path.name) or _TEMPORARY.fullmatch(path.name)
            ):
                # The commit already succeeded: a file that cannot be removed now (for
                # example one still open on Windows) stays unread until a later save.
                with contextlib.suppress(OSError):
                    path.unlink()

    def load(self, name: str, request: dict[str, Any]) -> tuple[list[dict[str, Any]], bool] | None:
        entry = self.manifest["passes"].get(name)
        if entry is None:
            return None
        if entry.get("request") != request or entry.get("file") != self._pass_file(
            name, str(entry.get("sha256"))
        ):
            raise ValueError("Checkpoint pass request mismatch")
        path = self.directory / entry["file"]
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise ValueError("Missing checkpoint pass") from exc
        if hashlib.sha256(payload).hexdigest() != entry.get("sha256"):
            raise ValueError("Checkpoint pass checksum mismatch")
        value = self._read(path)
        if value.get("request") != request or value.get("epoch") != self.epoch:
            raise ValueError("Checkpoint pass identity mismatch")
        rows = value.get("records")
        if not isinstance(rows, list) or not rows:
            raise ValueError("Empty checkpoint pass")
        if digest(rows) != value.get("records_digest"):
            raise ValueError("Checkpoint rows changed")
        if type(value.get("complete")) is not bool:
            raise ValueError("Checkpoint completion flag missing")
        return rows, value["complete"]

    def save(
        self, name: str, request: dict[str, Any], rows: list[dict[str, Any]], *, complete: bool
    ) -> None:
        if not rows:
            raise ValueError("Checkpoint pass must be nonempty")
        payload = self._payload(
            {
                "request": request,
                "epoch": self.epoch,
                "records": rows,
                "records_digest": digest(rows),
                "complete": complete,
            }
        )
        sha256 = hashlib.sha256(payload).hexdigest()
        filename = self._pass_file(name, sha256)
        self._atomic_bytes(self.directory / filename, payload)
        updated = {
            **self.manifest,
            "passes": {
                **self.manifest["passes"],
                name: {
                    "file": filename,
                    "request": request,
                    "sha256": sha256,
                },
            },
        }
        self._atomic_json(self.manifest_path, updated)
        self.manifest = updated
        self._remove_superseded(name, filename)

    def size_bytes(self) -> int:
        return sum(p.stat().st_size for p in self.directory.iterdir() if p.is_file())
