import os

import pytest

from radiant.procman import (
    claude_environment,
    process_record,
    read_record,
    same_process,
    server_command,
)


def test_process_identity(tmp_path):
    import json

    record = process_record(os.getpid())
    path = tmp_path / "server.pid"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert same_process(read_record(path))
    assert not same_process({**record, "name": "unrelated.exe"})
    assert not same_process({**record, "created": record["created"] - 100})
    assert not same_process({**record, "command": ["unrelated"]})
    path.write_text("broken", encoding="utf-8")
    assert read_record(path) is None


def test_server_command_and_env(config, monkeypatch):
    command = server_command(config)
    assert command[command.index("-c") + 1] == str(config.server.ctx_size * config.server.parallel)
    assert "--jinja" in command
    assert command[command.index("--host") + 1] == "127.0.0.1"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "cloud-secret")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("CLAUDE_CODE_MAX_CONTEXT_TOKENS", "200000")
    monkeypatch.setenv("CLAUDE_CODE_MAX_OUTPUT_TOKENS", "32000")
    env = claude_environment(config, "local-token")
    assert env["ANTHROPIC_AUTH_TOKEN"] == "local-token"
    assert "ANTHROPIC_API_KEY" not in env and "CLAUDE_CODE_USE_BEDROCK" not in env
    assert env["ANTHROPIC_BASE_URL"] == config.proxy_url
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == str(config.server.ctx_size)
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == str(config.proxy.max_tokens_cap)


def test_stop_server_does_not_wait_for_undeliverable_signal(config):
    import json
    import subprocess
    import sys
    import time

    from radiant.procman import ProcessManager

    # Windows では DETACHED で起動した server に CTRL_BREAK が届かず、以前は毎回 5 秒待っていた
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        manager = ProcessManager(config)
        manager.state.mkdir(parents=True, exist_ok=True)
        manager.pid_path("server").write_text(
            json.dumps(process_record(child.pid)), encoding="utf-8"
        )
        begin = time.monotonic()
        manager._stop_one("server")
        assert time.monotonic() - begin < 4
        assert child.wait(timeout=10) is not None
        assert not manager.pid_path("server").exists()
    finally:
        child.kill()


def test_claude_arguments_from_config(config):
    import json

    from radiant.procman import claude_arguments

    # 未設定なら利用者の引数をそのまま渡す
    assert claude_arguments(config, ["-p", "hi"]) == ["-p", "hi"]
    config.claude.permission_mode = "acceptEdits"
    config.claude.allowed_tools = ["Bash(python:*)", "PowerShell(python:*)"]
    args = claude_arguments(config, ["fix the bug"])
    assert args[:2] == ["--permission-mode", "acceptEdits"]
    # 値を複数取る --allowedTools ではなく --settings で渡し、プロンプトを飲み込ませない
    assert args[2] == "--settings"
    assert json.loads(args[3]) == {
        "permissions": {"allow": ["Bash(python:*)", "PowerShell(python:*)"]}
    }
    assert args[4:] == ["fix the bug"]


@pytest.mark.parametrize(
    "user_args",
    [
        ["--permission-mode", "plan"],
        ["--permission-mode=plan"],
        ["--dangerously-skip-permissions"],
    ],
)
def test_command_line_permission_mode_takes_precedence(config, user_args):
    from radiant.procman import claude_arguments

    config.claude.permission_mode = "bypassPermissions"
    assert claude_arguments(config, user_args) == user_args


def test_user_settings_flag_skips_allowed_tools(config, capsys):
    from radiant.procman import claude_arguments

    config.claude.allowed_tools = ["Bash(python:*)"]
    assert claude_arguments(config, ["--settings", "s.json"]) == ["--settings", "s.json"]
    assert "allowed_tools" in capsys.readouterr().err


def test_claude_section_does_not_require_backend_restart(config):
    from radiant.procman import backend_config

    before = backend_config(config)
    config.claude.permission_mode = "acceptEdits"
    config.claude.allowed_tools = ["Edit"]
    assert backend_config(config) == before
    # GUI の設定変更でもバックエンドの再起動を求めない
    config.gui.port = 9000
    config.gui.open_browser = False
    assert backend_config(config) == before
    config.proxy.thinking = True
    assert backend_config(config) != before
