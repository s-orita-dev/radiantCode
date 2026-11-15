import json

import pytest

from radiant.guard.engine import Guard
from radiant.proxy.stream import StreamConverter, encode_sse
from radiant.proxy.toolcall_fallback import FallbackParser


def chunk(content=None, calls=None, finish=None):
    delta = {}
    if content is not None:
        delta["content"] = content
    if calls is not None:
        delta["tool_calls"] = calls
    return {"choices": [{"delta": delta, "finish_reason": finish}]}


def call(index, name=None, args=None):
    return {"index": index, "function": {"name": name, "arguments": args}}


def test_text_event_sequence(config):
    state = StreamConverter("radiant-local", Guard(config.guard), 12)
    events = state.start() + state.feed(chunk("Hello")) + state.feed(chunk(" world", finish="stop"))
    events += state.feed({"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 2}})
    events += state.finish()
    assert [e["type"] for e in events] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    assert events[-2]["usage"]["output_tokens"] == 2
    assert events[-2]["delta"]["stop_reason"] == "end_turn"
    assert state.finish() == []
    assert b"event: message_stop\n" in encode_sse(events[-1])


def test_parallel_tools_buffered_until_finish(config):
    state = StreamConverter("local", Guard(config.guard))
    events = state.start() + state.feed(chunk("Reading"))
    events += state.feed(chunk(calls=[call(0, "Read", '{"file_'), call(1, "Bash", '{"command":')]))
    events += state.feed(
        chunk(
            calls=[call(1, args='"git status"}'), call(0, args='path":"a.py"}')],
            finish="tool_calls",
        )
    )
    assert not any(e.get("content_block", {}).get("type") == "tool_use" for e in events)
    events += state.finish()
    tools = [e for e in events if e.get("content_block", {}).get("type") == "tool_use"]
    assert [t["content_block"]["name"] for t in tools] == ["Read", "Bash"]
    assert [t["index"] for t in tools] == [1, 2]
    assert events[-2]["delta"]["stop_reason"] == "tool_use"


@pytest.mark.parametrize("args", ["{bad}", "[]", '"string"'])
def test_malformed_tool_never_sent(config, args):
    state = StreamConverter("local", Guard(config.guard))
    state.feed(chunk(calls=[call(0, "Bash", args)], finish="tool_calls"))
    events = state.finish()
    assert not any(e.get("content_block", {}).get("type") == "tool_use" for e in events)
    assert "JSON" in json.dumps(events, ensure_ascii=False)
    assert events[-2]["delta"]["stop_reason"] == "end_turn"


def test_guard_discards_whole_stream_batch(config):
    state = StreamConverter("local", Guard(config.guard))
    state.feed(
        chunk(
            calls=[
                call(0, "Read", '{"file_path":"a.py"}'),
                call(1, "Bash", '{"command":"rm -rf /"}'),
            ],
            finish="tool_calls",
        )
    )
    events = state.finish()
    assert state.blocked
    assert state.tool_count == 0
    assert events[-2]["delta"]["stop_reason"] == "end_turn"


@pytest.mark.parametrize("split", range(1, 12))
def test_fallback_all_tag_splits(config, split):
    text = 'Before <tool_call>{"name":"Read","arguments":{"file_path":"a.py"}}</tool_call> after'
    state = StreamConverter("local", Guard(config.guard))
    events = state.start()
    for i in range(0, len(text), split):
        events += state.feed(chunk(text[i : i + split]))
    events += state.feed(chunk(finish="stop")) + state.finish()
    assert state.tool_count == 1
    emitted = "".join(e.get("delta", {}).get("text", "") for e in events)
    assert emitted == "Before  after"


def test_fallback_unclosed_and_disabled(config):
    parser = FallbackParser()
    assert parser.feed("hello <tool_call>{") == "hello "
    assert parser.finish() == ""
    assert parser.invalid
    state = StreamConverter("local", Guard(config.guard), fallback=False)
    events = state.feed(chunk("<tool_call>")) + state.finish()
    assert any(e.get("delta", {}).get("text") == "<tool_call>" for e in events)


def test_length_and_stop_sequence(config):
    state = StreamConverter("local", Guard(config.guard), stops=["DONE"])
    state.feed({**chunk("Hello", finish="stop"), "stop_sequence": "DONE"})
    assert state.finish()[-2]["delta"] == {"stop_reason": "stop_sequence", "stop_sequence": "DONE"}
    state = StreamConverter("local", Guard(config.guard))
    state.feed(chunk("Hello", finish="length"))
    assert state.finish()[-2]["delta"]["stop_reason"] == "max_tokens"


@pytest.mark.parametrize(
    "preamble",
    [
        "The parser handles <tool_call> markers.",
        "A malformed example: <tool_call>{bad}</tool_call>",
        '<tool_call>{"name":"Write","arguments":{"file_path":"unused"}}</tool_call>',
    ],
)
@pytest.mark.parametrize("same_chunk", [False, True])
def test_native_calls_override_tentative_fallback(config, preamble, same_chunk):
    state = StreamConverter("local", Guard(config.guard))
    native = [call(0, "Read", '{"file_path":"a.py"}')]
    events = state.start()
    if same_chunk:
        events += state.feed(chunk(preamble, calls=native))
    else:
        events += state.feed(chunk(preamble))
        events += state.feed(chunk(calls=native))
    # ネイティブの呼び出しが来た後は、以降の本文中のタグも本文のまま残すこと。
    tail = " Later text mentions <tool_call> too."
    events += state.feed(chunk(tail, finish="tool_calls"))
    events += state.finish()
    tools = [
        e["content_block"] for e in events if e.get("content_block", {}).get("type") == "tool_use"
    ]
    assert [tool["name"] for tool in tools] == ["Read"]
    assert tools[0]["id"].startswith("toolu_")
    assert events[-2]["delta"]["stop_reason"] == "tool_use"
    emitted = "".join(e.get("delta", {}).get("text", "") for e in events)
    assert tail in emitted and "JSON" not in emitted
    if "</tool_call>" not in preamble or same_chunk:
        assert emitted == preamble + tail


def test_native_calls_still_pass_guard_after_fallback_failure(config):
    state = StreamConverter("local", Guard(config.guard))
    state.feed(chunk("An example <tool_call> marker"))
    state.feed(chunk(calls=[call(0, "Bash", '{"command":"rm -rf /"}')], finish="tool_calls"))
    events = state.finish()
    assert state.blocked and state.tool_count == 0
    assert events[-2]["delta"]["stop_reason"] == "end_turn"


@pytest.mark.parametrize("split", [1, 2, 3, 5, 11, 64, 10000])
def test_fallback_ignores_closing_tags_inside_json_strings(config, split):
    content = 'literal </tool_call> then "quoted </tool_call>" and \\ paths <tool_call>'
    args = {"file_path": "demo.txt", "content": content}
    text = (
        "Before <tool_call>"
        + json.dumps({"name": "Write", "arguments": args})
        + "</tool_call> after"
    )
    state = StreamConverter("local", Guard(config.guard))
    events = state.start()
    for i in range(0, len(text), split):
        events += state.feed(chunk(text[i : i + split]))
    events += state.feed(chunk(finish="stop")) + state.finish()
    inputs = [
        json.loads(e["delta"]["partial_json"])
        for e in events
        if e.get("delta", {}).get("type") == "input_json_delta"
    ]
    assert inputs == [args]
    assert events[-2]["delta"]["stop_reason"] == "tool_use"
    assert "".join(e.get("delta", {}).get("text", "") for e in events) == "Before  after"


def test_fallback_string_state_resets_between_calls():
    expected = [
        {"name": "Write", "input": {"content": "</tool_call>"}},
        {"name": "Read", "input": {"file_path": "a.py"}},
    ]
    text = "".join(
        "<tool_call>"
        + json.dumps({"name": call["name"], "arguments": call["input"]})
        + "</tool_call>"
        for call in expected
    )
    parser = FallbackParser()
    assert "".join(parser.feed(char) for char in text) + parser.finish() == ""
    assert parser.calls == expected and not parser.invalid


TOOLS = [
    {
        "name": "Write",
        "input_schema": {
            "type": "object",
            "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}},
        },
    },
    {
        "name": "Read",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "limit": {"type": "integer"},
                "offset": {"type": ["integer", "null"]},
            },
        },
    },
    {
        "name": "Edit",
        "input_schema": {
            "type": "object",
            "properties": {"replace_all": {"type": "boolean"}, "old_string": {"type": "string"}},
        },
    },
]

# 実機の Qwen3-Coder が開始タグ <tool_call> を省いて出力した実例
BARE_WRITE = (
    "<function=Write>\n<parameter=file_path>\nresult.txt\n</parameter>\n"
    "<parameter=content>\n42\n</parameter>\n</function>\n</tool_call>"
)


def feed_all(parser, text, split):
    out = "".join(parser.feed(text[i : i + split]) for i in range(0, len(text), split))
    return out + parser.finish()


@pytest.mark.parametrize("split", [1, 2, 3, 7, 13, 10000])
def test_fallback_bare_function_without_open_tag(split):
    parser = FallbackParser(TOOLS)
    assert feed_all(parser, BARE_WRITE, split) == ""
    # スキーマが string なので "42" を数値に変換してはいけない
    assert parser.calls == [
        {"name": "Write", "input": {"file_path": "result.txt", "content": "42"}}
    ]
    assert not parser.invalid


@pytest.mark.parametrize("split", [1, 5, 10000])
def test_fallback_xml_inside_tool_call_tag(split):
    text = (
        'Reading.\n<tool_call>\n<function=Read>\n<parameter=file_path>\nsay "hi".py\n'
        "</parameter>\n<parameter=limit>\n20\n</parameter>\n<parameter=offset>\nnull\n"
        "</parameter>\n</function>\n</tool_call> done"
    )
    parser = FallbackParser(TOOLS)
    assert feed_all(parser, text, split) == "Reading.\n done"
    assert parser.calls == [
        {"name": "Read", "input": {"file_path": 'say "hi".py', "limit": 20, "offset": None}}
    ]
    assert not parser.invalid


def test_fallback_bare_function_without_trailing_close_tag():
    text = "<function=Edit>\n<parameter=replace_all>\ntrue\n</parameter>\n</function>"
    parser = FallbackParser(TOOLS)
    assert feed_all(parser, text, 4) == ""
    assert parser.calls == [{"name": "Edit", "input": {"replace_all": True}}]


def test_fallback_xml_keeps_multiline_values_and_inner_function_text():
    content = "line1\n</function> literal\n\nline4"
    text = (
        "<function=Write>\n<parameter=file_path>\na.txt\n</parameter>\n"
        f"<parameter=content>\n{content}\n</parameter>\n</function>"
    )
    parser = FallbackParser(TOOLS)
    assert feed_all(parser, text, 3) == ""
    assert parser.calls[0]["input"]["content"] == content


def test_fallback_xml_keeps_string_when_type_mismatch_or_unknown_tool():
    text = (
        "<function=Read>\n<parameter=limit>\nmany\n</parameter>\n</function>\n"
        "<function=Unknown>\n<parameter=n>\n5\n</parameter>\n</function>"
    )
    parser = FallbackParser(TOOLS)
    # 呼び出し間の改行は本文として残る(既存の <tool_call> 形式と同じ挙動)
    assert feed_all(parser, text, 6) == "\n"
    assert parser.calls == [
        {"name": "Read", "input": {"limit": "many"}},
        {"name": "Unknown", "input": {"n": "5"}},
    ]


@pytest.mark.parametrize(
    "text",
    [
        # 行頭ではない
        "Use the <function=Write> syntax.</function>",
        # コードブロック内の例示
        "Example:\n```\n<function=Write>\n<parameter=file_path>\na\n</parameter>\n</function>\n```\n",
        # 閉じタグがないまま終わった
        "<function=Write>\n<parameter=file_path>\na\n</parameter>\n",
        # 構造が壊れている
        "<function=Write>\nnot a parameter\n</parameter>\n</function>",
    ],
)
@pytest.mark.parametrize("split", [1, 4, 10000])
def test_fallback_bare_function_false_positives_stay_text(text, split):
    parser = FallbackParser(TOOLS)
    assert feed_all(parser, text, split) == text
    assert parser.calls == [] and not parser.invalid


def test_fallback_malformed_xml_inside_tool_call_is_invalid():
    parser = FallbackParser(TOOLS)
    assert feed_all(parser, "<tool_call>\n<function=Write>\ngarbage\n</tool_call>", 3) == ""
    assert parser.invalid


def test_stream_bare_function_becomes_tool_use(config):
    state = StreamConverter("local", Guard(config.guard), tools=TOOLS)
    events = state.start()
    for i in range(0, len(BARE_WRITE), 5):
        events += state.feed(chunk(BARE_WRITE[i : i + 5]))
    events += state.feed(chunk(finish="stop")) + state.finish()
    inputs = [
        json.loads(e["delta"]["partial_json"])
        for e in events
        if e.get("delta", {}).get("type") == "input_json_delta"
    ]
    assert inputs == [{"file_path": "result.txt", "content": "42"}]
    assert events[-2]["delta"]["stop_reason"] == "tool_use"
    assert "".join(e.get("delta", {}).get("text", "") for e in events) == ""


def test_native_calls_restore_pending_bare_function_as_text(config):
    state = StreamConverter("local", Guard(config.guard), tools=TOOLS)
    partial = "<function=Write>\n<parameter=file_path>\n"
    events = state.start() + state.feed(chunk(partial))
    events += state.feed(
        chunk(calls=[call(0, "Read", '{"file_path":"a.py"}')], finish="tool_calls")
    )
    events += state.finish()
    assert "".join(e.get("delta", {}).get("text", "") for e in events) == partial
    assert state.tool_count == 1


@pytest.mark.parametrize("split", [1, 2, 3, 7, 10000])
def test_fallback_prose_mention_of_tag_stays_text(split):
    # 本文で <tool_call> に言及しただけなら、以降の本文を破棄せず invalid にもしない
    parser = FallbackParser()
    text = "Use the <tool_call> tag like this. More important text."
    assert feed_all(parser, text, split) == text
    assert parser.calls == [] and not parser.invalid


def test_fallback_prose_mention_before_real_call():
    parser = FallbackParser()
    call_text = '<tool_call>{"name":"Read","arguments":{"file_path":"a"}}</tool_call>'
    text = "See <tool_call> docs.\n" + call_text
    assert feed_all(parser, text, 4) == "See <tool_call> docs.\n"
    assert parser.calls == [{"name": "Read", "input": {"file_path": "a"}}]
    assert not parser.invalid


@pytest.mark.parametrize("split", [1, 2, 3, 7, 10000])
def test_fallback_xml_value_containing_close_tag(split):
    # パラメータ値に書かれた </tool_call> で呼び出しを切らない
    parser = FallbackParser(TOOLS)
    content = "close with </tool_call> tag\n</tool_call>"
    text = (
        "<tool_call>\n<function=Write>\n<parameter=file_path>\na.md\n</parameter>\n"
        f"<parameter=content>\n{content}\n</parameter>\n</function>\n</tool_call>"
    )
    assert feed_all(parser, text, split) == ""
    assert parser.calls == [{"name": "Write", "input": {"file_path": "a.md", "content": content}}]
    assert not parser.invalid


@pytest.mark.parametrize("split", [1, 2, 3, 7, 10000])
def test_fallback_empty_tag_pair_in_prose_stays_text(split):
    # 「<tool_call></tool_call> で囲む」のような説明で、後続の本文を失わない
    parser = FallbackParser()
    text = "Wrap it in <tool_call></tool_call> tags. Important trailing text."
    assert feed_all(parser, text, split) == text
    assert parser.calls == [] and not parser.invalid


@pytest.mark.parametrize("split", [1, 2, 3, 7, 10000])
def test_fallback_xml_missing_function_close_keeps_following_text(split):
    # </function> を出し忘れた呼び出しは invalid にするが、後続の本文と呼び出しは残す
    parser = FallbackParser()
    broken = "<tool_call>\n<function=Read>\n<parameter=file_path>\na\n</parameter>\n</tool_call>"
    good = '<tool_call>{"name":"Read","arguments":{"file_path":"b"}}</tool_call>'
    assert feed_all(parser, broken + "\nrest\n" + good, split) == "\nrest\n"
    assert parser.invalid
    assert parser.calls == [{"name": "Read", "input": {"file_path": "b"}}]
