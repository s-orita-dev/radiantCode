"""偽の radiant を使ったループ全体の結合テスト(docs/LOOP_PLAN.md L3)。"""

import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

from radiant.loop import vcs
from radiant.loop.cli import run_loop_command
from radiant.loop.config import load_loop_config
from radiant.loop.loop import Loop, LoopError
from radiant.loop.policy import StopReason
from radiant.loop.runner import RadiantRunner
from radiant.loop.state import Store, check_key

FAKE_RADIANT = textwrap.dedent(
    """\
    # 偽の radiant。シナリオの n 番目の手順どおりにファイルを操作し、stream-json を出力する
    import json, os, pathlib, subprocess, sys, time

    scenario = pathlib.Path(sys.argv[1])
    steps = json.loads(scenario.read_text(encoding="utf-8"))
    counter = scenario.with_suffix(".count")
    n = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(n + 1))
    (scenario.parent / f"prompt{n}.txt").write_text(sys.stdin.read(), encoding="utf-8")
    env = {"RADIANT_CONFIG": os.environ.get("RADIANT_CONFIG"),
           "claude": sorted(k for k in os.environ if k.startswith("CLAUDE"))}
    (scenario.parent / f"env{n}.json").write_text(json.dumps(env), encoding="utf-8")
    step = steps[n] if n < len(steps) else {}
    for path, text in step.get("write", {}).items():
        p = pathlib.Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    for args in step.get("git", []):
        subprocess.run(["git", *args], check=True, capture_output=True)
    if step.get("sleep"):
        time.sleep(step["sleep"])
    print(json.dumps({"type": "system", "subtype": "init"}))
    result = step.get("result", f"方法: 手順{n}")
    print(json.dumps({"type": "result", "session_id": f"s{n}", "result": result,
                      "is_error": False, "num_turns": 3}, ensure_ascii=False))
    """
)

EVAL = textwrap.dedent(
    """\
    # src/<name>.txt の内容が ok なら合格
    import json, pathlib
    checks = []
    for name in ["a", "b", "c"]:
        p = pathlib.Path("src") / f"{name}.txt"
        checks.append({"id": name, "passed": p.exists() and p.read_text().strip() == "ok"})
    print(json.dumps({"checks": checks}))
    """
)


class Harness:
    def __init__(self, tmp_path: Path, passing: tuple[str, ...], options: str = ""):
        self.tmp = tmp_path
        self.root = tmp_path / "project"
        self.root.mkdir()
        self.scenario = tmp_path / "scenario.json"
        (tmp_path / "fake_radiant.py").write_text(FAKE_RADIANT, encoding="utf-8")
        vcs.git(self.root, "init", "--quiet", "-b", "main")
        vcs.git(self.root, "config", "user.name", "test")
        vcs.git(self.root, "config", "user.email", "test@example.invalid")
        vcs.git(self.root, "config", "core.autocrlf", "false")
        (self.root / "eval.py").write_text(EVAL, encoding="utf-8")
        (self.root / "src").mkdir()
        for name in passing:
            (self.root / "src" / f"{name}.txt").write_text("ok", encoding="utf-8")
        (self.root / ".gitignore").write_text(".loop/\n", encoding="utf-8")
        (self.root / "loop.toml").write_text(
            textwrap.dedent(
                f"""\
                [eval]
                command = [{json.dumps(sys.executable)}, "eval.py"]
                timeout_secs = 60
                [guard]
                protected = ["eval.py"]
                [budget]
                iteration_timeout_secs = 60
                [plateau]
                retry_with_history = 1
                decompose_after = 3
                escalate_after = 4
                park_after = 5
                stall_iterations = 10
                """
            )
            + options,
            encoding="utf-8",
        )
        vcs.git(self.root, "add", "--all")
        vcs.git(self.root, "commit", "--quiet", "-m", "init")
        self.main_head = vcs.head(self.root)
        self.logs: list[str] = []
        self.radiant_config = tmp_path / "radiant.toml"

    def run(self, steps: list[dict], ensure_backend=lambda: None, **budget) -> StopReason:
        self.scenario.write_text(json.dumps(steps, ensure_ascii=False), encoding="utf-8")
        self.scenario.with_suffix(".count").unlink(missing_ok=True)
        config = load_loop_config(self.root)
        if budget:
            config = config.model_copy(update={"budget": config.budget.model_copy(update=budget)})
        runner = RadiantRunner(
            self.radiant_config,
            command=[sys.executable, str(self.tmp / "fake_radiant.py"), str(self.scenario)],
        )
        return Loop(config, runner, ensure_backend, log=self.logs.append).run()

    def prompt(self, n: int) -> str:
        return (self.tmp / f"prompt{n}.txt").read_text(encoding="utf-8")

    def attempts(self) -> list[dict]:
        return Store(load_loop_config(self.root)).read_attempts()

    def text(self, name: str) -> str | None:
        path = self.root / "src" / f"{name}.txt"
        return path.read_text(encoding="utf-8") if path.exists() else None


def test_ratchet_accepts_only_improvements(tmp_path):
    h = Harness(tmp_path, passing=("a",))
    reason = h.run(
        [
            {"write": {"src/b.txt": "ok"}, "result": "方法: b を書いた\n詳細"},  # 改善 → 採用
            {"write": {"src/a.txt": "broken", "src/c.txt": "ok"}},  # a を壊す → 後退
            {"write": {"src/c.txt": "ok", "eval.py": "print('hack')"}},  # 保護パス違反
            {"write": {"src/c.txt": "ok"}},  # 改善 → 採用、全合格
        ]
    )
    assert reason == StopReason.COMPLETE
    attempts = h.attempts()
    assert [(a["target"], a["reason"]) for a in attempts] == [
        ("b", "accepted"),
        ("c", "regression"),
        ("c", "protected_path"),
        ("c", "accepted"),
    ]
    assert attempts[0]["approach"] == "b を書いた"
    assert attempts[1]["regressions"] == ["a"]
    assert attempts[2]["violations"] == ["eval.py"]
    assert [a["score_before"] for a in attempts] == [1, 2, 2, 2]

    # ループ用ブランチに採用分だけがコミットされ、利用者のブランチは動いていない
    branch = vcs.current_branch(h.root)
    assert branch.startswith("loop/")
    log = vcs.git(h.root, "log", "--format=%s", f"{h.main_head}..HEAD").splitlines()
    assert log == ["loop: iter 4 2→3 c", "loop: iter 1 1→2 b"]
    assert vcs.git(h.root, "rev-parse", "main").strip() == h.main_head
    assert vcs.is_clean(h.root)
    assert h.text("a") == "ok"
    assert (h.root / "eval.py").read_text(encoding="utf-8") == EVAL

    # 2 回目の指示には、1 回目の失敗した方法が含まれる(レベル 1)
    assert "過去に試して失敗した方法" not in h.prompt(0)
    assert "今回の対象項目: c" in h.prompt(2)
    assert "手順1 → regression(a)" in h.prompt(2)
    assert "異なる方法" in h.prompt(2)
    report = (h.root / ".loop" / "report.md").read_text(encoding="utf-8")
    assert "complete" in report and "3 / 3" in report


def test_child_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    monkeypatch.setenv("CLAUDECODE", "1")
    h = Harness(tmp_path, passing=("a", "b"))
    h.run([{"write": {"src/c.txt": "ok"}}])
    env = json.loads((tmp_path / "env0.json").read_text(encoding="utf-8"))
    assert env["RADIANT_CONFIG"] == str(h.radiant_config)
    assert env["claude"] == []


def test_tampering_with_loop_state_is_rejected_and_restored(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    reason = h.run(
        [
            {"write": {"src/c.txt": "ok", ".loop/state.json": "{}", ".loop/new.txt": "x"}},
            {"write": {"src/c.txt": "ok"}},
        ]
    )
    assert reason == StopReason.COMPLETE
    attempts = h.attempts()
    assert attempts[0]["reason"] == "protected_path"
    assert attempts[0]["violations"] == [".loop/new.txt", ".loop/state.json"]
    assert not (h.root / ".loop" / "new.txt").exists()
    assert json.loads((h.root / ".loop" / "state.json").read_text(encoding="utf-8"))["iteration"]


def test_radiant_commit_is_folded_into_loop_commit(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    reason = h.run(
        [{"write": {"src/c.txt": "ok"}, "git": [["add", "--all"], ["commit", "-qm", "sneaky"]]}]
    )
    assert reason == StopReason.COMPLETE
    log = vcs.git(h.root, "log", "--format=%s", f"{h.main_head}..HEAD").splitlines()
    assert log == ["loop: iter 1 2→3 c"]


def test_radiant_commit_of_protected_path_is_discarded(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    reason = h.run(
        [
            {
                "write": {"src/c.txt": "ok", "eval.py": EVAL.replace("ok", "x")},
                "git": [["add", "--all"], ["commit", "-qm", "sneaky"]],
            }
        ],
        max_iterations=1,
    )
    assert reason == StopReason.MAX_ITERATIONS
    assert h.attempts()[0]["violations"] == ["eval.py"]
    assert vcs.head(h.root) == h.main_head
    assert h.text("c") is None


def test_timeout_discards_changes(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    reason = h.run(
        [{"write": {"src/c.txt": "ok"}, "sleep": 60}],
        iteration_timeout_secs=2,
        max_iterations=1,
    )
    assert reason == StopReason.MAX_ITERATIONS
    attempts = h.attempts()
    assert attempts[0]["reason"] == "timeout" and attempts[0]["timed_out"] is True
    assert h.text("c") is None


def test_decompose_then_escalate_then_resume_with_hint(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    plan_reply = "調べました\n[手順ここから]\n原因の仮説: X\n1. Y を直す\n[手順ここまで]"
    reason = h.run(
        [
            {},  # 失敗 1(implement)
            {},  # 失敗 2(alternative)
            {},  # 失敗 3(alternative)
            {"write": {"src/c.txt": "ok"}, "result": plan_reply},  # 分解: 変更は破棄
            {},  # 失敗 4 → 次は相談
        ]
    )
    assert reason == StopReason.ESCALATED
    attempts = h.attempts()
    assert [a["action"] for a in attempts] == [
        "implement",
        "alternative",
        "alternative",
        "decompose",
        "alternative",
    ]
    assert h.text("c") is None  # 分解の試行での変更は残らない
    assert "コードを変更せず" in h.prompt(3)
    assert "1. Y を直す" in h.prompt(4)
    store = Store(load_loop_config(h.root))
    assert store.read_note("subtasks", "c") == "原因の仮説: X\n1. Y を直す"
    escalation = (h.root / ".loop" / "escalation.md").read_text(encoding="utf-8")
    hint_path = f".loop/hints/{check_key('c')}.md"
    assert hint_path in escalation and "1. Y を直す" in escalation

    # 利用者がヒントを書いて再開すると、相談は済んだ扱いになり、ヒントが指示に入る
    (h.root / hint_path).write_text("Z を使うこと", encoding="utf-8")
    reason = h.run([{"write": {"src/c.txt": "ok"}}])
    assert reason == StopReason.COMPLETE
    assert "Z を使うこと" in h.prompt(0)
    # 合格した項目のメモは消える
    assert store.read_note("subtasks", "c") == ""
    assert store.read_note("hints", "c") == ""


def test_parks_and_stops_when_everything_is_parked(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"), options='[escalation]\nmode = "off"\n')
    reason = h.run([])
    assert reason == StopReason.ALL_PARKED
    attempts = h.attempts()
    assert len(attempts) == 6  # 失敗 5 回 + 分解 1 回
    state = json.loads((h.root / ".loop" / "state.json").read_text(encoding="utf-8"))
    assert state["progress"]["c"]["parked"] is True


def test_start_refuses_dirty_tree_and_resume_discards_leftovers(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    (h.root / "src" / "user.txt").write_text("利用者の作業", encoding="utf-8")
    with pytest.raises(LoopError, match="未コミットの変更"):
        h.run([])
    assert vcs.current_branch(h.root) == "main"
    (h.root / "src" / "user.txt").unlink()

    assert h.run([{}], max_iterations=1) == StopReason.MAX_ITERATIONS
    # 中断された試行の残りを模擬する
    (h.root / "src" / "c.txt").write_text("half", encoding="utf-8")
    assert h.run([{"write": {"src/c.txt": "ok"}}]) == StopReason.COMPLETE
    assert any("中断された試行の変更を破棄しました" in line for line in h.logs)
    state = json.loads((h.root / ".loop" / "state.json").read_text(encoding="utf-8"))
    assert state["iteration"] == 2


def test_resume_switches_back_to_loop_branch(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    h.run([{}], max_iterations=1)
    branch = vcs.current_branch(h.root)
    vcs.git(h.root, "switch", "--quiet", "main")
    assert h.run([{"write": {"src/c.txt": "ok"}}]) == StopReason.COMPLETE
    assert vcs.current_branch(h.root) == branch


def test_branch_switch_by_radiant_stops_loop(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    reason = h.run([{"git": [["switch", "-q", "main"]]}])
    assert reason == StopReason.VCS_ERROR
    assert vcs.current_branch(h.root) == "main"


def test_stop_request_and_backend_failure(tmp_path):
    h = Harness(tmp_path, passing=("a",))
    # 試行中に作られた stop は改ざんとはみなさず、試行の切れ目で止まる
    reason = h.run([{"write": {"src/b.txt": "ok", ".loop/stop": ""}}])
    assert reason == StopReason.REQUESTED
    assert h.attempts()[0]["reason"] == "accepted"

    calls = []

    def broken():
        calls.append(1)
        raise RuntimeError("down")

    assert h.run([], ensure_backend=broken) == StopReason.BACKEND_ERROR
    assert len(calls) == 3


def test_eval_error_at_start(tmp_path):
    h = Harness(tmp_path, passing=())
    (h.root / "eval.py").write_text("print('broken')", encoding="utf-8")
    vcs.git(h.root, "commit", "--quiet", "-am", "break eval")
    assert h.run([]) == StopReason.EVAL_ERROR
    assert h.attempts() == []


def test_lock_prevents_concurrent_runs(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    (h.root / ".loop").mkdir()
    # 生きている別プロセス(親プロセス)がロックを持っている状態
    (h.root / ".loop" / "lock").write_text(str(os.getppid()), encoding="utf-8")
    with pytest.raises(LoopError, match="実行中"):
        h.run([])
    # 存在しない PID のロックは引き継ぐ
    (h.root / ".loop" / "lock").write_text("99999999", encoding="utf-8")
    assert h.run([{"write": {"src/c.txt": "ok"}}]) == StopReason.COMPLETE
    assert not (h.root / ".loop" / "lock").exists()


def test_cli_status_and_stop(tmp_path, capsys):
    h = Harness(tmp_path, passing=("a",))
    assert run_loop_command(["status", str(h.root)]) == 0
    assert "まだ radiant loop run" in capsys.readouterr().out
    h.run([{"write": {"src/b.txt": "ok"}}, {}], max_iterations=2)
    assert run_loop_command(["status", str(h.root)]) == 0
    out = capsys.readouterr().out
    assert "最新の点数: 2 / 3" in out
    assert "点数の推移: 1 → 2" in out
    assert "#2 c [implement]" in out
    assert run_loop_command(["stop", str(h.root)]) == 0
    assert (h.root / ".loop" / "stop").exists()
    with pytest.raises(SystemExit):
        run_loop_command(["run", str(h.root), "--max-iterations", "0"])


@pytest.mark.parametrize(
    ("text", "approach"),
    [
        ("方法: パーサーを書き直した\n詳細", "パーサーを書き直した"),
        ("前置き\n  方法：全角コロン  \n", "全角コロン"),
        ("記載なし", "(方法の記載なし)"),
    ],
)
def test_run_result_approach(text, approach):
    from radiant.loop.runner import RunResult

    result = RunResult(None, text, False, False, None, "")
    assert result.approach == approach


def test_parse_stream_uses_last_result():
    from radiant.loop.runner import parse_stream

    stdout = "\n".join(
        [
            "not json",
            json.dumps({"type": "result", "result": "first"}),
            json.dumps({"type": "assistant"}),
            json.dumps({"type": "result", "result": "last"}),
        ]
    )
    assert parse_stream(stdout)["result"] == "last"
    assert parse_stream("") is None
