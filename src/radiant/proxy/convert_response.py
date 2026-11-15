import json
from uuid import uuid4

from radiant.guard.engine import Guard
from radiant.proxy.tokens import estimate_tokens
from radiant.proxy.toolcall_fallback import FallbackParser


def identifier(prefix: str) -> str:
    return prefix + uuid4().hex


def finalize_calls(raw_calls: list[dict], guard: Guard, session: str = ""):
    calls = []
    ids = {}
    try:
        for raw in raw_calls:
            func = raw["function"]
            args = json.loads(func.get("arguments") or "{}")
            if (
                not isinstance(args, dict)
                or not isinstance(func.get("name"), str)
                or not func["name"]
            ):
                raise ValueError("tool name or arguments is invalid")
            upstream_id = raw.get("id") or identifier("call_")
            calls.append(
                {
                    "type": "tool_use",
                    "id": ids.setdefault(upstream_id, identifier("toolu_")),
                    "name": func["name"],
                    "input": args,
                }
            )
    except (ValueError, TypeError, KeyError):
        return [], ["ツール呼び出しの JSON が不正だったため実行を中止しました。"], False
    verdict = guard.check(calls, session)
    if verdict.blocked:
        return (
            [],
            [
                f"🛑 {warning} により次のステップをブロックしました。別の方法を検討してください。"
                for warning in verdict.warnings
            ],
            True,
        )
    return calls, list(verdict.warnings), False


def stop_reason(finish: str | None, calls: list, stopped: str | None = None):
    if calls:
        return "tool_use"
    if stopped:
        return "stop_sequence"
    return "max_tokens" if finish == "length" else "end_turn"


def convert_response(
    data: dict,
    config,
    guard: Guard,
    input_tokens: int = 0,
    session: str = "",
    stops: list[str] | None = None,
    tools: list[dict] | None = None,
) -> dict:
    choice = data["choices"][0]
    message = choice["message"]
    text = message.get("content") or ""
    raw = message.get("tool_calls") or []
    invalid = False
    if config.proxy.toolcall_fallback and not raw:
        parser = FallbackParser(tools)
        text = parser.feed(text) + parser.finish()
        raw = [
            {"function": {"name": c["name"], "arguments": json.dumps(c["input"])}}
            for c in parser.calls
        ]
        invalid = parser.invalid
    calls, warnings, blocked = finalize_calls(raw, guard, session)
    if invalid:
        calls = []
        warnings.append("ツール呼び出しの JSON が不正だったため実行を中止しました。")
    content = [{"type": "text", "text": text}] if text else []
    content += [{"type": "text", "text": warning} for warning in warnings]
    content += calls
    usage = data.get("usage") or {}
    stopped = (
        choice.get("stop_sequence")
        or data.get("stop_sequence")
        or data.get("__verbose", {}).get("stopping_word")
    )
    if stopped not in (stops or []):
        stopped = None
    reason = stop_reason(choice.get("finish_reason"), calls, stopped)
    if warnings and not calls:
        reason = "end_turn"
        stopped = None
    return {
        "id": identifier("msg_"),
        "type": "message",
        "role": "assistant",
        "model": config.server.model_alias,
        "content": content,
        "stop_reason": reason,
        "stop_sequence": stopped,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", input_tokens),
            "output_tokens": usage.get(
                "completion_tokens", estimate_tokens(content, config.eocc.chars_per_token)
            ),
        },
    }
