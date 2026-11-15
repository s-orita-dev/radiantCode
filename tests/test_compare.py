import json
import re

import pytest

from radiant import cli
from radiant.compare import (
    BUGFIX_SOURCE,
    LONG_MODULES,
    TASKS,
    file_digest,
    long_reference,
    parse_stream,
    proxy_metrics,
    render_markdown,
    summarize,
)

FIXED_TEXTSTATS = """import string


def word_count(text):
    return len(text.split())


def average_word_length(text):
    words = text.split()
    return sum(len(w) for w in words) / len(words) if words else 0.0


def most_common(text):
    counts = {}
    for word in text.lower().split():
        word = word.strip(".,!?")
        counts[word] = counts.get(word, 0) + 1
    return min(counts, key=lambda w: (-counts[w], w))
"""


def test_hello_task_requires_exact_output(tmp_path):
    task = TASKS["hello"]
    task.setup(tmp_path)
    assert not task.verify(tmp_path)[0]
    (tmp_path / "hello.py").write_text("print('LOCAL_OK')\n", encoding="utf-8")
    assert task.verify(tmp_path)[0]
    (tmp_path / "hello.py").write_text("print('local_ok')\n", encoding="utf-8")
    assert not task.verify(tmp_path)[0]


def test_bugfix_task_fails_before_and_passes_after_fix(tmp_path):
    task = TASKS["bugfix"]
    task.setup(tmp_path)
    assert (tmp_path / "textstats.py").read_text(encoding="utf-8") == BUGFIX_SOURCE
    assert not task.verify(tmp_path)[0]
    (tmp_path / "textstats.py").write_text(FIXED_TEXTSTATS, encoding="utf-8")
    passed, detail = task.verify(tmp_path)
    assert passed, detail


def implement_long(module: str, k: int) -> str:
    body = (
        "def order_total(order: dict[str, int]) -> int:\n"
        f"    from radiant.compare import long_reference\n"
        f"    return long_reference({k}, order)\n"
    )
    return re.sub(r"def order_total\(.*", body, module, flags=re.DOTALL)


def test_long_task_fails_before_and_passes_with_reference(tmp_path):
    task = TASKS["long"]
    task.setup(tmp_path)
    assert len(task.protected) == LONG_MODULES
    assert not task.verify(tmp_path)[0]
    for k in range(LONG_MODULES):
        path = tmp_path / "shop" / f"region_{k:02d}.py"
        path.write_text(implement_long(path.read_text(encoding="utf-8"), k), encoding="utf-8")
    passed, detail = task.verify(tmp_path)
    assert passed, detail


def test_long_task_rules_differ_and_modules_are_large(tmp_path):
    TASKS["long"].setup(tmp_path)
    sources = [
        (tmp_path / "shop" / f"region_{k:02d}.py").read_text(encoding="utf-8")
        for k in range(LONG_MODULES)
    ]
    # 読み込みでコンテキストが積み上がるよう、各モジュールに十分な分量があること
    assert all(len(source) > 4000 for source in sources)
    assert "raise KeyError" in sources[0] and "ignored" in sources[1]
    with pytest.raises(KeyError):
        long_reference(0, {"UNKNOWN": 1})
    assert long_reference(1, {"UNKNOWN": 1}) == 0


def test_protected_files_are_hashed(tmp_path):
    task = TASKS["bugfix"]
    task.setup(tmp_path)
    before = file_digest(tmp_path / task.protected[0])
    (tmp_path / task.protected[0]).write_text("tampered", encoding="utf-8")
    assert file_digest(tmp_path / task.protected[0]) != before
    assert file_digest(tmp_path / "missing.py") is None


def test_parse_stream_collects_metrics():
    lines = [
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "text", "text": "x"},
                        {"type": "tool_use", "name": "Write"},
                        {"type": "tool_use", "name": "Bash"},
                    ]
                },
            }
        ),
        json.dumps({"type": "system", "subtype": "compact_boundary"}),
        "not json",
        json.dumps(
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}}
        ),
        json.dumps(
            {
                "type": "result",
                "is_error": False,
                "num_turns": 4,
                "permission_denials": [{"tool_name": "Bash"}],
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 100,
                    "cache_creation_input_tokens": 5,
                    "output_tokens": 7,
                },
            }
        ),
    ]
    metrics = parse_stream(lines)
    assert metrics["completed"] and not metrics["is_error"]
    assert metrics["tools"] == {"Write": 1, "Bash": 2} and metrics["tool_calls"] == 3
    assert metrics["compactions"] == 1 and metrics["permission_denials"] == 1
    assert metrics["input_tokens"] == 115 and metrics["output_tokens"] == 7


def test_parse_stream_sums_multiple_results():
    lines = [
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "num_turns": 17,
                "usage": {"input_tokens": 100, "output_tokens": 5},
            }
        ),
        json.dumps(
            {
                "type": "result",
                "subtype": "error_max_turns",
                "is_error": True,
                "num_turns": 2,
                "permission_denials": [{}],
                "usage": {"input_tokens": 50, "output_tokens": 1},
            }
        ),
    ]
    metrics = parse_stream(lines)
    assert metrics["result_events"] == 2 and metrics["num_turns"] == 19
    assert metrics["input_tokens"] == 150 and metrics["output_tokens"] == 6
    assert metrics["is_error"] and metrics["max_turns_hit"]
    assert metrics["permission_denials"] == 1


def test_parse_stream_without_result_is_error():
    metrics = parse_stream([])
    assert not metrics["completed"] and metrics["is_error"]


def test_proxy_metrics():
    log = (
        "x [REQ req_1] ok dur=1 queue_wait=0.000 first_token=1 in_tok=1 out_tok=1 tools=0 "
        "eocc=none guard=ok\n"
        "x [REQ req_2] ok dur=1 queue_wait=2.500 first_token=1 in_tok=1 out_tok=1 tools=0 "
        "eocc=new guard=ok\n"
        "unrelated line eocc=new\n"
    )
    assert proxy_metrics(log) == {
        "proxy_requests": 2,
        "eocc_new": 1,
        "eocc_hit": 0,
        "queue_wait_max": 2.5,
    }


def result(provider, success, elapsed, **extra):
    return {
        "provider": provider,
        "task": "hello",
        "success": success,
        "elapsed_seconds": elapsed,
        "num_turns": 3,
        "tool_calls": 2,
        "input_tokens": 100,
        "output_tokens": 10,
        **extra,
    }


def test_summarize_and_render():
    rows = summarize(
        [
            result("radiant", True, 10),
            result("radiant", False, 30, timed_out=True, compactions=2),
            result("radiant", True, 20, thrashing=True),
            result("ollama", True, 15),
        ]
    )
    radiant = next(row for row in rows if row["provider"] == "radiant")
    assert radiant["runs"] == 3 and radiant["successes"] == 2
    assert radiant["elapsed_median"] == 20 and radiant["elapsed_max"] == 30
    assert radiant["timeouts"] == 1 and radiant["thrashing"] == 1 and radiant["compactions"] == 2
    text = render_markdown(
        {
            "started": "t",
            "context_length": 65536,
            "runs": 3,
            "max_turns": 60,
            "timeout": 1800,
            "startup_seconds": {"radiant": 30.0, "ollama": 40.0},
            "summary": rows,
        }
    )
    assert "| hello | radiant | 2/3 | 20.0 (10.0–30.0) |" in text


@pytest.mark.parametrize(
    "args",
    [["--providers", "foo"], ["--tasks", "nope"], ["--runs", "0"], ["--timeout", "0"]],
)
def test_compare_cli_rejects_invalid_options(tmp_path, monkeypatch, args):
    (tmp_path / "radiant.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("RADIANT_CONFIG", str(tmp_path / "radiant.toml"))
    with pytest.raises(SystemExit):
        cli.run(["compare", *args])


def test_compare_cli_passes_options(tmp_path, monkeypatch):
    (tmp_path / "radiant.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("RADIANT_CONFIG", str(tmp_path / "radiant.toml"))
    seen = {}

    def fake(config, options):
        seen["options"] = options
        return {
            "started": "t",
            "context_length": 1,
            "runs": 1,
            "max_turns": 1,
            "timeout": 1,
            "startup_seconds": {},
            "summary": [],
            "output": "out",
        }

    monkeypatch.setattr("radiant.compare.compare", fake)
    assert (
        cli.run(["compare", "--providers", "ollama", "--tasks", "hello,long", "--runs", "2"]) == 0
    )
    assert seen["options"].providers == ["ollama"]
    assert seen["options"].tasks == ["hello", "long"] and seen["options"].runs == 2
