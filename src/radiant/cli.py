import argparse
import json
import shutil
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

from radiant.config import Config, load_config, resolve_config_path
from radiant.procman import (
    ProcessManager,
    claude_arguments,
    claude_environment,
    ensure_token,
)

HELP = """radiantCode — Claude Code + local GGUF

Usage:
  radiant [Claude Code arguments...]
  radiant start | stop | status
  radiant logs [server|proxy] [-f] [-n N]
  radiant guardlog [-n N]
  radiant bench [--output FILE] [--prompt-tokens 20000] [--max-tokens 256]
  radiant compare [--providers radiant,ollama] [--tasks hello,bugfix,long] [--runs 3]
                  [--timeout 1800] [--max-turns 60] [--output DIR]
  radiant gui [--port PORT] [--no-browser] [--cwd DIR]
  radiant loop init [DIR]

設定: 環境変数 > radiant.toml > 既定値。RADIANT_CONFIG で設定ファイルを指定できます。
"""


def show_log(path: Path, count: int, follow: bool = False):
    if not path.exists():
        print(f"ログはまだありません: {path}")
        return
    with path.open(encoding="utf-8", errors="replace") as handle:
        print("".join(deque(handle, maxlen=count)), end="")
        while follow:
            line = handle.readline()
            if line:
                print(line, end="", flush=True)
            else:
                time.sleep(0.2)


def run(args: list[str]) -> int:
    if args and args[0] in {"help", "--help", "-h"}:
        print(HELP)
        return 0
    command = args[0] if args else ""
    if command == "stop":
        argparse.ArgumentParser(prog="radiant stop").parse_args(args[1:])
        # ここでは状態ディレクトリの特定だけを行う。停止処理は PID レコードに保存した
        # 起動時の設定を使うため、現在の TOML/環境変数が不正・削除済みでも停止できる。
        ProcessManager(Config(root=resolve_config_path().parent)).stop()
        print("バックエンドを停止しました")
        return 0
    if command == "loop":
        # 対象プロジェクトで実行するため、radiant.toml の読み込みはサブコマンドごとに行う
        # (init は radiant.toml を必要としない)。
        from radiant.loop.config import init_project

        parser = argparse.ArgumentParser(prog="radiant loop")
        sub = parser.add_subparsers(dest="action", required=True)
        init = sub.add_parser("init", help="loop.toml の雛形と .loop/ を作る")
        init.add_argument("dir", type=Path, nargs="?", default=Path.cwd())
        options = parser.parse_args(args[1:])
        if options.action == "init":
            for line in init_project(options.dir):
                print(line)
        return 0
    config = load_config()
    manager = ProcessManager(config)
    if command in {"start", "status"}:
        parser = argparse.ArgumentParser(prog=f"radiant {command}")
        parser.parse_args(args[1:])
        if command == "start":
            manager.start()
            print("バックエンドを起動しました")
        else:
            data = manager.status()
            if config.server.engine == "strata":
                # モデルや GPU 配置は Strata 側の設定なので、radiant の値は表示しない。
                data["settings"] = {
                    "engine": "strata",
                    "url": config.server_url,
                    "ctx_size_per_slot": config.server.ctx_size,
                    "parallel": config.server.parallel,
                }
            else:
                data["settings"] = {
                    "engine": "llama",
                    "model": str(config.resolve(config.server.model_path)),
                    "backend": config.server.backend,
                    "ctx_size_per_slot": config.server.ctx_size,
                    "parallel": config.server.parallel,
                    "n_gpu_layers": config.server.n_gpu_layers,
                    "n_cpu_moe": config.server.n_cpu_moe,
                    "cache_type": config.server.cache_type,
                }
            print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    if command in {"logs", "guardlog"}:
        parser = argparse.ArgumentParser(prog=f"radiant {command}")
        parser.add_argument("-n", type=int, default=100)
        if command == "logs":
            parser.add_argument("target", choices=["server", "proxy"], default="proxy", nargs="?")
            parser.add_argument("-f", action="store_true")
        options = parser.parse_args(args[1:])
        if options.n < 1:
            parser.error("-n は1以上にしてください")
        path = (
            config.state_dir / "logs" / f"{options.target}.log"
            if command == "logs"
            else config.state_dir / "guard.log"
        )
        show_log(path, options.n, getattr(options, "f", False))
        return 0
    if command == "bench":
        from radiant.bench import benchmark

        parser = argparse.ArgumentParser(prog="radiant bench")
        parser.add_argument(
            "--output", type=Path, default=config.state_dir / "bench" / "latest.json"
        )
        parser.add_argument("--prompt-tokens", type=int, default=20000)
        parser.add_argument("--max-tokens", type=int, default=256)
        options = parser.parse_args(args[1:])
        if min(options.prompt_tokens, options.max_tokens) < 1:
            parser.error("トークン数は1以上にしてください")
        if options.prompt_tokens + options.max_tokens > config.server.ctx_size:
            parser.error("測定トークン数が ctx_size を超えています")
        manager.start()
        report = benchmark(config, options.output, options.prompt_tokens, options.max_tokens)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        print(f"結果: {options.output.resolve()}")
        return 0
    if command == "compare":
        from radiant.compare import TASKS, Options, compare, render_markdown

        def names(value: str) -> list[str]:
            return [item.strip() for item in value.split(",") if item.strip()]

        parser = argparse.ArgumentParser(prog="radiant compare")
        parser.add_argument("--providers", type=names, default=["radiant", "ollama"])
        parser.add_argument("--tasks", type=names, default=list(TASKS))
        parser.add_argument("--runs", type=int, default=3)
        parser.add_argument("--timeout", type=float, default=1800)
        parser.add_argument("--max-turns", type=int, default=60)
        parser.add_argument("--output", type=Path)
        options = parser.parse_args(args[1:])
        if not options.providers or set(options.providers) - {"radiant", "ollama"}:
            parser.error("--providers は radiant / ollama から指定してください")
        if not options.tasks or set(options.tasks) - set(TASKS):
            parser.error(f"--tasks は {', '.join(TASKS)} から指定してください")
        if min(options.runs, options.max_turns) < 1 or options.timeout <= 0:
            parser.error("--runs / --max-turns / --timeout は正の値にしてください")
        report = compare(config, Options(**vars(options)))
        print(render_markdown(report))
        print(f"結果: {report['output']}")
        return 0
    if command == "gui":
        # GUI サーバーの起動処理は後続の実装で行う
        parser = argparse.ArgumentParser(prog="radiant gui")
        parser.add_argument("--port", type=int, default=config.gui.port)
        parser.add_argument("--no-browser", action="store_true")
        parser.add_argument("--cwd", type=Path)
        options = parser.parse_args(args[1:])
        # 引数のバリデーション
        if not 1 <= options.port <= 65535:
            parser.error("--port は 1〜65535 の範囲にしてください")
        if options.port == config.server.port or options.port == config.proxy.port:
            parser.error("--port は server.port または proxy.port と同じにできません")
        if options.cwd and not options.cwd.is_dir():
            parser.error("--cwd は存在するディレクトリを指定してください")
        # TODO: GUI サーバーを起動する処理を実装
        print("GUI サーバーを起動する処理は後続フェーズで実装します")
        return 0
    claude = shutil.which("claude")
    if not claude:
        raise RuntimeError("Claude Code がありません。公式インストーラーで導入してください")
    manager.start()
    token = ensure_token(config.state_dir)
    return subprocess.call(
        [claude, *claude_arguments(config, args)], env=claude_environment(config, token)
    )


def main():
    # Windows のコンソールやリダイレクト先のパイプは cp932 のことがある。表現できない文字
    # (特に Guard の停止絵文字)でログ・ヘルプ・ベンチ出力が中断しないようにする。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    try:
        code = run(sys.argv[1:])
    except KeyboardInterrupt:
        code = 130
    except Exception as exc:
        print(f"radiant: {exc}", file=sys.stderr)
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
