import json
import re
from datetime import UTC, datetime
from pathlib import Path

SECRET = re.compile(
    r"(?i)(?:Bearer\s+\S+|(?:sk-|ghp_|github_pat_)[\w-]+|"
    r"AKIA[A-Z0-9]{16}|(?:token|password|secret|api[_-]?key)[\"']?\s*[:=]\s*"
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s"',}]+))"""
)
SECRET_KEY = re.compile(r"(?:password|secret|token|api[_-]?key)$", re.I)


def redact(value: str) -> str:
    return SECRET.sub("[REDACTED]", value)


def redact_input(value):
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if SECRET_KEY.search(key) else redact_input(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_input(item) for item in value]
    return redact(value) if isinstance(value, str) else value


def record(path: Path, session: str, tool: str, rule: str, args: dict, severity: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    item = {
        "time": datetime.now(UTC).isoformat(),
        "session_key": session,
        "tool": tool,
        "rule_id": rule,
        "severity": severity,
        "input_summary": json.dumps(redact_input(args), ensure_ascii=False)[:200],
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(item, ensure_ascii=False) + "\n")
