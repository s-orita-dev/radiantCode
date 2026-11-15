"""OpenAI のチャンクを Anthropic のイベントへ変換する、純粋・同期的な状態機械。"""

import json

from radiant.guard.engine import Guard
from radiant.proxy.convert_response import finalize_calls, identifier, stop_reason
from radiant.proxy.tokens import estimate_tokens
from radiant.proxy.toolcall_fallback import MAX_CALL_CHARS, FallbackParser


def event(kind: str, **values) -> dict:
    return {"type": kind, **values}


def encode_sse(value: dict) -> bytes:
    return (
        f"event: {value['type']}\ndata: " + json.dumps(value, ensure_ascii=False) + "\n\n"
    ).encode("utf-8")


class StreamConverter:
    def __init__(
        self,
        model: str,
        guard: Guard,
        input_tokens: int = 0,
        fallback: bool = True,
        session: str = "",
        chars_per_token: float = 3,
        stops: list[str] | None = None,
        tools: list[dict] | None = None,
    ):
        self.model = model
        self.guard = guard
        self.session = session
        self.input_tokens = input_tokens
        self.chars_per_token = chars_per_token
        self.id = identifier("msg_")
        self.parser = FallbackParser(tools) if fallback else None
        self.raw_calls: dict[int, dict] = {}
        self.index = 0
        self.text_open = False
        # 出力トークン推定用。文字種で係数が変わるため文字数ではなく本文そのものを保持する。
        self.text_parts: list[str] = []
        self.finish_reason = None
        self.stopped = None
        self.stops = stops or []
        self.usage = {}
        self.finished = False
        self.tool_count = 0
        self.blocked = False
        self.first_token = False

    def start(self) -> list[dict]:
        return [
            event(
                "message_start",
                message={
                    "id": self.id,
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": self.model,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": self.input_tokens, "output_tokens": 0},
                },
            )
        ]

    def _text(self, text: str) -> list[dict]:
        if not text:
            return []
        result = []
        if not self.text_open:
            result.append(
                event(
                    "content_block_start",
                    index=self.index,
                    content_block={"type": "text", "text": ""},
                )
            )
            self.text_open = True
        result.append(
            event(
                "content_block_delta", index=self.index, delta={"type": "text_delta", "text": text}
            )
        )
        self.text_parts.append(text)
        return result

    def _close_text(self) -> list[dict]:
        if not self.text_open:
            return []
        result = [event("content_block_stop", index=self.index)]
        self.index += 1
        self.text_open = False
        return result

    def feed(self, chunk: dict) -> list[dict]:
        if self.finished:
            raise ValueError("stream already finalized")
        if "error" in chunk:
            raise ValueError("upstream returned a stream error")
        stopped = chunk.get("stop_sequence") or chunk.get("__verbose", {}).get("stopping_word")
        if stopped in self.stops:
            self.stopped = stopped
        if chunk.get("usage"):
            self.usage.update(chunk["usage"])
        choices = chunk.get("choices") or []
        if not choices:
            return []
        choice = choices[0]
        delta = choice.get("delta") or {}
        output = []
        if delta.get("tool_calls") and self.parser:
            # ネイティブのツール呼び出しは、本文からの暫定的なフォールバック抽出より優先する。
            # 未完了のタグは本文として戻してから続きを処理する。
            output += self._text(self.parser.finish(literal=True))
            self.parser = None
        text = delta.get("content") or ""
        if text:
            self.first_token = True
            output += self._text(self.parser.feed(text) if self.parser else text)
        if delta.get("tool_calls"):
            self.first_token = True
            output += self._close_text()
            for part in delta["tool_calls"]:
                index = part["index"]
                if not isinstance(index, int) or index < 0 or index > 1024:
                    raise ValueError("invalid tool index")
                target = self.raw_calls.setdefault(
                    index, {"id": "", "function": {"name": "", "arguments": ""}}
                )
                target["id"] += part.get("id") or ""
                func = part.get("function") or {}
                for key in ("name", "arguments"):
                    target["function"][key] += func.get(key) or ""
                    if len(target["function"][key]) > MAX_CALL_CHARS:
                        raise ValueError("tool call exceeds buffer limit")
        if choice.get("finish_reason"):
            self.finish_reason = choice["finish_reason"]
        stopped = choice.get("stop_sequence") or chunk.get("stop_sequence")
        if stopped in self.stops:
            self.stopped = stopped
        return output

    def finish(self) -> list[dict]:
        if self.finished:
            return []
        self.finished = True
        output = []
        if self.parser:
            output += self._text(self.parser.finish())
        output += self._close_text()
        raw = [self.raw_calls[i] for i in sorted(self.raw_calls)]
        if not raw and self.parser:
            raw = [
                {"function": {"name": c["name"], "arguments": json.dumps(c["input"])}}
                for c in self.parser.calls
            ]
        calls, warnings, self.blocked = finalize_calls(raw, self.guard, self.session)
        if self.parser and self.parser.invalid:
            calls = []
            warnings.append("ツール呼び出しの JSON が不正だったため実行を中止しました。")
        for warning in warnings:
            output += self._text(warning)
            output += self._close_text()
        for call in calls:
            output.append(
                event("content_block_start", index=self.index, content_block={**call, "input": {}})
            )
            output.append(
                event(
                    "content_block_delta",
                    index=self.index,
                    delta={
                        "type": "input_json_delta",
                        "partial_json": json.dumps(call["input"], ensure_ascii=False),
                    },
                )
            )
            output.append(event("content_block_stop", index=self.index))
            self.index += 1
        self.tool_count = len(calls)
        reason = stop_reason(self.finish_reason, calls, self.stopped)
        if warnings and not calls:
            reason = "end_turn"
            self.stopped = None
        self.usage.setdefault("prompt_tokens", self.input_tokens)
        self.usage.setdefault(
            "completion_tokens",
            estimate_tokens(
                "".join(self.text_parts) + json.dumps(raw, ensure_ascii=False),
                self.chars_per_token,
            ),
        )
        output.append(
            event(
                "message_delta",
                delta={"stop_reason": reason, "stop_sequence": self.stopped},
                usage={
                    "input_tokens": self.usage["prompt_tokens"],
                    "output_tokens": self.usage["completion_tokens"],
                },
            )
        )
        output.append(event("message_stop"))
        return output
