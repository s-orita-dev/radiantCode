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
from radiant.loop.runner import ClaudeRunner, RadiantRunner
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
    event = {"type": "result", "session_id": f"s{n}", "result": result,
             "is_error": step.get("is_error", False), "num_turns": step.get("turns", 3)}
    if step.get("api_error_code"):
        event["api_error_code"] = step["api_error_code"]
    print(json.dumps(event, ensure_ascii=False))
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


# 項目を通さない変更(点数が上がらず不採用になる)。ファイルを変更しない試行は催促の対象になるため、
# 単純な失敗にはこれを使う
NG = {"write": {"src/c.txt": "ng"}}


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

    def run(
        self,
        steps: list[dict],
        ensure_backend=lambda: None,
        advisor_steps: list[dict] | None = None,
        **budget,
    ) -> StopReason:
        self.scenario.write_text(json.dumps(steps, ensure_ascii=False), encoding="utf-8")
        self.scenario.with_suffix(".count").unlink(missing_ok=True)
        config = load_loop_config(self.root)
        if budget:
            config = config.model_copy(update={"budget": config.budget.model_copy(update=budget)})
        runner = RadiantRunner(
            self.radiant_config,
            command=[sys.executable, str(self.tmp / "fake_radiant.py"), str(self.scenario)],
        )
        advisor = None
        if advisor_steps is not None:
            # 偽の claude も同じ偽の radiant で代用する。記録が混ざらないよう別のディレクトリに置く
            scenario = self.tmp / "advisor" / "scenario.json"
            scenario.parent.mkdir(exist_ok=True)
            scenario.write_text(json.dumps(advisor_steps, ensure_ascii=False), encoding="utf-8")
            advisor = ClaudeRunner(
                command=[sys.executable, str(self.tmp / "fake_radiant.py"), str(scenario)]
            )
        loop = Loop(config, runner, ensure_backend, log=self.logs.append, advisor=advisor)
        return loop.run()

    def advisor_prompt(self, n: int) -> str:
        return (self.tmp / "advisor" / f"prompt{n}.txt").read_text(encoding="utf-8")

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


def test_timeout_discards_changes_that_do_not_improve(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    reason = h.run(
        [{"write": {"src/c.txt": "ng"}, "sleep": 60}],
        iteration_timeout_secs=2,
        max_iterations=1,
    )
    assert reason == StopReason.MAX_ITERATIONS
    attempts = h.attempts()
    assert attempts[0]["reason"] == "timeout" and attempts[0]["timed_out"] is True
    assert attempts[0]["score_after"] == 2  # 止めた時点の点数を記録する
    assert h.text("c") is None


def test_timeout_regression_is_counted_as_timeout(tmp_path):
    # 合格していた項目を壊した時間切れは、時間切れとして数え、壊した項目も記録する
    h = Harness(tmp_path, passing=("a", "b"))
    h.run(
        [{"write": {"src/c.txt": "ok", "src/a.txt": "ng"}, "sleep": 60}],
        iteration_timeout_secs=2,
        max_iterations=1,
    )
    attempt = h.attempts()[0]
    assert attempt["reason"] == "timeout"
    assert attempt["regressions"] == ["a"]
    assert h.text("c") is None and h.text("a") == "ok"


def test_timeout_accepts_changes_that_meet_conditions(tmp_path):
    # 時間切れでも、止めた時点の変更が採用の条件を満たせば採用する(提案 26)
    h = Harness(tmp_path, passing=("a", "b"))
    reason = h.run(
        [{"write": {"src/c.txt": "ok"}, "sleep": 60}],
        iteration_timeout_secs=2,
    )
    assert reason == StopReason.COMPLETE
    attempt = h.attempts()[0]
    assert attempt["reason"] == "accepted" and attempt["timed_out"] is True
    assert h.text("c") == "ok"
    assert any("時間切れでしたが" in line for line in h.logs)


def test_timeout_with_protected_change_is_rejected(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    h.run(
        [{"write": {"src/c.txt": "ok", "eval.py": "print(1)"}, "sleep": 60}],
        iteration_timeout_secs=2,
        max_iterations=1,
    )
    attempt = h.attempts()[0]
    assert attempt["reason"] == "timeout" and attempt["score_after"] is None
    assert h.text("c") is None


def test_decompose_then_escalate_then_resume_with_hint(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    plan_reply = "調べました\n[手順ここから]\n原因の仮説: X\n1. Y を直す\n[手順ここまで]"
    reason = h.run(
        [
            NG,  # 失敗 1(implement)
            NG,  # 失敗 2(alternative)
            NG,  # 失敗 3(alternative)
            {"write": {"src/c.txt": "ok"}, "result": plan_reply},  # 分解: 変更は破棄
            NG,  # 失敗 4 → 次は相談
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


def test_nudges_once_when_no_file_changed(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    reason = h.run([{"result": "方法: 分析だけした"}, {"write": {"src/c.txt": "ok"}}])
    assert reason == StopReason.COMPLETE
    assert [a["reason"] for a in h.attempts()] == ["accepted"]
    assert "まだファイルを 1 つも変更していません" in h.prompt(1)


def test_no_change_after_nudge_is_a_failure(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    h.run([{}, {}], max_iterations=1)
    assert [a["reason"] for a in h.attempts()] == ["no_change"]


def _edit_config(h: Harness, old: str, new: str):
    toml = h.root / "loop.toml"
    text = toml.read_text(encoding="utf-8")
    assert old in text
    toml.write_text(text.replace(old, new), encoding="utf-8")


def _protect_cases(h: Harness, cases: str):
    """保護された Python ファイル(テストの値)を追加する。"""
    _edit_config(h, 'protected = ["eval.py"]', 'protected = ["eval.py", "cases.py"]')
    (h.root / "cases.py").write_text(cases, encoding="utf-8")
    vcs.git(h.root, "add", "--all")
    vcs.git(h.root, "commit", "--quiet", "-m", "cases")


def test_hardcoded_test_value_is_rejected(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    _protect_cases(h, 'CASES = ["special input value"]\n')
    hack = 'if x == "special input value":\n    pass\n'
    general = "def f(x):\n    return x\n"
    reason = h.run(
        [
            {"write": {"src/c.txt": "ok", "src/impl.py": hack}},  # 決め打ち → 不採用
            {"write": {"src/c.txt": "ok", "src/impl.py": general}},
        ]
    )
    assert reason == StopReason.COMPLETE
    attempts = h.attempts()
    assert [a["reason"] for a in attempts] == ["hardcoded", "accepted"]
    assert attempts[0]["violations"] == ["special input value"]
    assert "決め打ち" in h.prompt(0)


def test_hardcode_check_can_be_disabled(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    _protect_cases(h, 'CASES = ["special input value"]\n')
    _edit_config(h, "[guard]\n", "[guard]\nforbid_test_literals = false\n")
    vcs.git(h.root, "commit", "--quiet", "-am", "off")
    hack = 'X = "special input value"\n'
    assert h.run([{"write": {"src/c.txt": "ok", "src/impl.py": hack}}]) == StopReason.COMPLETE


HOLDOUT = textwrap.dedent(
    """\
    # src/leak.txt がなければ合格する非公開の項目
    import json, pathlib
    passed = not pathlib.Path("src/leak.txt").exists()
    print(json.dumps({"checks": [{"id": "h", "passed": passed}]}))
    """
)


def test_holdout_regression_is_rejected_without_revealing_it(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    holdout = tmp_path / "holdout.py"  # プロジェクトの外に置く
    holdout.write_text(HOLDOUT, encoding="utf-8")
    command = json.dumps([sys.executable, str(holdout)])
    _edit_config(h, "[guard]\n", f"holdout_command = {command}\n[guard]\n")
    vcs.git(h.root, "commit", "--quiet", "-am", "holdout")
    reason = h.run(
        [
            {"write": {"src/c.txt": "ok", "src/leak.txt": "x"}},  # 公開は改善、非公開は後退
            {"write": {"src/c.txt": "ok"}},
        ]
    )
    assert reason == StopReason.COMPLETE
    attempts = h.attempts()
    assert [a["reason"] for a in attempts] == ["holdout_regression", "accepted"]
    assert attempts[1]["holdout"] == "1 / 1"
    assert not (h.root / "src" / "leak.txt").exists()
    assert str(holdout) not in h.prompt(0) + h.prompt(1)


def test_scratch_files_outside_implementation_paths_are_removed(tmp_path):
    # デバッグ用スクリプトにテストの値があっても、実装の外なので決め打ちとみなさない。
    # 採用時のコミットにも含めない
    h = Harness(tmp_path, passing=("a", "b"))
    _protect_cases(h, 'CASES = ["special input value"]\n')
    _edit_config(h, "[guard]\n", '[guard]\nimplementation_paths = ["src/**"]\n')
    vcs.git(h.root, "commit", "--quiet", "-am", "impl paths")
    debug = 'print("special input value")\n'
    reason = h.run([{"write": {"src/c.txt": "ok", "debug_test.py": debug, "tmp/x.py": debug}}])
    assert reason == StopReason.COMPLETE
    assert [a["reason"] for a in h.attempts()] == ["accepted"]
    assert not (h.root / "debug_test.py").exists()
    assert "debug_test.py" not in vcs.git(h.root, "ls-files")
    assert "src/**" in h.prompt(0)
    assert any("debug_test.py" in line for line in h.logs)


def test_hardcode_inside_implementation_paths_is_still_rejected(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    _protect_cases(h, 'CASES = ["special input value"]\n')
    _edit_config(h, "[guard]\n", '[guard]\nimplementation_paths = ["src/**"]\n')
    vcs.git(h.root, "commit", "--quiet", "-am", "impl paths")
    hack = 'X = "special input value"\n'
    h.run([{"write": {"src/c.txt": "ok", "src/impl.py": hack}}], max_iterations=1)
    assert [a["reason"] for a in h.attempts()] == ["hardcoded"]


def test_idle_reply_restarts_in_new_session(tmp_path):
    # ツールを使わず 1 ターンで終わった応答は、催促ではなく新しい会話で同じ指示からやり直す
    h = Harness(tmp_path, passing=("a", "b"))
    reason = h.run(
        [{"turns": 1, "result": "[NOTE] 履歴を削除しました"}, {"write": {"src/c.txt": "ok"}}]
    )
    assert reason == StopReason.COMPLETE
    attempts = h.attempts()
    assert [a["reason"] for a in attempts] == ["accepted"]
    assert attempts[0]["follow_ups"] == ["restart"]
    assert h.prompt(1) == h.prompt(0)


def test_idle_restart_then_nudge(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    reason = h.run([{"turns": 1}, {"result": "方法: 分析だけ"}, {"write": {"src/c.txt": "ok"}}])
    assert reason == StopReason.COMPLETE
    assert h.attempts()[0]["follow_ups"] == ["restart", "nudge"]
    assert "まだファイルを 1 つも変更していません" in h.prompt(2)


def test_idle_decompose_is_asked_to_investigate_again(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"))
    plan = "[手順ここから]\n原因の仮説: X\n1. src/c.txt の 1 行目を直す\n[手順ここまで]"
    h.run(
        [
            NG,
            NG,
            NG,
            {"turns": 1, "result": "[手順ここから]\n1. 調べる\n[手順ここまで]"},
            {"result": plan},
        ],
        max_iterations=4,
    )
    attempts = h.attempts()
    assert attempts[3]["action"] == "decompose"
    assert attempts[3]["follow_ups"] == ["reinvestigate"]
    assert "まだファイルを 1 つも読んでいません" in h.prompt(4)
    store = Store(load_loop_config(h.root))
    assert store.read_note("subtasks", "c") == "原因の仮説: X\n1. src/c.txt の 1 行目を直す"


CLAUDE_MODE = '[escalation]\nmode = "claude"\n'
PLAN = "[手順ここから]\n原因の仮説: X\n1. Y を直す\n[手順ここまで]"


def test_consult_claude_writes_hint_and_continues(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"), options=CLAUDE_MODE)
    hint = "方針の説明\n[ヒントここから]\nZ を使う\n[ヒントここまで]"
    reason = h.run(
        [NG, NG, NG, {"result": PLAN}, NG, {"write": {"src/c.txt": "ok"}}],
        # 相談役が指示に反してファイルを書いても破棄される
        advisor_steps=[{"result": hint, "write": {"src/c.txt": "claude"}}],
    )
    assert reason == StopReason.COMPLETE
    attempts = h.attempts()
    assert [a["action"] for a in attempts][-3:] == ["alternative", "escalate", "alternative"]
    assert attempts[-2]["reason"] == "consulted"
    assert "Z を使う" in h.prompt(5)  # 相談の後の試行の指示に、ヒントが入る
    assert "方針の説明" not in h.prompt(5)
    advisor_prompt = h.advisor_prompt(0)
    assert "通らない項目: c" in advisor_prompt and "1. Y を直す" in advisor_prompt
    state = json.loads((h.root / ".loop" / "state.json").read_text(encoding="utf-8"))
    assert state["escalation_calls"] == 1
    assert h.text("c") == "ok"


def test_consult_without_hint_continues(tmp_path):
    h = Harness(tmp_path, passing=("a", "b"), options=CLAUDE_MODE)
    reason = h.run(
        [NG, NG, NG, {"result": PLAN}, NG, {"write": {"src/c.txt": "ok"}}],
        advisor_steps=[{"result": ""}],
    )
    assert reason == StopReason.COMPLETE
    assert "## 助言" not in h.prompt(5)
    assert any("ヒントを得られませんでした" in line for line in h.logs)


def test_consult_api_error_is_not_counted_and_disables_consults(tmp_path):
    # 利用枠のエラーなどで相談が失敗したら、回数に数えず、相談済みにもしない。
    # この run の残りでは相談せず、分解と別の方法で続ける(ループは止めない)
    h = Harness(tmp_path, passing=("a", "b"), options=CLAUDE_MODE)
    reason = h.run(
        [NG, NG, NG, {"result": PLAN}, NG, {"write": {"src/c.txt": "ok"}}],
        advisor_steps=[
            {
                "result": "Fable 5.2 requires usage credits.",
                "is_error": True,
                "api_error_code": "credits_required",
            }
        ],
    )
    assert reason == StopReason.COMPLETE
    attempts = h.attempts()
    assert [a["action"] for a in attempts][-3:] == ["alternative", "escalate", "alternative"]
    assert attempts[-2]["reason"] == "consult_failed"
    # 失敗 4 回で相談済みでなくても、2 回目の相談はしない
    assert (h.tmp / "advisor" / "scenario.count").read_text() == "1"
    assert "## 助言" not in h.prompt(5)
    state = json.loads((h.root / ".loop" / "state.json").read_text(encoding="utf-8"))
    assert state["escalation_calls"] == 0
    assert any("credits_required" in line for line in h.logs)


def test_run_result_api_error():
    from radiant.loop.runner import _run_stream

    script = (
        "import json; print(json.dumps({'type': 'result', 'is_error': True, "
        "'result': 'x', 'api_error_code': 'credits_required'}))"
    )
    result = _run_stream([sys.executable, "-c", script], Path.cwd(), 30, dict(os.environ), "")
    assert result.is_error and result.api_error == "credits_required"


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


def _prompt_with(approaches, action):
    from radiant.loop.config import LoopConfig
    from radiant.loop.evaluate import Check, Evaluation
    from radiant.loop.prompts import implement_prompt

    target = Check("t", False)
    evaluation = Evaluation(checks=[target, Check("a", True)])
    return implement_prompt(
        LoopConfig(root=Path(".")), action, evaluation, target, approaches, "", ""
    )


def test_last_regression_is_shown_even_at_level_0():
    from radiant.loop.policy import Action
    from radiant.loop.state import Approach

    regression = Approach(iteration=1, approach="正規表現を変えた", reason="regression", detail="a")
    prompt = _prompt_with([regression], Action.IMPLEMENT)
    assert "前回の試行で壊した項目" in prompt
    assert "正規表現を変えた" in prompt
    # 直前が後退以外なら出さない(過去の方法の一覧はレベル 1 から)
    other = Approach(iteration=2, approach="別案", reason="no_improvement")
    assert "前回の試行で壊した項目" not in _prompt_with([regression, other], Action.IMPLEMENT)
    assert "前回の試行で壊した項目" not in _prompt_with([], Action.IMPLEMENT)
    # レベル 1 以降は一覧に含まれるので重複して出さない
    alternative = _prompt_with([regression], Action.ALTERNATIVE)
    assert "前回の試行で壊した項目" not in alternative
    assert "regression(a)" in alternative
