"""radiant -p の実行と stream-json の解析(docs/LOOP_PLAN.md 5.1)。"""

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from radiant.loop.process import run_command

# 最後の応答の「方法: ...」の行。試行の記録と、失敗時の「試して失敗した方法」に使う
APPROACH = re.compile(r"^\s*方法\s*[:：]\s*(.+?)\s*$", re.MULTILINE)


@dataclass
class RunResult:
    session_id: str | None
    text: str  # 最後の応答の本文
    is_error: bool
    timed_out: bool
    num_turns: int | None
    log: str  # stream-json の全出力(stderr を末尾に付記)
    # API エラーの種類(credits_required など)。result イベントの api_error_code。なければ空
    api_error: str = ""

    @property
    def approach(self) -> str:
        match = APPROACH.search(self.text)
        return match.group(1)[:300] if match else "(方法の記載なし)"


def parse_stream(stdout: str) -> dict | None:
    """stream-json の最後の result イベント。見つからなければ None。"""
    result = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            result = event
    return result


def child_environment(radiant_config: Path) -> dict[str, str]:
    """子の radiant に渡す環境変数。

    - RADIANT_CONFIG: 子は対象プロジェクトで起動するため、ループを起動した radiant.toml を明示する
    - CLAUDE*: ループを Claude Code の中から起動した場合に、親セッションの通信先や認証情報を
      子の claude が引き継がないようにする
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("CLAUDE")}
    env["RADIANT_CONFIG"] = str(radiant_config)
    return env


def _stream_args(max_turns: int) -> list[str]:
    return ["-p", "--output-format", "stream-json", "--verbose", "--max-turns", str(max_turns)]


def edit_hook_settings(max_edit_chars: int) -> str:
    """大きな Edit を拒否する PreToolUse フック(edit_hook.py)を設定する --settings の値。

    フックはループと同じ Python で動かす。パスは / 区切りにし、空白を含んでもよいよう引用符で囲む
    (Windows では Git Bash 経由で実行されることがあるため)。
    """
    python = Path(sys.executable).as_posix()
    command = f'"{python}" -m radiant.loop.edit_hook {max_edit_chars}'
    hook = {"type": "command", "command": command}
    settings = {"hooks": {"PreToolUse": [{"matcher": "Edit|MultiEdit", "hooks": [hook]}]}}
    return json.dumps(settings, ensure_ascii=False)


class RadiantRunner:
    def __init__(
        self, radiant_config: Path, command: list[str] | None = None, max_edit_chars: int = 0
    ):
        # command はテストで偽の radiant に差し替える。既定はループと同じ Python の radiant
        self.command = command or [sys.executable, "-m", "radiant.cli"]
        self.radiant_config = radiant_config
        self.max_edit_chars = max_edit_chars

    def run(
        self, prompt: str, cwd: Path, timeout: float, max_turns: int, resume: str | None = None
    ) -> RunResult:
        """resume を指定すると、そのセッションの続きとして prompt を送る。"""
        args = _stream_args(max_turns)
        if self.max_edit_chars:
            # radiant.toml の claude.allowed_tools も --settings で渡すため、両方は併用できない
            # (procman.claude_arguments は利用者の --settings を優先し、警告を出す)
            args += ["--settings", edit_hook_settings(self.max_edit_chars)]
        if resume:
            args += ["--resume", resume]
        return _run_stream(
            [*self.command, *args], cwd, timeout, child_environment(self.radiant_config), prompt
        )


# 相談役の Claude に許すツール。読むだけにして、コードの変更はさせない
ADVISOR_TOOLS = "Read,Grep,Glob"


class ClaudeRunner:
    """相談(escalation.mode = "claude")で、利用者の通常の Claude Code を呼ぶ。

    推論は利用者の Claude のアカウントで行われ、利用枠を消費する。radiant のプロキシは通さない。
    """

    def __init__(self, model: str = "", command: list[str] | None = None):
        if command is None:
            claude = shutil.which("claude")
            if not claude:
                raise RuntimeError("Claude Code がありません。公式インストーラーで導入してください")
            command = [claude]
        self.command = command
        self.model = model

    def run(self, prompt: str, cwd: Path, timeout: float, max_turns: int) -> RunResult:
        args = [
            *_stream_args(max_turns),
            "--tools",
            ADVISOR_TOOLS,
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
        ]
        if self.model:
            args += ["--model", self.model]
        # 親セッションの CLAUDE* を引き継がない点は radiant と同じ。RADIANT_CONFIG は不要
        env = {key: value for key, value in os.environ.items() if not key.startswith("CLAUDE")}
        return _run_stream([*self.command, *args], cwd, timeout, env, prompt)


def _run_stream(
    command: list[str], cwd: Path, timeout: float, env: dict[str, str], prompt: str
) -> RunResult:
    result = run_command(
        command,
        cwd,
        timeout,
        env=env,
        stdin_text=prompt,  # 指示は標準入力で渡す(長い日本語をコマンドラインに載せない)
    )
    event = parse_stream(result.stdout) or {}
    log = result.stdout
    if result.stderr.strip():
        log += "\n" + json.dumps({"type": "stderr", "text": result.stderr[-20000:]})
    return RunResult(
        session_id=event.get("session_id"),
        text=str(event.get("result") or ""),
        is_error=bool(event.get("is_error", True)) or result.returncode not in (0, None),
        timed_out=result.timed_out,
        num_turns=event.get("num_turns"),
        log=log,
        api_error=str(event.get("api_error_code") or event.get("api_error") or ""),
    )
