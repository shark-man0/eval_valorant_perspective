"""The coach through the Codex CLI, with a stand-in program for the CLI."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_ai_coach import ROOT, load_json, output, package
from valorant_ai_coach.ai import AiCoachCancelled, FileResultCache, OpenAICoach
from valorant_ai_coach.ai.codex_cli import (
    CODEX_CLIENT_ID,
    CodexCliClient,
    CodexCliError,
    check_sign_in,
)
from valorant_ai_coach.bootstrap import build_services
from valorant_ai_coach.schema_validation import SchemaValidator
from valorant_ai_coach.settings import AppSettings, SettingsStore
from valorant_ai_coach.ui.backend import BackendFacade

PROGRAM = '''
import json, os, sys, time
from pathlib import Path
here = Path(__file__).parent
plan = json.loads((here / "plan.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
if args == ["login", "status"]:
    print(plan["login"], file=sys.stderr)
    sys.exit(plan.get("login_code", 0))
prompt = sys.stdin.buffer.read().decode("utf-8")
images = [args[i + 1] for i, a in enumerate(args) if a == "-i"]
(here / "call.json").write_text(json.dumps({
    "args": args, "prompt": prompt, "cwd": os.getcwd(), "files": sorted(os.listdir()),
    "images": [len(Path(name).read_bytes()) for name in images],
    "schema": json.loads(Path(args[args.index("--output-schema") + 1]).read_text("utf-8")),
    "keys": sorted(k for k in os.environ if "API_KEY" in k),
}), encoding="utf-8")
time.sleep(plan.get("sleep", 0))
for event in plan["events"]:
    print(json.dumps(event))
if plan.get("answer") is not None:
    Path(args[args.index("-o") + 1]).write_text(plan["answer"], encoding="utf-8")
sys.exit(plan.get("code", 0))
'''
DONE = {"type": "turn.completed", "usage": {"input_tokens": 900, "output_tokens": 80}}


class Cli:
    """A program that answers as the plan says, started as the npm launcher is."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder / "co dex"
        self.folder.mkdir()
        (self.folder / "program.py").write_text(PROGRAM, encoding="utf-8")
        if os.name == "nt":
            self.path = self.folder / "codex.cmd"
            self.path.write_text(
                f'@"{sys.executable}" "%~dp0program.py" %*\r\n', encoding="utf-8"
            )
        else:
            self.path = self.folder / "codex"
            self.path.write_text(
                f'#!/bin/sh\n"{sys.executable}" "$(dirname "$0")/program.py" "$@"\n', "utf-8"
            )
            self.path.chmod(0o755)
        self.plan()

    def plan(self, **values: Any) -> None:
        self._plan = {"login": "Logged in using ChatGPT", "events": [DONE], **values}
        (self.folder / "plan.json").write_text(json.dumps(self._plan), encoding="utf-8")

    @property
    def call(self) -> dict[str, Any]:
        return load_json(self.folder / "call.json")


@pytest.fixture
def cli(tmp_path: Path) -> Cli:
    return Cli(tmp_path)


def codex_coach(cli: Cli, **kwargs: Any) -> OpenAICoach:
    rules = load_json(ROOT / "config" / "valorant_evaluation_rules_v4.json")
    return OpenAICoach(
        model="gpt-test", rules_by_id={rule["id"]: rule for rule in rules["rules"]},
        validator=SchemaValidator(), client_factory=lambda: CodexCliClient(str(cli.path)),
        client_id=CODEX_CLIENT_ID, **kwargs,
    )


def answer() -> str:
    return json.dumps({**output(), "not_evaluated": []}, ensure_ascii=False)


def test_a_round_is_judged_by_the_cli_without_keys_tools_or_a_stored_session(
    cli: Cli, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("CODEX_API_KEY", "secret")
    cli.plan(answer=answer())
    usage = []

    class Usage:
        def record_usage(self, *args: Any, **kwargs: Any) -> None:
            usage.append((args, kwargs["input_tokens"], kwargs["output_tokens"]))

    result = codex_coach(cli, usage_recorder=Usage()).evaluate(package(), ["AIM-02"])
    assert [item["label"] for item in result["evaluations"]] == ["good"]
    call = cli.call
    args = call["args"]
    assert args[0] == "exec" and args[-1] == "-"
    assert args[args.index("-m") + 1] == "gpt-test"
    assert args[args.index("--sandbox") + 1] == "read-only"
    assert {"--ephemeral", "--ignore-user-config", "--ignore-rules"} <= set(args)
    settings = [args[i + 1] for i, item in enumerate(args) if item == "-c"]
    assert {"model_reasoning_effort=high", "web_search=disabled",
            "features.shell_tool=false"} <= set(settings)
    assert call["keys"] == []
    assert "あなたはVALORANTのプレイレビューAIです" in call["prompt"]
    assert '"candidate_rule_ids":["AIM-02"]' in call["prompt"]
    assert not Path(call["cwd"]).exists()
    # An API price for the same model must not apply to these runs.
    assert usage == [
        (("ai_coach", f"gpt-test ({CODEX_CLIENT_ID})", "response_received"), 900, 80)]


def test_the_images_and_a_strict_schema_are_handed_over_as_files(cli: Cli) -> None:
    cli.plan(answer="{}")
    schema = {
        "$schema": "x", "type": "object", "required": ["a"], "allOf": [{"if": {}}],
        "properties": {"title": {"type": "string", "minLength": 3}, "a": {"const": "1"}},
    }
    response = CodexCliClient(str(cli.path)).create(
        model="gpt-test", instructions="指示",
        input=[{"role": "user", "content": [
            {"type": "input_text", "text": "本文"},
            {"type": "input_image", "image_url": "data:image/jpeg;base64,YWJj"},
            {"type": "input_image", "image_url": "data:image/jpeg;base64,YWJjZA=="},
        ]}],
        text={"format": {"schema": schema}}, store=False,
    )
    assert response.output_text == "{}"
    call = cli.call
    assert call["images"] == [3, 4]
    assert call["files"] == ["empty", "frame-000.jpg", "frame-001.jpg", "schema.json"]
    assert "添付画像は 2 枚" in call["prompt"] and "minLength" in call["prompt"]
    assert call["schema"] == {
        "type": "object", "required": ["title", "a"], "additionalProperties": False,
        "properties": {"title": {"type": "string"}, "a": {"type": "string", "enum": ["1"]}},
    }


@pytest.mark.parametrize(("message", "shown"), [
    ("You've hit your usage limit. Try again at 3:46 PM.", "枠を使い切りました"),
    ("stream disconnected", "採点できませんでした"),
])
def test_a_failed_run_says_why_and_is_not_repeated(cli: Cli, message: str, shown: str) -> None:
    cli.plan(events=[{"type": "turn.failed", "error": {"message": message}}], code=1)
    with pytest.raises(CodexCliError, match=shown) as error:
        codex_coach(cli).evaluate(package(), ["AIM-02"])
    assert message in str(error.value)


@pytest.mark.parametrize("login", [
    {"login": "Not logged in", "login_code": 1},
    {"login": "Logged in using an API key - sk-***"},
])
def test_only_a_chatgpt_sign_in_is_used(cli: Cli, login: dict[str, Any]) -> None:
    cli.plan(answer=answer(), **login)
    with pytest.raises(CodexCliError, match="codex login"):
        codex_coach(cli).evaluate(package(), ["AIM-02"])
    assert not (cli.folder / "call.json").exists()


def test_a_missing_cli_and_an_unsafe_model_name_are_refused(cli: Cli) -> None:
    with pytest.raises(CodexCliError, match="見つかりません"):
        check_sign_in(str(cli.folder / "none"))
    with pytest.raises(CodexCliError, match="モデルID"):
        CodexCliClient(str(cli.path)).create(
            model="a&b", instructions="", input=[{"content": []}], text={})


def test_cancelling_ends_the_cli_with_its_child(cli: Cli) -> None:
    cli.plan(answer=answer(), sleep=60)
    cancel = threading.Event()
    errors: list[BaseException] = []
    judge = codex_coach(cli)

    def run() -> None:
        try:
            judge.evaluate(package(), ["AIM-02"], cancel_event=cancel)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 30
    while not (cli.folder / "call.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    client = judge.client
    assert isinstance(client, CodexCliClient)
    process = next(iter(client._running))
    cancel.set()
    thread.join(30)
    assert [type(error) for error in errors] == [AiCoachCancelled]
    assert process.wait(15) != 0
    assert judge.client is not client  # the next Round starts with a usable client


def test_the_answers_of_the_api_and_the_cli_are_cached_apart(cli: Cli, tmp_path: Path) -> None:
    cli.plan(answer=answer())
    cache = FileResultCache(tmp_path / "cache")
    codex_coach(cli, cache=cache).evaluate(package(), ["AIM-02"])
    (cli.folder / "call.json").unlink()
    codex_coach(cli, cache=cache).evaluate(package(), ["AIM-02"])
    assert not (cli.folder / "call.json").exists()
    api = codex_coach(cli, cache=cache)
    api.client_id = ""
    api.evaluate(package(), ["AIM-02"])
    assert (cli.folder / "call.json").exists()


class NoCredentials:
    def get_password(self, _service: str, _username: str) -> str | None:
        return None

    def set_password(self, _service: str, _username: str, _password: str) -> None:
        raise AssertionError("no key is stored")


def test_the_app_uses_the_cli_without_an_api_key_and_reports_its_problems(
    cli: Cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    store = SettingsStore(tmp_path / "settings.json", credential_backend=NoCredentials())
    store.save(AppSettings.defaults(tmp_path / "data"))
    backend = BackendFacade(store)
    with pytest.raises(RuntimeError, match="APIキー"):
        backend.update_settings({"mock_ai": False})
    backend.update_settings({
        "mock_ai": False, "ai_provider": "codex_cli", "codex_path": str(cli.path),
        "codex_model_id": "gpt-test"})
    coach = backend.services.pipeline.round_analyzer.coach
    assert isinstance(coach, OpenAICoach)
    assert coach.model == "gpt-test" and isinstance(coach.client, CodexCliClient)
    assert backend.get_settings().ai_label == "Codex CLI: gpt-test"
    assert backend.ai_problem() is None
    cli.plan(login="Not logged in", login_code=1)
    problem = backend.ai_problem()
    assert problem is not None and "codex login" in problem[1]
    with pytest.raises(ValueError, match="ai_provider"):
        store.update({"ai_provider": "other"})
    with pytest.raises(RuntimeError, match="APIキー"):
        build_services(store, settings=replace(store.load(), ai_provider="openai_api"))
