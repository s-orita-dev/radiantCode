import json
import subprocess
import sys
from pathlib import Path

from radiant.loop.config import LoopConfig
from radiant.loop.edit_hook import (
    BLOCK_EXIT_CODE,
    block_reason,
    main,
    oversized_edit,
)
from radiant.loop.runner import RadiantRunner, edit_hook_settings


def payload(tool: str, **tool_input) -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input}


def test_oversized_edit():
    assert oversized_edit(payload("Edit", old_string="x" * 11), 10) == 11
    assert oversized_edit(payload("Edit", old_string="x" * 10), 10) is None
    edits = [{"old_string": "a"}, {"old_string": "b" * 20}]
    assert oversized_edit(payload("MultiEdit", edits=edits), 10) == 20
    # Edit 以外(Write など)は対象外
    assert oversized_edit(payload("Write", content="x" * 100), 10) is None


def run_hook(data: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "radiant.loop.edit_hook", *args],
        input=data.encode("utf-8"),
        capture_output=True,
        check=False,
    )


def test_hook_blocks_with_message():
    # 実際のプロセスとして動かし、終了コード 2 と標準エラーの理由を確かめる
    blocked = run_hook(json.dumps(payload("Edit", old_string="あ" * 31)), "30")
    assert blocked.returncode == BLOCK_EXIT_CODE
    message = blocked.stderr.decode("utf-8")
    assert "31 文字" in message and "上限の 30 文字" in message
    allowed = run_hook(json.dumps(payload("Edit", old_string="短い")), "30")
    assert allowed.returncode == 0 and not allowed.stderr


def test_hook_passes_when_input_is_invalid(capsys, monkeypatch):
    # 判定できないときは試行を止めない
    assert main([]) == 0
    assert run_hook("not json", "30").returncode == 0


def test_settings_hook_command():
    settings = json.loads(edit_hook_settings(3000))
    entry = settings["hooks"]["PreToolUse"][0]
    assert entry["matcher"] == "Edit|MultiEdit"
    command = entry["hooks"][0]["command"]
    assert command.endswith("-m radiant.loop.edit_hook 3000")
    assert Path(sys.executable).as_posix() in command


def test_runner_passes_settings_only_when_limited(tmp_path):
    # 偽の radiant は受け取った引数を result に入れて返す
    echo = (
        "import json, sys; sys.stdin.read(); "
        "print(json.dumps({'type': 'result', 'result': json.dumps(sys.argv[1:])}))"
    )
    command = [sys.executable, "-c", echo]
    limited = RadiantRunner(tmp_path / "radiant.toml", command=command, max_edit_chars=3000)
    args = json.loads(limited.run("p", tmp_path, 60, 5).text)
    assert args[args.index("--settings") + 1] == edit_hook_settings(3000)
    unlimited = RadiantRunner(tmp_path / "radiant.toml", command=command)
    assert "--settings" not in json.loads(unlimited.run("p", tmp_path, 60, 5).text)


def test_default_limit():
    assert LoopConfig(root=Path(".")).guard.max_edit_chars == 3000


def test_unchanged_edit_is_left_to_claude_code():
    # 提案 43: 変更のない Edit は Claude Code 自身がエラーにするので、フックでは判定しない
    same = payload("Edit", old_string="a = 1", new_string="a = 1")
    assert block_reason(same, 3000) is None
    assert block_reason(payload("Edit", old_string="x" * 11, new_string="y"), 10) is not None
    assert block_reason(payload("Edit", old_string="x" * 11, new_string="y"), 0) is None
