"""radiant と Ollama を同一条件で Claude Code に接続し、実タスクの成否と所要時間を比較する。

公平性のための前提:
- VRAM 16GB では両方を同時に載せられないため、プロバイダーごとに排他的に起動する。
- モデル読み込み時間はタスク計測から分離し、startup_seconds として別に記録する。
- 成否はモデルの自己申告ではなく、ベンチ側でテストを実行して判定する。
- Claude Code は隔離した設定ディレクトリと MCP なしで起動し、個人設定の影響を除く。
"""

import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx
import psutil

from radiant.config import Config, upstream_headers
from radiant.procman import ProcessManager, claude_environment, ensure_token

AVAILABLE_TOOLS = "Read,Write,Edit,Glob,Grep,Bash,PowerShell"
PYTHON_TOOLS = "Read,Write,Edit,Glob,Grep,Bash(python:*),PowerShell(python:*)"
THRASHING = "Autocompact is thrashing"
SETTINGS_KEYS = ("ANTHROPIC_", "CLAUDE_CODE_", "API_TIMEOUT_MS")


# ---------------------------------------------------------------- タスク定義


@dataclass
class Task:
    name: str
    description: str
    prompt: str
    setup: Callable[[Path], None]
    verify: Callable[[Path], tuple[bool, str]]
    protected: list[str] = field(default_factory=list)


def run_unittest(workspace: Path) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            [sys.executable, "-m", "unittest"],
            cwd=workspace,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False, "unittest timed out"
    return result.returncode == 0, (result.stdout + result.stderr)[-2000:]


def setup_hello(workspace: Path):
    workspace.mkdir(parents=True, exist_ok=True)


def verify_hello(workspace: Path) -> tuple[bool, str]:
    target = workspace / "hello.py"
    if not target.is_file():
        return False, "hello.py がありません"
    try:
        result = subprocess.run(
            [sys.executable, str(target)],
            cwd=workspace,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False, "hello.py timed out"
    return result.stdout.strip() == "LOCAL_OK", result.stdout[-500:] + result.stderr[-500:]


BUGFIX_SOURCE = '''"""Small text statistics helpers."""


def word_count(text: str) -> int:
    """Number of whitespace-separated words."""
    return len(text.split(" "))


def average_word_length(text: str) -> float:
    """Mean word length; 0.0 for text without words."""
    words = text.split()
    return sum(len(word) for word in words) / len(words)


def most_common(text: str) -> str:
    """Most frequent word, case-insensitive, ignoring the punctuation .,!? ;
    ties go to the alphabetically first word."""
    counts = {}
    for word in text.lower().split():
        counts[word] = counts.get(word, 0) + 1
    return max(counts, key=counts.get)
'''

BUGFIX_TESTS = """import unittest

from textstats import average_word_length, most_common, word_count


class TextStatsTest(unittest.TestCase):
    def test_word_count(self):
        self.assertEqual(word_count("one two  three\\nfour"), 4)
        self.assertEqual(word_count("   "), 0)

    def test_average_word_length(self):
        self.assertAlmostEqual(average_word_length("ab abcd"), 3.0)
        self.assertEqual(average_word_length(""), 0.0)

    def test_most_common(self):
        self.assertEqual(most_common("Cat dog. cat, DOG! bird cat?"), "cat")
        self.assertEqual(most_common("pear apple pear apple"), "apple")


if __name__ == "__main__":
    unittest.main()
"""


def setup_bugfix(workspace: Path):
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "textstats.py").write_text(BUGFIX_SOURCE, encoding="utf-8")
    (workspace / "test_textstats.py").write_text(BUGFIX_TESTS, encoding="utf-8")


LONG_MODULES = 10
LONG_TABLE_SIZE = 200


def long_rules(k: int) -> dict:
    return {"bulk": 3 + k % 4, "threshold": 1000 + 250 * k, "discount": 5 + k}


def long_table(k: int) -> dict[str, int]:
    # 再現性のため乱数ではなく決定的な式で価格を作る。
    return {
        f"R{k:02d}-{i:04d}": 100 + (k * 7919 + i * 104729) % 900 for i in range(LONG_TABLE_SIZE)
    }


def long_reference(k: int, order: dict[str, int]) -> int:
    rules, table = long_rules(k), long_table(k)
    total = 0
    for sku, quantity in order.items():
        if sku not in table:
            if k % 2 == 0:
                raise KeyError(sku)
            continue
        total += table[sku] * (quantity - quantity // rules["bulk"])
    if total >= rules["threshold"]:
        total = total * (100 - rules["discount"]) // 100
    return total


def long_module(k: int) -> str:
    rules = long_rules(k)
    unknown = (
        "If the order contains a SKU that is not in PRICE_TABLE, raise KeyError."
        if k % 2 == 0
        else "SKUs that are not in PRICE_TABLE are ignored (they cost nothing)."
    )
    rows = "\n".join(f'    "{sku}": {price},' for sku, price in long_table(k).items())
    return f'''"""Region {k:02d} pricing rules.

order_total(order) receives a dict mapping SKU strings to positive integer
quantities and returns the order total in yen as an int.

Rules for this region:
1. Each line costs PRICE_TABLE[sku] * charged_quantity.
2. Bulk offer: for every {rules["bulk"]} units of the same SKU one unit is free,
   i.e. charged_quantity = quantity - quantity // {rules["bulk"]}.
3. If the sum of all lines is at least {rules["threshold"]}, apply a {rules["discount"]}% discount
   to the sum, rounding down: total = total * (100 - {rules["discount"]}) // 100.
4. {unknown}
5. An empty order costs 0.
"""

PRICE_TABLE = {{
{rows}
}}


def order_total(order: dict[str, int]) -> int:
    raise NotImplementedError
'''


def long_cases(k: int) -> list[tuple[dict[str, int], int | None]]:
    skus = list(long_table(k))
    bulk = long_rules(k)["bulk"]
    cases = [
        ({}, 0),
        ({skus[3]: 1}, None),
        ({skus[10]: 10, skus[11]: bulk, skus[12]: 2}, None),
        ({skus[5]: 1, "UNKNOWN-SKU": 2}, None),
    ]
    result = []
    for order, expected in cases:
        try:
            value = long_reference(k, order) if expected is None else expected
        except KeyError:
            value = None
        result.append((order, value))
    return result


def long_test(k: int) -> str:
    lines = [
        "import unittest",
        "",
        f"from shop.region_{k:02d} import order_total",
        "",
        "",
        f"class Region{k:02d}Test(unittest.TestCase):",
    ]
    for i, (order, expected) in enumerate(long_cases(k)):
        lines.append(f"    def test_case_{i}(self):")
        if expected is None:
            lines.append("        with self.assertRaises(KeyError):")
            lines.append(f"            order_total({order!r})")
        else:
            lines.append(f"        self.assertEqual(order_total({order!r}), {expected})")
        lines.append("")
    return "\n".join(lines)


def setup_long(workspace: Path):
    (workspace / "shop").mkdir(parents=True, exist_ok=True)
    (workspace / "tests").mkdir(parents=True, exist_ok=True)
    (workspace / "shop" / "__init__.py").write_text("", encoding="utf-8")
    (workspace / "tests" / "__init__.py").write_text("", encoding="utf-8")
    for k in range(LONG_MODULES):
        (workspace / "shop" / f"region_{k:02d}.py").write_text(long_module(k), encoding="utf-8")
        (workspace / "tests" / f"test_region_{k:02d}.py").write_text(long_test(k), encoding="utf-8")


TASKS = {
    task.name: task
    for task in [
        Task(
            "hello",
            "短い: 1ファイル作成と実行",
            "Create hello.py in the current directory that prints exactly LOCAL_OK, "
            "then run it with python and confirm the output.",
            setup_hello,
            verify_hello,
        ),
        Task(
            "bugfix",
            "中: 3件のバグ修正とテスト実行",
            "Run `python -m unittest -v` in the current directory. Fix the bugs in "
            "textstats.py so that all tests pass. Do not modify test_textstats.py.",
            setup_bugfix,
            run_unittest,
            ["test_textstats.py"],
        ),
        Task(
            "long",
            f"長: {LONG_MODULES}モジュールの読解と実装(圧縮が起きやすい)",
            f"The package shop/ contains {LONG_MODULES} modules (shop/region_00.py to "
            f"shop/region_{LONG_MODULES - 1:02d}.py). Each module has an unimplemented "
            "function order_total. Read each module's docstring carefully, because the "
            "rules differ between regions, and implement every function. Run "
            "`python -m unittest -v` to check your work. Do not modify files under tests/.",
            setup_long,
            run_unittest,
            [f"tests/test_region_{k:02d}.py" for k in range(LONG_MODULES)],
        ),
    ]
}


# ---------------------------------------------------------------- 結果の解析


def file_digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def parse_stream(lines: list[str]) -> dict:
    """Claude Code の stream-json 出力から指標を取り出す。"""
    tools: Counter = Counter()
    compactions = 0
    # サブエージェント完了などで続きのターンが走ると result が複数回出るため、すべて合算する。
    finals: list[dict] = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tools[block.get("name", "?")] += 1
        elif kind == "system" and event.get("subtype") == "compact_boundary":
            compactions += 1
        elif kind == "result":
            finals.append(event)

    def total(key: str) -> int:
        return sum((final.get("usage") or {}).get(key) or 0 for final in finals)

    last = finals[-1] if finals else {}
    return {
        "completed": bool(finals),
        "result_events": len(finals),
        "is_error": not finals or any(final.get("is_error", True) for final in finals),
        "subtype": last.get("subtype"),
        "max_turns_hit": any(final.get("subtype") == "error_max_turns" for final in finals),
        "num_turns": sum(final.get("num_turns") or 0 for final in finals) if finals else None,
        "tool_calls": sum(tools.values()),
        "tools": dict(tools),
        "permission_denials": sum(len(final.get("permission_denials") or []) for final in finals),
        "compactions": compactions,
        "input_tokens": total("input_tokens")
        + total("cache_read_input_tokens")
        + total("cache_creation_input_tokens"),
        "output_tokens": total("output_tokens"),
        "result_tail": str(last.get("result") or "")[-500:],
    }


def proxy_metrics(text: str) -> dict:
    """radiant のプロキシログ(計測区間の追記分)から EoCC と待ち時間を集計する。"""
    eocc: Counter = Counter()
    queue_max = 0.0
    requests = 0
    for line in text.splitlines():
        if "[REQ " not in line:
            continue
        requests += 1
        for part in line.split():
            if part.startswith("eocc="):
                eocc[part[5:]] += 1
            elif part.startswith("queue_wait="):
                try:
                    queue_max = max(queue_max, float(part[11:]))
                except ValueError:
                    pass
    return {
        "proxy_requests": requests,
        "eocc_new": eocc["new"],
        "eocc_hit": eocc["hit"],
        "queue_wait_max": queue_max,
    }


def median(values: list) -> float | None:
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def summarize(results: list[dict]) -> list[dict]:
    groups: dict[tuple[str, str], list[dict]] = {}
    for result in results:
        groups.setdefault((result["provider"], result["task"]), []).append(result)
    rows = []
    for (provider, task), items in groups.items():
        ok = [r for r in items if r["success"]]
        rows.append(
            {
                "provider": provider,
                "task": task,
                "runs": len(items),
                "successes": len(ok),
                "success_rate": len(ok) / len(items),
                "elapsed_median": median([r["elapsed_seconds"] for r in items]),
                "elapsed_min": min(r["elapsed_seconds"] for r in items),
                "elapsed_max": max(r["elapsed_seconds"] for r in items),
                "turns_median": median([r.get("num_turns") for r in items]),
                "tool_calls_median": median([r.get("tool_calls") for r in items]),
                "input_tokens_median": median([r.get("input_tokens") for r in items]),
                "output_tokens_median": median([r.get("output_tokens") for r in items]),
                "compactions": sum(r.get("compactions", 0) for r in items),
                "eocc_new": sum(r.get("eocc_new", 0) for r in items),
                "thrashing": sum(bool(r.get("thrashing")) for r in items),
                "timeouts": sum(bool(r.get("timed_out")) for r in items),
                "max_turns_hit": sum(bool(r.get("max_turns_hit")) for r in items),
                "permission_denials": sum(r.get("permission_denials", 0) for r in items),
            }
        )
    return sorted(rows, key=lambda row: (row["task"], row["provider"]))


def render_markdown(report: dict) -> str:
    def num(value, digits=1):
        return "—" if value is None else f"{value:.{digits}f}"

    lines = [
        f"# radiant / Ollama 比較 ({report['started']})",
        "",
        f"- コンテキスト長: {report['context_length']} / 試行回数: {report['runs']}"
        f" / 最大ターン: {report['max_turns']} / タイムアウト: {report['timeout']}秒",
        "- 起動時間(モデル読み込み込み、タスク計測には含まない): "
        + ", ".join(f"{k} {v:.1f}秒" for k, v in report["startup_seconds"].items()),
        "- 入力トークンはキャッシュ計上方法が両者で異なるため、効率比較には使わないこと。",
        "",
        "| タスク | プロバイダー | 成功 | 所要時間 中央値 (最小–最大) 秒 | ターン | ツール"
        " | 入力tok | 出力tok | CC圧縮 | EoCC | thrash | timeout | 上限 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in report["summary"]:
        lines.append(
            f"| {row['task']} | {row['provider']} | {row['successes']}/{row['runs']} | "
            f"{num(row['elapsed_median'])} ({num(row['elapsed_min'])}–"
            f"{num(row['elapsed_max'])}) | {num(row['turns_median'], 0)} | "
            f"{num(row['tool_calls_median'], 0)} | {num(row['input_tokens_median'], 0)} | "
            f"{num(row['output_tokens_median'], 0)} | {row['compactions']} | {row['eocc_new']} | "
            f"{row['thrashing']} | {row['timeouts']} | {row.get('max_turns_hit', 0)} |"
        )
    lines += [
        "",
        "CC圧縮 = Claude Code の自動圧縮回数、EoCC = radiant プロキシの圧縮回数(Ollama は常に0)。",
        "上限 = 最大ターン数で打ち切られた試行の数(成功判定はテスト結果のみで行う)。",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- プロバイダー


def powershell(script: Path, log_dir: Path, *args: str, timeout: float = 1200) -> str:
    # ollama.ps1 が起動する ollama serve は親の標準出力ハンドルを継承する。パイプで受けると
    # サーバーが終了するまで EOF が来ずに待ち続けるため、ファイルへ書き出して読む。
    # 継承されたハンドルで削除できないため、一時ファイルではなく固定名で残す。
    log_dir.mkdir(parents=True, exist_ok=True)
    out_path = log_dir / f"compare-{args[0]}.out.log"
    err_path = log_dir / f"compare-{args[0]}.err.log"
    with out_path.open("wb") as out, err_path.open("wb") as err:
        returncode = subprocess.call(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
            + list(args),
            stdout=out,
            stderr=err,
            timeout=timeout,
        )
    stdout = out_path.read_text(encoding="utf-8", errors="replace")
    stderr = err_path.read_text(encoding="utf-8", errors="replace")
    if returncode != 0:
        raise RuntimeError(f"{script.name} {' '.join(args)} が失敗しました:\n{stderr[-2000:]}")
    return stdout


class RadiantProvider:
    name = "radiant"

    def __init__(self, config: Config):
        self.config = config
        self.model = "radiant-local"
        self.proxy_log = config.state_dir / "logs" / "proxy.log"
        self._log_offset = 0

    def check(self):
        # Strata はモデルを自分で管理するため、radiant の model_path は確認しない。
        if self.config.server.engine == "strata":
            return
        if not self.config.resolve(self.config.server.model_path).is_file():
            raise RuntimeError("radiant のモデルファイルがありません")

    def start(self):
        ProcessManager(self.config).start()

    def stop(self):
        ProcessManager(self.config).stop()

    def environment(self) -> dict[str, str]:
        return claude_environment(self.config, ensure_token(self.config.state_dir))

    def wait_idle(self, limit: float = 300):
        # 他のセッションが同じ推論サーバーを使っていると所要時間が汚染されるため、空くまで待つ。
        deadline = time.monotonic() + limit
        while True:
            try:
                slots = httpx.get(
                    f"{self.config.server_url}/slots",
                    timeout=5,
                    trust_env=False,
                    headers=upstream_headers(self.config),
                )
                busy = slots.status_code == 200 and any(
                    slot.get("is_processing") for slot in slots.json()
                )
            # Strata の /slots は形式が公開されていないため、llama-server と異なる形式
            # (配列でない等)なら判定できないものとして待たずに進める。
            except (httpx.HTTPError, ValueError, AttributeError, TypeError):
                busy = False
            if not busy:
                return
            if time.monotonic() > deadline:
                raise RuntimeError("推論サーバーが他の処理で使用中のため計測できません")
            time.sleep(5)

    def begin(self):
        self.wait_idle()
        self._log_offset = self.proxy_log.stat().st_size if self.proxy_log.exists() else 0

    def end(self) -> dict:
        if not self.proxy_log.exists():
            return {}
        with self.proxy_log.open("rb") as handle:
            handle.seek(self._log_offset)
            return proxy_metrics(handle.read().decode("utf-8", errors="replace"))


class OllamaProvider:
    name = "ollama"
    base_url = "http://127.0.0.1:11434"

    def __init__(self, config: Config, context_length: int):
        self.config = config
        self.context_length = context_length
        self.script = config.root / "scripts" / "ollama.ps1"
        self.log_dir = config.state_dir / "ollama"
        self.model = f"radiant-qwen3-coder:30b-ctx{context_length}"

    def check(self):
        if not (self.config.root / ".tools" / "ollama" / "ollama.exe").is_file():
            raise RuntimeError("Ollama が未導入です。docs/OLLAMA.md の手順で導入してください")

    def start(self):
        output = powershell(
            self.script, self.log_dir, "prepare", "-ContextLength", str(self.context_length)
        )
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        if not lines or lines[-1] != self.model:
            raise RuntimeError(f"Ollama のモデル準備結果が想定外です: {lines[-1:] or output}")

    def stop(self):
        powershell(self.script, self.log_dir, "stop", timeout=120)

    def environment(self) -> dict[str, str]:
        env = dict(os.environ)
        for key in (
            "ANTHROPIC_API_KEY",
            "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CODE_USE_FOUNDRY",
        ):
            env.pop(key, None)
        env.update(
            ANTHROPIC_BASE_URL=self.base_url,
            ANTHROPIC_AUTH_TOKEN="ollama",
            ANTHROPIC_MODEL=self.model,
            API_TIMEOUT_MS="3600000",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            CLAUDE_CODE_MAX_CONTEXT_TOKENS=str(self.context_length),
            CLAUDE_CODE_MAX_OUTPUT_TOKENS=str(self.config.proxy.max_tokens_cap),
        )
        for family in ("HAIKU", "SONNET", "OPUS", "FABLE"):
            env[f"ANTHROPIC_DEFAULT_{family}_MODEL"] = self.model
        return env

    def begin(self):
        pass

    def end(self) -> dict:
        return {}


# ---------------------------------------------------------------- 実行


@dataclass
class Options:
    providers: list[str]
    tasks: list[str]
    runs: int = 3
    timeout: float = 1800
    max_turns: int = 60
    output: Path | None = None


def kill_tree(process: subprocess.Popen):
    try:
        parent = psutil.Process(process.pid)
        for child in parent.children(recursive=True):
            child.kill()
        parent.kill()
    except psutil.NoSuchProcess:
        pass


def run_one(provider, task: Task, run_dir: Path, options: Options) -> dict:
    workspace = run_dir / "workspace"
    task.setup(workspace)
    digests = {name: file_digest(workspace / name) for name in task.protected}
    config_dir = run_dir / "claude-config"
    config_dir.mkdir(parents=True, exist_ok=True)

    env = provider.environment()
    # 個人の CLAUDE.md・MCP・プラグインの影響を除くため、設定ディレクトリを隔離する。
    env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    # タスク内の `python` がこの環境の Python に解決されるようにする。
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    # タスク完了後にモデルが自動メモリ書き込みやバックグラウンド作業へ脱線し、
    # 所要時間がタスク自体ではなく脱線の度合いを測ってしまうのを防ぐ。
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
    settings = run_dir / "settings.json"
    settings.write_text(
        json.dumps({"env": {k: v for k, v in env.items() if k.startswith(SETTINGS_KEYS)}}),
        encoding="utf-8",
    )
    claude = shutil.which("claude")
    if not claude:
        raise RuntimeError("Claude Code がありません")
    command = [
        claude,
        "-p",
        task.prompt,
        "--output-format",
        "stream-json",
        "--verbose",
        "--settings",
        str(settings),
        "--model",
        provider.model,
        "--strict-mcp-config",
        # スキル(code-review 等)や Agent・ReportFindings などタスクに不要なツールを使わせない。
        "--disable-slash-commands",
        "--tools",
        AVAILABLE_TOOLS,
        "--max-turns",
        str(options.max_turns),
        "--allowedTools",
        PYTHON_TOOLS,
    ]
    stdout_path, stderr_path = run_dir / "claude.stdout.jsonl", run_dir / "claude.stderr.log"
    provider.begin()
    begin = time.monotonic()
    timed_out = False
    with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
        process = subprocess.Popen(command, cwd=workspace, env=env, stdout=out, stderr=err)
        try:
            returncode = process.wait(timeout=options.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(process)
            returncode = process.wait()
    elapsed = time.monotonic() - begin
    backend = provider.end()

    stdout = stdout_path.read_text(encoding="utf-8", errors="replace")
    stderr = stderr_path.read_text(encoding="utf-8", errors="replace")
    metrics = parse_stream(stdout.splitlines())
    passed, detail = task.verify(workspace)
    tampered = [name for name, digest in digests.items() if file_digest(workspace / name) != digest]
    return {
        "provider": provider.name,
        "task": task.name,
        "elapsed_seconds": round(elapsed, 3),
        "returncode": returncode,
        "timed_out": timed_out,
        "success": passed and not tampered and not timed_out,
        "verification": detail[-1000:],
        "tampered": tampered,
        "thrashing": THRASHING in stdout or THRASHING in stderr,
        **metrics,
        **backend,
    }


def compare(config: Config, options: Options) -> dict:
    unknown = set(options.tasks) - set(TASKS)
    if unknown:
        raise ValueError(f"未知のタスク: {', '.join(sorted(unknown))}")
    context = config.server.ctx_size
    available = {"radiant": RadiantProvider(config), "ollama": OllamaProvider(config, context)}
    providers = [available[name] for name in options.providers]
    for provider in providers:
        provider.check()

    started = datetime.now().strftime("%Y%m%d-%H%M%S")
    # Claude Code は作業ディレクトリを cwd にして起動するため、相対パスは絶対化しておく。
    out_dir = (options.output or config.state_dir / "compare" / started).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    radiant_was_running = any(v.get("alive") for v in ProcessManager(config).status().values())

    results: list[dict] = []
    startup: dict[str, float] = {}
    try:
        for provider in providers:
            # VRAM を奪い合わないよう、計測対象以外のバックエンドは必ず停止する。
            for other in available.values():
                other.stop()
            begin = time.monotonic()
            provider.start()
            startup[provider.name] = round(time.monotonic() - begin, 3)
            print(f"[{provider.name}] 起動 {startup[provider.name]:.1f}秒", flush=True)
            for run in range(options.runs):
                for name in options.tasks:
                    run_dir = out_dir / provider.name / name / f"run{run + 1}"
                    result = run_one(provider, TASKS[name], run_dir, options)
                    result["run"] = run + 1
                    results.append(result)
                    (run_dir / "result.json").write_text(
                        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                    print(
                        f"[{provider.name}] {name} run{run + 1}: "
                        f"{'成功' if result['success'] else '失敗'} "
                        f"{result['elapsed_seconds']:.1f}秒 turns={result.get('num_turns')}",
                        flush=True,
                    )
            provider.stop()
    finally:
        available["ollama"].stop()
        if radiant_was_running:
            available["radiant"].start()

    report = {
        "started": started,
        "context_length": context,
        "runs": options.runs,
        "max_turns": options.max_turns,
        "timeout": options.timeout,
        "providers": options.providers,
        "tasks": options.tasks,
        "startup_seconds": startup,
        "summary": summarize(results),
        "results": results,
    }
    (out_dir / "summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "summary.md").write_text(render_markdown(report), encoding="utf-8")
    report["output"] = str(out_dir)
    return report
