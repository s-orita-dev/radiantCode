"""再現可能な推論ベンチマーク。ツール呼び出しは検査のみで実行しない。"""

import json
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

from radiant.config import upstream_headers
from radiant.proxy.tokens import estimate_tokens

CASES = [
    ("Read", {"file_path": "src/main.py"}, "Read src/main.py."),
    (
        "Write",
        {"file_path": "hello.py", "content": "print('hello')"},
        "Write hello.py with exactly print('hello').",
    ),
    ("Bash", {"command": "git status"}, "Run git status using Bash."),
    ("Grep", {"pattern": "TODO", "path": "src"}, "Find TODO under src using Grep."),
    ("Glob", {"pattern": "**/*.py"}, "List Python files using Glob with **/*.py."),
    (
        "Edit",
        {"file_path": "a.py", "old_string": "old", "new_string": "new"},
        "In a.py replace old with new using Edit.",
    ),
    ("PowerShell", {"command": "Get-Date"}, "Run Get-Date using PowerShell."),
    (
        "WebFetch",
        {"url": "https://github.com", "prompt": "title"},
        "Use WebFetch on https://github.com with prompt title.",
    ),
    ("Read", {"file_path": "README.md"}, "Read README.md."),
    (
        "Write",
        {"file_path": "result.txt", "content": "42"},
        "Write result.txt containing exactly 42, no newline.",
    ),
]


def benchmark(config, output: Path, prompt_tokens: int = 20000, max_tokens: int = 256) -> dict:
    def post(client, path, payload):
        response = client.post(path, json=payload)
        response.raise_for_status()
        return response.json()

    strata = config.server.engine == "strata"
    with httpx.Client(
        base_url=config.server_url,
        trust_env=False,
        timeout=config.proxy.timeout_secs,
        headers=upstream_headers(config),
    ) as client:
        seed = "def add(a, b):\n    return a + b\n# Review this code for correctness.\n"
        if strata:
            # Strata には /tokenize がないため文字数から見積もる。実際の入力トークン数は
            # 応答の usage.prompt_tokens で確認する(prompt_tokens_corpus は推定値)。
            sample_tokens = estimate_tokens(seed * 100, config.eocc.chars_per_token)
        else:
            # 固定の繰り返しコーパスを実際のトークナイザーで数え、目標長に合わせて拡大する。
            sample_tokens = len(post(client, "/tokenize", {"content": seed * 100})["tokens"])
        repeats = max(1, round(prompt_tokens * 100 / max(1, sample_tokens)))
        prompt = seed * repeats + "\nExplain this code and suggest improvements."
        if strata:
            # cache_prompt=false 相当の指定がないため、毎回異なる先頭行を付けて
            # 前回の計測のプロンプトキャッシュが効かないようにする(prefill の過大評価防止)。
            prompt = f"# run {secrets.token_hex(8)}\n" + prompt
            actual = estimate_tokens(prompt, config.eocc.chars_per_token)
        else:
            actual = len(post(client, "/tokenize", {"content": prompt})["tokens"])
        payload = {
            "model": config.server.model_alias,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": 0,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if not strata:
            payload["cache_prompt"] = False
        begin = time.monotonic()
        result = post(client, "/v1/chat/completions", payload)
        elapsed = time.monotonic() - begin
        timings = result.get("timings", {})
        checks = []
        tool_schemas = []
        for name in dict.fromkeys(case[0] for case in CASES):
            example = next(case[1] for case in CASES if case[0] == name)
            tool_schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": f"Use {name} to perform the requested operation.",
                        "parameters": {
                            "type": "object",
                            "properties": {key: {"type": "string"} for key in example},
                            "required": list(example),
                        },
                    },
                }
            )
        for name, expected, instruction in CASES:
            try:
                response = post(
                    client,
                    "/v1/chat/completions",
                    {
                        "model": config.server.model_alias,
                        "messages": [{"role": "user", "content": instruction}],
                        "tools": tool_schemas,
                        "tool_choice": "auto",
                        "max_tokens": 256,
                        "temperature": 0,
                        "chat_template_kwargs": {"enable_thinking": False},
                    },
                )
                calls = response["choices"][0]["message"].get("tool_calls") or []
                passed = len(calls) == 1 and calls[0]["function"]["name"] == name
                if passed:
                    args = json.loads(calls[0]["function"]["arguments"])
                    passed = isinstance(args, dict) and all(
                        args.get(k) == v for k, v in expected.items()
                    )
                checks.append({"tool": name, "instruction": instruction, "passed": bool(passed)})
            except (httpx.HTTPError, KeyError, TypeError, ValueError):
                checks.append(
                    {
                        "tool": name,
                        "instruction": instruction,
                        "passed": False,
                        "error": "invalid response or transport failure",
                    }
                )
    report = {
        "time": datetime.now(UTC).isoformat(),
        "engine": config.server.engine,
        # Strata のモデルは Strata 側の設定で決まるため、radiant の model_path は記録しない。
        "model_path": None if strata else str(config.server.model_path),
        "backend": None if strata else config.server.backend,
        "prompt_tokens_corpus_estimated": strata,
        "ctx_size_per_slot": config.server.ctx_size,
        "parallel": config.server.parallel,
        "n_cpu_moe": config.server.n_cpu_moe,
        "prompt_tokens_requested": prompt_tokens,
        "prompt_tokens_corpus": actual,
        "elapsed_secs": elapsed,
        "usage": result.get("usage", {}),
        "timings": timings,
        "prefill_tokens_per_sec": timings.get("prompt_per_second"),
        "generation_tokens_per_sec": timings.get("predicted_per_second"),
        "tool_success_rate": sum(c["passed"] for c in checks) / len(checks),
        "cases": checks,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
