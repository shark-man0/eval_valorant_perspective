"""The AI coach's requests, answered by the Codex CLI on this computer.

The CLI signs in with the user's ChatGPT account and uses that plan's allowance instead
of an API key. It runs once per request with no access to files, commands or the web, and
keeps no session of it.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from valorant_ai_coach.ai.coach import AiCoachUnavailableError

REASONING_EFFORT = "high"
# One Round took 1.5 to 3.5 minutes; the CLI repeats failed connections on its own.
REQUEST_TIMEOUT_SEC = 1800.0
STATUS_TIMEOUT_SEC = 30.0
# Part of the result cache's key: raise it when the request below changes.
CODEX_CLIENT_ID = f"codex-cli-v1:{REASONING_EFFORT}"

# The request needs none of the CLI's tools. Without these it cannot read this computer's
# files, start programs or open web pages, whatever a text in a game image says.
_OFF = (
    "shell_tool", "unified_exec", "view_image", "apps", "plugins", "browser_use",
    "computer_use", "image_generation", "multi_agent", "hooks",
)
_SETTINGS = (
    f"model_reasoning_effort={REASONING_EFFORT}", "web_search=disabled",
    "approval_policy=never", *(f"features.{name}=false" for name in _OFF),
)
# With a key in its environment the CLI would use the API, which costs money.
_KEYS = frozenset({
    "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL",
})
# Keywords that the CLI's strict structured output refuses. The coach checks the answer
# against the whole schema, which the request also holds as text.
_UNSUPPORTED = frozenset({
    "$schema", "$id", "title", "minLength", "maxLength", "uniqueItems", "allOf",
})
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class CodexCliError(AiCoachUnavailableError):
    """The Codex CLI cannot be used, or gave no answer. The text is for the user."""


@dataclass(frozen=True, slots=True)
class CodexResponse:
    """What the coach reads from a Responses API answer."""

    output_text: str
    usage: Mapping[str, Any] | None
    status: str = "completed"


def _strict_schema(node: Any, *, names: bool = False) -> Any:
    """The part of a JSON Schema that strict structured output accepts."""
    if isinstance(node, list):
        return [_strict_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    if names:  # the keys are property names, not keywords
        return {key: _strict_schema(value) for key, value in node.items()}
    strict = {
        key: _strict_schema(value, names=key in {"properties", "$defs"})
        for key, value in node.items() if key not in _UNSUPPORTED
    }
    if "const" in strict:
        strict = {"type": "string", "enum": [strict["const"]]}
    if "properties" in strict:
        strict["required"] = list(strict["properties"])
        strict["additionalProperties"] = False
    return strict


def _environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key.upper() not in _KEYS}


def _popen_options() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"start_new_session": True}


def _stop(process: subprocess.Popen[str]) -> None:
    """End the CLI with the programs it started: its launcher is a separate program."""
    if process.poll() is not None:
        return
    with suppress(OSError, subprocess.TimeoutExpired):
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True,
                check=False, timeout=10, **_popen_options(),
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    if process.poll() is None:
        process.kill()


def _find(configured: str) -> str:
    command = configured.strip() or "codex"
    found = shutil.which(os.path.expanduser(command))
    if found is None:
        raise CodexCliError(
            f"Codex CLIが見つかりません（{command}）。インストールするか、"
            "設定画面で場所を指定してください。"
        )
    return found


def check_sign_in(configured: str) -> str:
    """The CLI's path. Raises unless it is signed in with a ChatGPT account."""
    command = _find(configured)
    try:
        done = subprocess.run(
            [command, "login", "status"], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", check=False,
            env=_environment(), timeout=STATUS_TIMEOUT_SEC, **_popen_options(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CodexCliError(f"Codex CLIを実行できません: {type(exc).__name__}") from exc
    if done.returncode or "chatgpt" not in (done.stdout + done.stderr).lower():
        raise CodexCliError(
            "Codex CLIがChatGPTのアカウントでログインしていません。"
            "ターミナルで codex login を実行してください。"
        )
    return command


class CodexCliClient:
    """Stands in for the OpenAI client of ``OpenAICoach``: one CLI run per request."""

    def __init__(self, executable: str, *, timeout_sec: float = REQUEST_TIMEOUT_SEC) -> None:
        self.executable = executable
        self.timeout_sec = timeout_sec
        self.responses = self
        self._lock = threading.Lock()
        self._running: set[subprocess.Popen[str]] = set()
        self._closed = False

    def close(self) -> None:
        """Stop the runs in progress; the coach calls this when the user cancels."""
        with self._lock:
            self._closed = True
            running = list(self._running)
        for process in running:
            _stop(process)

    def create(
        self, *, model: str, instructions: str, input: Sequence[Mapping[str, Any]],
        text: Mapping[str, Any], **_: Any,
    ) -> CodexResponse:
        if not _MODEL_ID.fullmatch(model):
            raise CodexCliError(f"Codex CLIのモデルIDが正しくありません: {model}")
        texts: list[str] = []
        images: list[bytes] = []
        for part in input[0]["content"]:
            if part["type"] == "input_text":
                texts.append(str(part["text"]))
            else:
                images.append(base64.b64decode(str(part["image_url"]).split(",", 1)[1]))
        schema = text["format"]["schema"]
        command = check_sign_in(self.executable)
        with tempfile.TemporaryDirectory(
            prefix="valorant-codex-", ignore_cleanup_errors=True,
        ) as folder:
            root = Path(folder)
            (root / "empty").mkdir()
            (root / "schema.json").write_text(
                json.dumps(_strict_schema(schema), ensure_ascii=False), encoding="utf-8"
            )
            arguments: list[str] = []
            for index, image in enumerate(images):
                name = f"frame-{index:03d}.jpg"
                (root / name).write_bytes(image)
                arguments += ["-i", name]
            # The names are relative to ``root``: on Windows the launcher is a batch file,
            # which would misread some characters of a full path.
            output, code = self._run([
                command, "exec", *arguments, "--json", "--ephemeral", "--skip-git-repo-check",
                "--ignore-user-config", "--ignore-rules", "--sandbox", "read-only",
                "-m", model, *(item for value in _SETTINGS for item in ("-c", value)),
                "--output-schema", "schema.json", "-o", "answer.txt", "-C", "empty", "-",
            ], self._prompt(instructions, schema, texts, len(images)), root)
            answer = root / "answer.txt"
            result = answer.read_text(encoding="utf-8") if answer.is_file() else ""
        usage, error = self._events(output)
        if code != 0 or not result.strip():
            raise CodexCliError(self._message(error, code))
        return CodexResponse(output_text=result, usage=usage)

    @staticmethod
    def _prompt(
        instructions: str, schema: Any, texts: Sequence[str], images: int
    ) -> str:
        return "\n\n".join([
            instructions,
            "これは採点だけの依頼です。コマンドの実行、ファイルの読み書き、Web検索はせず、"
            "この文章と添付画像だけで判断してください。",
            f"添付画像は {images} 枚で、round_package.frames と同じ順です"
            "（1枚目が frames[0]）。各画像の動画時刻は frames[].time_sec です。"
            if images else "この依頼に画像はありません。",
            "出力が満たす必要のある正式なJSON Schema（条件付きの制約と文字数も守ること）:\n"
            + json.dumps(schema, ensure_ascii=False, separators=(",", ":")),
            "入力データ:\n" + "\n".join(texts),
        ])

    def _run(self, command: list[str], prompt: str, folder: Path) -> tuple[str, int]:
        with self._lock:
            if self._closed:
                raise CodexCliError("Codex CLIの採点を止めました。")
            try:
                process = subprocess.Popen(
                    command, cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                    env=_environment(), **_popen_options(),
                )
            except OSError as exc:
                raise CodexCliError(
                    f"Codex CLIを実行できません: {type(exc).__name__}"
                ) from exc
            self._running.add(process)
        try:
            output, _ = process.communicate(prompt, timeout=self.timeout_sec)
        except subprocess.TimeoutExpired as exc:
            raise CodexCliError(
                f"Codex CLIの返事が{self.timeout_sec / 60:.0f}分以内にありませんでした。"
            ) from exc
        finally:
            _stop(process)
            with self._lock:
                self._running.discard(process)
        return output, process.returncode

    @staticmethod
    def _events(output: str) -> tuple[Mapping[str, Any] | None, str]:
        """The token counts and the last error of the CLI's JSON Lines."""
        usage: Mapping[str, Any] | None = None
        error = ""
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                usage = event["usage"]
            elif event.get("type") in {"error", "turn.failed"}:
                detail = event.get("error")
                message = detail.get("message") if isinstance(detail, dict) else None
                error = str(event.get("message") or message or error)
        return usage, error

    @staticmethod
    def _message(error: str, code: int) -> str:
        shown = f"（Codex CLIの表示: {error[:300]}）" if error else f"（終了コード {code}）"
        if "usage limit" in error.lower():
            return (
                "ChatGPTの契約で使える枠を使い切りました。枠が戻ってから、履歴で解析を選んで"
                f"再開すると、残りのRoundを採点します{shown}"
            )
        return f"Codex CLIで採点できませんでした{shown}"


__all__ = [
    "CODEX_CLIENT_ID", "CodexCliClient", "CodexCliError", "CodexResponse", "check_sign_in",
]
