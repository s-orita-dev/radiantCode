import json
import sys
import textwrap
import time

import psutil
import pytest

from radiant.loop.config import LoopConfig
from radiant.loop.evaluate import Check, Evaluation, parse_output, run_evaluation
from radiant.loop.evaluators.pytest_eval import parse_junit
from radiant.loop.process import run_command

PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]


def pytest_config(root, **eval_options) -> LoopConfig:
    return LoopConfig.model_validate(
        {"root": root, "eval": {"builtin": "pytest", "pytest_command": PYTEST, **eval_options}}
    )


def command_config(root, script: str, timeout: float = 60) -> LoopConfig:
    (root / "eval.py").write_text(textwrap.dedent(script), encoding="utf-8")
    return LoopConfig.model_validate(
        {
            "root": root,
            "eval": {"command": [sys.executable, "eval.py"], "timeout_secs": timeout},
        }
    )


def test_evaluation_score():
    evaluation = Evaluation(
        checks=[Check("a", True, 2), Check("b", False, 1), Check("c", True, 0.5)]
    )
    assert evaluation.ok
    assert evaluation.score == 2.5
    assert evaluation.max_score == 3.5
    assert evaluation.passed_ids == {"a", "c"}
    assert [check.id for check in evaluation.failed] == ["b"]
    assert Evaluation(error="x").score == 0
    assert not Evaluation(error="x").ok


def test_parse_output_uses_last_line_and_truncates():
    payload = {
        "checks": [
            {"id": "a", "passed": True, "weight": 2, "extra": "ignored"},
            {"id": "b", "passed": False, "message": "x" * 5000},
        ]
    }
    checks = parse_output("ログ\n" + json.dumps(payload) + "\n\n")
    assert checks[0] == Check("a", True, 2, "")
    assert checks[1].passed is False and len(checks[1].message) == 2000


@pytest.mark.parametrize(
    ("stdout", "message"),
    [
        ("", "何も出力"),
        ("not json", "JSON が不正"),
        ('{"checks": [{"id": "a"}]}', "JSON が不正"),
        ('{"checks": [{"id": "a", "passed": true, "weight": 0}]}', "JSON が不正"),
        ('{"checks": [{"id": "", "passed": true}]}', "JSON が不正"),
        ('{"checks": []}', "1 つもありません"),
        ('{"checks": [{"id": "a", "passed": true}, {"id": "a", "passed": false}]}', "重複"),
    ],
)
def test_parse_output_rejects_invalid(stdout, message):
    with pytest.raises(ValueError, match=message):
        parse_output(stdout)


def test_parse_junit(tmp_path):
    report = tmp_path / "junit.xml"
    report.write_text(
        textwrap.dedent(
            """\
            <testsuites><testsuite>
              <testcase classname="tests.test_a" name="test_ok"/>
              <testcase classname="tests.test_a" name="test_fail">
                <failure message="assert 1 == 2">detail</failure></testcase>
              <testcase classname="tests.test_a" name="test_error">
                <error message="fixture error"/></testcase>
              <testcase classname="tests.test_a" name="test_skip">
                <skipped message="no module"/></testcase>
              <testcase classname="tests.test_a" name="test_ok"/>
            </testsuite></testsuites>
            """
        ),
        encoding="utf-8",
    )
    checks = parse_junit(report)
    assert [(c.id, c.passed) for c in checks] == [
        ("tests.test_a::test_ok", True),
        ("tests.test_a::test_fail", False),
        ("tests.test_a::test_error", False),
        ("tests.test_a::test_skip", False),
        ("tests.test_a::test_ok#2", True),
    ]
    assert checks[1].message == "assert 1 == 2\ndetail"
    assert checks[2].message == "fixture error"
    assert checks[3].message == "skipped: no module"


def test_builtin_pytest_scores_real_project(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_app.py").write_text(
        textwrap.dedent(
            """\
            import pytest

            def test_pass():
                assert True

            def test_fail():
                assert 1 == 2

            @pytest.mark.parametrize("x", [1, 2])
            def test_param(x):
                assert x == 1
            """
        ),
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_broken.py").write_text("import missing_module\n", encoding="utf-8")
    evaluation = run_evaluation(pytest_config(tmp_path))
    assert evaluation.ok, evaluation.error
    results = {check.id: check.passed for check in evaluation.checks}
    assert results == {
        "tests.test_app::test_pass": True,
        "tests.test_app::test_fail": False,
        "tests.test_app::test_param[1]": True,
        "tests.test_app::test_param[2]": False,
        # 収集エラーも不合格の項目になり、他のテストの採点は続行される
        "::tests.test_broken": False,
    }


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ([sys.executable, "-c", "import sys; sys.exit(3)"], "pytest の結果がありません"),
        (["radiant-no-such-command"], ""),
    ],
)
def test_builtin_pytest_errors(tmp_path, command, message):
    evaluation = run_evaluation(pytest_config(tmp_path, pytest_command=command))
    assert not evaluation.ok
    assert message in evaluation.error


def test_builtin_pytest_without_tests(tmp_path):
    evaluation = run_evaluation(pytest_config(tmp_path))
    assert evaluation.error == "テストが 1 件も見つかりませんでした"


def test_custom_command(tmp_path):
    config = command_config(
        tmp_path,
        """\
        import json
        print("準備中")
        print(json.dumps({"checks": [{"id": "日本語", "passed": True}]}, ensure_ascii=False))
        """,
    )
    evaluation = run_evaluation(config)
    assert evaluation.checks == [Check("日本語", True)]


def test_custom_command_invalid_output(tmp_path):
    evaluation = run_evaluation(command_config(tmp_path, "print('hello')\n"))
    assert "JSON が不正" in evaluation.error


def test_timeout_kills_process_tree(tmp_path):
    # 子が孫を起動して待つ。制限時間を超えたら孫まで止まること
    pid_file = tmp_path / "grandchild.pid"
    config = command_config(
        tmp_path,
        f"""\
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open({str(pid_file)!r}, "w").write(str(child.pid))
        time.sleep(60)
        """,
        timeout=3,
    )
    start = time.monotonic()
    evaluation = run_evaluation(config)
    assert "3 秒以内に終わりませんでした" in evaluation.error
    assert time.monotonic() - start < 30
    grandchild = int(pid_file.read_text())
    assert not psutil.pid_exists(grandchild) or (
        psutil.Process(grandchild).status() == psutil.STATUS_ZOMBIE
    )


def test_run_command_passes_stdin_and_decodes_utf8(tmp_path):
    result = run_command(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
        tmp_path,
        30,
        stdin_text="日本語の指示",
    )
    assert result.returncode == 0
    assert result.stdout == "日本語の指示"
    assert not result.timed_out
