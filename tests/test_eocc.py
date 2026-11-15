import copy
import json
import time

import pytest

from radiant.eocc.compactor import Compactor, boundary, replace_history, session_key
from radiant.eocc.store import Store, digest


def history(turns=10):
    return [
        message
        for i in range(turns)
        for message in [
            {"role": "user", "content": f"Task {i} " + "x" * 1500},
            {"role": "assistant", "content": "done " + "y" * 1500},
        ]
    ]


class Stub:
    def __init__(self):
        import asyncio

        self.semaphore = asyncio.Semaphore(1)
        self.requests = []

    async def complete(self, body):
        self.requests.append(body)
        return {"choices": [{"message": {"content": "Goal: continue. Facts: file a.py exists."}}]}


def test_boundary_preserves_tool_pairs():
    messages = [
        {"role": "user", "content": "task"},
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "a", "name": "Read", "input": {}}],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "x"}]},
        {"role": "assistant", "content": "done"},
        *history(3),
    ]
    cut = boundary(messages, 2)
    assert cut is not None and cut >= 3
    assert not any(
        b["type"] == "tool_result"
        for b in (messages[cut]["content"] if isinstance(messages[cut]["content"], list) else [])
    )


async def test_cache_reuse_mismatch_and_recompact(config):
    config.eocc.compact_threshold = 5000
    config.eocc.keep_recent_turns = 2
    upstream = Stub()
    compactor = Compactor(config, upstream)
    body = {"model": "x", "max_tokens": 64, "system": "code", "messages": history()}
    first = await compactor.compact(body)
    assert first.status == "new"
    assert len(first.body["messages"]) < len(body["messages"])
    assert first.body["messages"][0] == body["messages"][0]
    assert "tools" not in upstream.requests[0]
    assert upstream.requests[0]["temperature"] == 0.2
    assert (await compactor.compact(body)).status == "hit"
    assert len(upstream.requests) == 1
    # ターンを多数追加すると、以前の要約を使った増分圧縮が行われること。
    extended = {**body, "messages": body["messages"] + history(8)}
    assert (await compactor.compact(extended)).status == "new"
    assert "Goal: continue" in upstream.requests[-1]["messages"][-1]["content"]
    changed = copy.deepcopy(extended)
    changed["messages"][2]["content"] += "edited"
    assert (await compactor.compact(changed)).status == "new"
    assert "Goal: continue" not in upstream.requests[-1]["messages"][-1]["content"]


async def test_summary_failure_preserves_original(config):
    config.eocc.compact_threshold = 1
    upstream = Stub()

    async def fail(body):
        raise ValueError("fail")

    upstream.complete = fail
    body = {"max_tokens": 64, "messages": history()}
    result = await Compactor(config, upstream).compact(body)
    assert result.body == body and result.status == "none"


def test_store_expiry_corruption_and_prefix(tmp_path):
    store = Store(tmp_path, ttl_hours=1)
    key = digest("session")
    messages = history(2)
    store.save(key, 2, messages, "summary")
    assert store.load(key)["prefix_hash"] == digest(messages[:2])
    entry = store.load(key)
    entry["created_at"] = time.time() - 7200
    store.path(key).write_text(json.dumps(entry), encoding="utf-8")
    assert store.load(key) is None
    store.path(key).write_text("{bad", encoding="utf-8")
    assert store.load(key) is None
    assert session_key({"system": "a", "messages": messages}) != session_key(
        {"system": "b", "messages": messages}
    )


def autonomous_history(rounds=20, parallel=2):
    messages = [{"role": "user", "content": "Implement the feature"}]
    for i in range(rounds):
        calls = [
            {
                "type": "tool_use",
                "id": f"call_{i}_{j}",
                "name": "Read",
                "input": {"file_path": f"file_{i}_{j}.py"},
            }
            for j in range(parallel)
        ]
        messages += [
            {"role": "assistant", "content": calls},
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": call["id"], "content": "x" * 1500}
                    for call in calls
                ],
            },
        ]
    return messages


@pytest.mark.parametrize("parallel", [1, 2])
async def test_autonomous_tool_rounds_compact_without_splitting_pairs(config, parallel):
    config.eocc.compact_threshold = 5000
    config.eocc.keep_recent_turns = 4
    upstream = Stub()
    compactor = Compactor(config, upstream)
    body = {"max_tokens": 64, "messages": autonomous_history(parallel=parallel)}
    original = copy.deepcopy(body)
    result = await compactor.compact(body)
    assert result.status == "new"
    assert len(upstream.requests) == 1
    assert len(result.body["messages"]) < len(body["messages"])
    assert result.body["messages"][0] == body["messages"][0]
    pending = set()
    kept = set()
    for message in result.body["messages"]:
        for block in message["content"] if isinstance(message["content"], list) else []:
            if block["type"] == "tool_use":
                pending.add(block["id"])
                kept.add(block["id"])
            elif block["type"] == "tool_result":
                assert block["tool_use_id"] in pending
                pending.remove(block["tool_use_id"])
    assert not pending
    assert {f"call_{i}_{j}" for i in range(16, 20) for j in range(parallel)} <= kept
    assert body == original
    assert (await compactor.compact(body)).status == "hit"
    assert len(upstream.requests) == 1


@pytest.mark.parametrize("failure", ["exception", "empty"])
async def test_recompaction_failure_keeps_valid_cached_history(config, failure):
    config.eocc.compact_threshold = 5000
    config.eocc.keep_recent_turns = 2
    upstream = Stub()
    compactor = Compactor(config, upstream)
    body = {"max_tokens": 64, "messages": history()}
    assert (await compactor.compact(body)).status == "new"
    key = session_key(body)
    cached = compactor.store.load(key)
    cache_before = compactor.store.path(key).read_bytes()
    extended = {**body, "messages": body["messages"] + history(8)}
    attempts = []

    async def fail(request):
        attempts.append(request)
        if failure == "exception":
            raise RuntimeError("summary failed")
        return {"choices": [{"message": {"content": ""}}]}

    upstream.complete = fail
    result = await compactor.compact(extended)
    assert len(attempts) == 1
    assert result.status == "hit"
    assert result.body["messages"] == replace_history(extended["messages"], cached)
    assert compactor.store.path(key).read_bytes() == cache_before
    changed = copy.deepcopy(extended)
    changed["messages"][2]["content"] += "history changed"
    invalidated = await compactor.compact(changed)
    assert invalidated.status == "none"
    assert invalidated.body == changed


async def test_summary_omits_images_documents_and_thinking_including_tool_results(config):
    config.eocc.compact_threshold = 5000
    config.eocc.keep_recent_turns = 2
    body = {"max_tokens": 64, "messages": history()}
    image_data = "IMAGE_BASE64_SENTINEL" * 40000
    document_data = "DOCUMENT_BASE64_SENTINEL" * 40000
    hidden_thinking = "PRIVATE_THINKING_SENTINEL"
    image = {"type": "image", "source": {"type": "base64", "data": image_data}}
    document = {"type": "document", "source": {"type": "base64", "data": document_data}}
    body["messages"][2]["content"] = [
        {"type": "text", "text": "Screenshot attached"},
        image,
        document,
    ]
    body["messages"][3]["content"] = [
        {"type": "thinking", "thinking": hidden_thinking},
        {"type": "text", "text": "Inspecting the screenshot"},
        {"type": "tool_use", "id": "read_image", "name": "Read", "input": {"file_path": "x"}},
    ]
    body["messages"][4]["content"] = [
        {
            "type": "tool_result",
            "tool_use_id": "read_image",
            "content": [{"type": "text", "text": "Tool result retained"}, image, document],
        }
    ]
    original = copy.deepcopy(body)
    upstream = Stub()
    result = await Compactor(config, upstream).compact(body)
    assert result.status == "new"
    summary_input = upstream.requests[0]["messages"][1]["content"]
    assert "IMAGE_BASE64_SENTINEL" not in summary_input
    assert "DOCUMENT_BASE64_SENTINEL" not in summary_input
    assert hidden_thinking not in summary_input
    assert summary_input.count("[image omitted]") == 4
    assert "Screenshot attached" in summary_input and "Tool result retained" in summary_input
    assert body == original
