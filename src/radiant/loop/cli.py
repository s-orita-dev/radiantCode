"""radiant loop のサブコマンド(docs/LOOP_PLAN.md 4.1)。"""

import argparse
from pathlib import Path

from radiant.loop.config import init_project, load_loop_config
from radiant.loop.state import Store


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("1 以上にしてください")
    return number


def _positive_float(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("0 より大きくしてください")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="radiant loop")
    sub = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("init", "loop.toml の雛形と .loop/ を作る"),
        ("run", "ループを開始・再開する"),
        ("status", "点数の推移と項目の状態を表示する"),
        ("stop", "実行中のループに停止を要求する(試行の切れ目で止まる)"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("dir", type=Path, nargs="?", default=Path.cwd())
        if name == "run":
            command.add_argument("--max-iterations", type=_positive_int)
            command.add_argument("--max-hours", type=_positive_float)
    return parser


def run_loop_command(args: list[str]) -> int:
    options = _parser().parse_args(args)
    if options.action == "init":
        for line in init_project(options.dir):
            print(line)
        return 0
    config = load_loop_config(options.dir)
    store = Store(config)
    if options.action == "stop":
        store.request_stop()
        print("停止を要求しました。実行中の試行が終わると停止します")
        return 0
    if options.action == "status":
        print(render_status(store))
        return 0
    return _run(config, options)


def _run(config, options) -> int:
    # 推論バックエンドとループ本体は、ここで初めて読み込む(init / status / stop を軽くするため)
    from radiant.config import load_config, resolve_config_path
    from radiant.loop.loop import Loop
    from radiant.loop.policy import StopReason
    from radiant.loop.runner import ClaudeRunner, RadiantRunner
    from radiant.procman import ProcessManager

    budget = config.budget.model_copy(
        update={
            key: value
            for key, value in (
                ("max_iterations", options.max_iterations),
                ("max_hours", options.max_hours),
            )
            if value is not None
        }
    )
    config = config.model_copy(update={"budget": budget})
    radiant_config = load_config()
    manager = ProcessManager(radiant_config)
    advisor = None
    if config.escalation.mode == "claude":
        # 利用者の Claude の利用枠を使う。起動前に claude が見つからなければここで止める
        advisor = ClaudeRunner(model=config.escalation.model)
    runner = RadiantRunner(resolve_config_path(), max_edit_chars=config.guard.max_edit_chars)
    loop = Loop(config, runner, manager.start, advisor=advisor)
    reason = loop.run()
    # 目標を達成した、または利用者の指定で止まった場合は正常終了とする
    normal = {
        StopReason.COMPLETE,
        StopReason.REQUESTED,
        StopReason.MAX_ITERATIONS,
        StopReason.MAX_HOURS,
    }
    return 0 if reason in normal else 3


def render_status(store: Store) -> str:
    state = store.load()
    if state is None:
        return "まだ radiant loop run を実行していません"
    progress = state.get_progress()
    lines = [
        f"ブランチ: {state.branch}(開始元: {state.origin_branch}、開始: {state.started_at})",
        f"試行回数: {state.iteration}(最後のコミットから {state.iterations_since_commit} 回)",
        f"前回の停止理由: {state.last_stop or '実行中、または中断'}",
    ]
    if state.history:
        last = state.history[-1]
        lines.append(f"最新の点数: {last.score:g} / {last.max_score:g}(試行 {last.iteration})")
        trend = " → ".join(f"{p.score:g}" for p in state.history[-10:])
        lines.append(f"点数の推移: {trend}")
    parked = [key for key, item in progress.items() if item.parked]
    struggling = sorted(
        ((item.failures, key) for key, item in progress.items() if not item.parked), reverse=True
    )
    if struggling:
        lines.append("失敗が続いている項目:")
        lines += [f"  - {key}(失敗 {failures} 回)" for failures, key in struggling[:5]]
    if parked:
        lines.append("保留中の項目:")
        lines += [f"  - {key}" for key in parked]
    attempts = store.read_attempts(limit=5)
    if attempts:
        lines.append("直近の試行:")
        for item in attempts:
            verdict = "採用" if item.get("accepted") else item.get("reason")
            lines.append(
                f"  - #{item['iteration']} {item['target']} [{item['action']}] {verdict}: "
                f"{item.get('approach', '')}"
            )
    if store.path("escalation.md").exists() and state.last_stop == "escalated":
        lines.append(f"相談: {store.path('escalation.md')}")
    return "\n".join(lines)
