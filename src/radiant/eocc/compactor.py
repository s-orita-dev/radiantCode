import asyncio
import copy
import logging
from dataclasses import dataclass

from radiant.eocc.prompts import PROMPTS
from radiant.eocc.store import Store, canonical, digest
from radiant.proxy.convert_request import convert_request, text_content
from radiant.proxy.tokens import count_tokens

log = logging.getLogger(__name__)


def blocks(message: dict) -> list[dict]:
    content = message["content"]
    return content if isinstance(content, list) else []


def session_key(body: dict) -> str:
    first = next((m for m in body["messages"] if m["role"] == "user"), {})
    return digest([text_content(body.get("system", "")), first])


def boundary(messages: list[dict], keep: int) -> int | None:
    # 自律タスク中はツール結果も新しいモデルのラウンドを始める。
    # 下の安全な境界の探索で、対応する tool_use も一緒に残す。
    starts = [i for i, message in enumerate(messages) if message["role"] == "user"]
    if len(starts) <= keep:
        return None
    limit = starts[-keep]
    pending = set()
    safe = []
    for i, message in enumerate(messages[:limit]):
        for block in blocks(message):
            if block.get("type") == "tool_use":
                pending.add(block["id"])
            if block.get("type") == "tool_result":
                pending.discard(block["tool_use_id"])
        cut = i + 1
        # ツール結果を含むメッセージ(本文との混在を含む)は、対応する tool_use と一緒に残す。
        if (
            cut > 1
            and not pending
            and not any(b.get("type") == "tool_result" for b in blocks(messages[cut]))
        ):
            safe.append(cut)
    return safe[-1] if safe else None


def replace_history(messages: list, cached: dict) -> list:
    first = copy.deepcopy(next(m for m in messages if m["role"] == "user"))
    summary = {
        "role": "user",
        "content": "<resume_summary>\n"
        + cached["summary"]
        + "\n</resume_summary>\n上記の要約に基づいて作業を続けてください。",
    }
    suffix = copy.deepcopy(messages[cached["covered_until"] :])
    if suffix and suffix[0]["role"] == "user":
        suffix[0]["content"] = [{"type": "text", "text": summary["content"]}] + (
            [{"type": "text", "text": suffix[0]["content"]}]
            if isinstance(suffix[0]["content"], str)
            else suffix[0]["content"]
        )
        return [first, {"role": "assistant", "content": "了解しました。"}, *suffix]
    return [first, {"role": "assistant", "content": "了解しました。"}, summary, *suffix]


@dataclass
class Compacted:
    body: dict
    status: str = "none"


class Compactor:
    def __init__(self, config, upstream):
        self.config = config
        self.upstream = upstream
        self.store = Store(config.state_dir / "eocc", config.eocc.ttl_hours)
        # 固定数のロックを使い分け、放棄されたセッションごとにロックが溜まり続けるのを防ぐ。
        self.locks = [asyncio.Lock() for _ in range(64)]

    async def compact(self, body: dict) -> Compacted:
        if not self.config.eocc.compact_threshold:
            return Compacted(body)
        key = session_key(body)
        async with self.locks[int(key[:4], 16) % len(self.locks)]:
            fallback = Compacted(body)
            try:
                cached = self.store.load(key)
                original = body["messages"]
                if cached and (
                    cached["covered_until"] > len(original)
                    or digest(original[: cached["covered_until"]]) != cached["prefix_hash"]
                ):
                    cached = None
                if cached:
                    fallback = Compacted(
                        {**body, "messages": replace_history(original, cached)}, "hit"
                    )
                return await self._compact(body, key, cached, fallback)
            except Exception:
                log.warning("EoCC failed; retaining last usable history", exc_info=True)
                return fallback

    async def _compact(
        self, body: dict, key: str, cached: dict | None, fallback: Compacted
    ) -> Compacted:
        original = body["messages"]
        current = fallback.body
        status = fallback.status
        if await count_tokens(current, self.config, self.upstream) <= (
            self.config.eocc.compact_threshold
        ):
            return Compacted(current, status)
        cut = boundary(original, self.config.eocc.keep_recent_turns)
        if cut is None or (cached and cut <= cached["covered_until"]):
            log.warning("No safe EoCC boundary; retaining recent turns")
            return Compacted(current, status)
        to_summarize = original[1:cut]
        if cached:
            to_summarize = [
                {"role": "user", "content": cached["summary"]},
                *original[cached["covered_until"] : cut],
            ]
        # 通常の生成と同じブロック除外(tool_result 内の画像・文書や thinking ブロックの
        # 破棄を含む)を適用する。
        summary_messages = convert_request(
            {"messages": to_summarize, "max_tokens": 1}, self.config
        )["messages"]
        request = {
            "model": self.config.server.model_alias,
            "messages": [
                {"role": "system", "content": PROMPTS[self.config.eocc.summary_language]},
                {"role": "user", "content": canonical(summary_messages)},
            ],
            "max_tokens": self.config.eocc.summary_max_tokens,
            "temperature": 0.2,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        async with self.upstream.semaphore:
            response = await self.upstream.complete(request)
        summary = response["choices"][0]["message"].get("content")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("Empty EoCC summary")
        replacement = {"covered_until": cut, "summary": summary}
        result = {**body, "messages": replace_history(original, replacement)}
        if await count_tokens(result, self.config, self.upstream) >= await count_tokens(
            current, self.config, self.upstream
        ):
            log.warning("EoCC did not reduce the context; retaining history")
            return Compacted(current, status)
        self.store.save(key, cut, original, summary)
        return Compacted(result, "new")
