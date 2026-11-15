"""子プロセスの実行。制限時間を超えたら、孫プロセスを含むプロセスツリーごと止める。

subprocess.run(timeout=...) は直接の子しか止めない。`uv run pytest` や `radiant -p` は
孫プロセス(python / claude)を起動するため、子だけを止めると孫が残り、ファイルや
GPU を使い続けてしまう。
"""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import psutil


@dataclass
class CommandResult:
    returncode: int | None  # 制限時間を超えた場合は None
    stdout: str
    stderr: str
    timed_out: bool = False


def kill_tree(pid: int):
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    processes = [*parent.children(recursive=True), parent]
    for process in processes:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(processes, timeout=10)


def run_command(
    command: list[str],
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
) -> CommandResult:
    """コマンドを実行し、出力を UTF-8(不正なバイトは置換)の文字列で返す。"""
    # Windows の Python はパイプへの出力に cp932 を使うため、子の Python を UTF-8 モードにする。
    # 評価コマンドや radiant の出力を UTF-8 として解釈する前提をそろえるため。
    env = dict(os.environ if env is None else env)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    data = stdin_text.encode("utf-8") if stdin_text is not None else None
    try:
        stdout, stderr = process.communicate(data, timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        kill_tree(process.pid)
        timed_out = True
        try:
            stdout, stderr = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            # 親が先に終了して見つけられなかった孫がパイプを握っている場合。待ち続けない。
            stdout, stderr = b"", b""
    return CommandResult(
        returncode=None if timed_out else process.returncode,
        stdout=stdout.decode("utf-8", errors="replace"),
        stderr=stderr.decode("utf-8", errors="replace"),
        timed_out=timed_out,
    )
