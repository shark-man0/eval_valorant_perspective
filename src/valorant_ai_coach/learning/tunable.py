"""Declared tunable thresholds of the rule-based recognisers (development only).

The rule modules keep their constants as module attributes. ``config/
tunable_parameters_v1.json`` names the ones an automatic cycle may try, with the
default the code holds and the candidates to try. :func:`overlay` sets chosen values
for the duration of a ``with`` block and restores the code defaults afterwards.

Nothing here changes a default in the code. A tuned set is applied only where a
development run asks for it; the independent evaluation path accepts no overlay.
Loading the declaration checks that every attribute exists and still holds the
declared default, so a code change that moves a default is caught instead of tuning
a value that no longer means what the declaration says.
"""

from __future__ import annotations

import hashlib
import importlib
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

SCHEMA = "tunable_parameters_v1"
DEFAULT_PATH = Path(__file__).resolve().parents[3] / "config" / "tunable_parameters_v1.json"
_TYPES = ("int", "float", "fraction")


def _convert(kind: str, value: Any) -> Any:
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"int expected, got {value!r}")
        return value
    if kind == "float":
        return float(value)
    return Fraction(str(value))


def _plain(value: Any) -> Any:
    """JSON form of a value (Fractions as strings)."""
    return str(value) if isinstance(value, Fraction) else value


@dataclass(frozen=True)
class Parameter:
    name: str
    module: str
    attr: str
    kind: str
    default: Any
    candidates: tuple[Any, ...]
    domains: tuple[str, ...]
    note: str = ""

    def convert(self, value: Any) -> Any:
        out = _convert(self.kind, value)
        if out not in self.candidates:
            raise ValueError(f"{self.name}: {value!r} is not a declared candidate")
        return out


class ParameterSpace:
    def __init__(self, parameters: list[Parameter]) -> None:
        self.parameters = {p.name: p for p in parameters}
        if len(self.parameters) != len(parameters):
            raise ValueError("Duplicate tunable parameter names")

    @classmethod
    def load(cls, path: Path = DEFAULT_PATH, *, check_code: bool = True) -> ParameterSpace:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("schema") != SCHEMA:
            raise ValueError(f"{path}: schema {SCHEMA} expected")
        params = []
        for item in doc["parameters"]:
            kind = item["type"]
            if kind not in _TYPES:
                raise ValueError(f"{item['name']}: unknown type {kind}")
            default = _convert(kind, item["default"])
            candidates = tuple(_convert(kind, c) for c in item["candidates"])
            if default not in candidates:
                raise ValueError(f"{item['name']}: the default must be one of the candidates")
            params.append(Parameter(item["name"], item["module"], item["attr"], kind, default,
                                    candidates, tuple(item.get("domains", ())),
                                    item.get("note", "")))
        space = cls(params)
        if check_code:
            space.check_code()
        return space

    def check_code(self) -> None:
        for p in self.parameters.values():
            module = importlib.import_module(p.module)
            if not hasattr(module, p.attr):
                raise ValueError(f"{p.name}: {p.module}.{p.attr} does not exist")
            current = getattr(module, p.attr)
            if current != p.default:
                raise ValueError(f"{p.name}: the code holds {current!r}, "
                                 f"the declaration says {p.default!r}")

    def defaults(self) -> dict[str, Any]:
        return {name: p.default for name, p in self.parameters.items()}

    def normalise(self, values: Mapping[str, Any]) -> dict[str, Any]:
        """Full set: declared defaults updated with ``values`` (validated)."""
        out = self.defaults()
        for name, value in values.items():
            if name not in self.parameters:
                raise ValueError(f"Unknown tunable parameter {name}")
            out[name] = self.parameters[name].convert(value)
        return out

    def to_json(self, values: Mapping[str, Any]) -> dict[str, Any]:
        return {name: _plain(v) for name, v in sorted(self.normalise(values).items())}

    def changed(self, values: Mapping[str, Any]) -> dict[str, Any]:
        full = self.normalise(values)
        return {n: _plain(v) for n, v in sorted(full.items())
                if v != self.parameters[n].default}


def fingerprint(values: Mapping[str, Any]) -> str:
    payload = json.dumps({k: _plain(v) for k, v in sorted(values.items())}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@contextmanager
def overlay(space: ParameterSpace, values: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """Set ``values`` on the rule modules inside the block; restore afterwards."""
    full = space.normalise(values)
    saved: list[tuple[Any, str, Any]] = []
    try:
        for name, value in full.items():
            p = space.parameters[name]
            module = importlib.import_module(p.module)
            saved.append((module, p.attr, getattr(module, p.attr)))
            setattr(module, p.attr, value)
        yield full
    finally:
        for module, attr, value in reversed(saved):
            setattr(module, attr, value)


def load_values(path: Path) -> dict[str, Any]:
    """Read a tuned set written by the automatic cycle (``active_parameters.json``)."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("schema") != "tuned_parameter_set_v1":
        raise ValueError(f"{path}: tuned_parameter_set_v1 expected")
    values = doc["values"]
    if not isinstance(values, dict):
        raise ValueError(f"{path}: values must be an object")
    return dict(values)
