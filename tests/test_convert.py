import json
from pathlib import Path

import pytest

from radiant.guard.engine import Guard
from radiant.proxy.convert_request import convert_request
from radiant.proxy.convert_response import convert_response
from radiant.proxy.schemas import MessagesRequest

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_request_golden(config):
    body = MessagesRequest.model_validate(fixture("request.json")).model_dump(exclude_none=True)
    assert convert_request(body, config) == fixture("request_expected.json")


@pytest.mark.parametrize("notice", ["Session notice", [{"type": "text", "text": "Session notice"}]])
def test_inline_system_message_preserves_role_and_position(config, notice):
    body = MessagesRequest.model_validate(
        {
            "model": "radiant-local",
            "max_tokens": 16,
            "system": "Base instructions",
            "messages": [
                {"role": "user", "content": "Do the task"},
                {"role": "system", "content": notice},
            ],
        }
    ).model_dump(exclude_none=True)
    assert convert_request(body, config)["messages"] == [
        {"role": "system", "content": "Base instructions"},
        {"role": "user", "content": "Do the task"},
        {"role": "system", "content": "Session notice"},
    ]


def test_response_golden(config):
    result = convert_response(fixture("response.json"), config, Guard(config.guard))
    assert result["id"].startswith("msg_")
    assert result["content"][1]["id"].startswith("toolu_")
    result["id"] = "MSG"
    result["content"][1]["id"] = "TOOL"
    assert result == fixture("response_expected.json")


@pytest.mark.parametrize(
    "choice,expected",
    [
        ({"type": "auto"}, "auto"),
        ({"type": "none"}, "none"),
        ({"type": "tool", "name": "Read"}, {"type": "function", "function": {"name": "Read"}}),
    ],
)
def test_tool_choices(config, choice, expected):
    body = fixture("request.json")
    body["tool_choice"] = choice
    assert convert_request(body, config)["tool_choice"] == expected


def test_all_tools_dropped_on_one_block(config):
    data = fixture("response.json")
    data["choices"][0]["message"]["tool_calls"].append(
        {"id": "call_2", "function": {"name": "Bash", "arguments": '{"command":"rm -rf /"}'}}
    )
    result = convert_response(data, config, Guard(config.guard))
    assert result["stop_reason"] == "end_turn"
    assert not any(b["type"] == "tool_use" for b in result["content"])


def test_nonstream_fallback_and_bad_json(config):
    for text, expected in [
        ('<tool_call>{"name":"Read","arguments":{"file_path":"a"}}</tool_call>', "tool_use"),
        ("<tool_call>{bad}</tool_call>", "end_turn"),
    ]:
        result = convert_response(
            {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]},
            config,
            Guard(config.guard),
        )
        assert result["stop_reason"] == expected
        assert "<tool_call>" not in str(result["content"])


def test_nonstream_fallback_preserves_closing_tag_in_tool_arguments(config):
    args = {"file_path": "demo.txt", "content": 'quote " and </tool_call> tag'}
    text = "<tool_call>" + json.dumps({"name": "Write", "arguments": args}) + "</tool_call>"
    result = convert_response(
        {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]},
        config,
        Guard(config.guard),
    )
    assert result["stop_reason"] == "tool_use"
    assert result["content"][0]["name"] == "Write"
    assert result["content"][0]["input"] == args


def test_nonstream_fallback_bare_function_uses_tool_schema(config):
    text = (
        "<function=Read>\n<parameter=file_path>\na.py\n</parameter>\n"
        "<parameter=limit>\n10\n</parameter>\n</function>\n</tool_call>"
    )
    tools = [
        {
            "name": "Read",
            "input_schema": {
                "type": "object",
                "properties": {"file_path": {"type": "string"}, "limit": {"type": "integer"}},
            },
        }
    ]
    result = convert_response(
        {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]},
        config,
        Guard(config.guard),
        tools=tools,
    )
    assert result["stop_reason"] == "tool_use"
    assert [b["type"] for b in result["content"]] == ["tool_use"]
    assert result["content"][0]["input"] == {"file_path": "a.py", "limit": 10}


@pytest.mark.parametrize(
    "content",
    [
        "Inline instructions",
        [{"type": "text", "text": "Inline instructions", "cache_control": {"type": "ephemeral"}}],
    ],
)
def test_inline_system_messages_keep_system_role(config, content):
    body = MessagesRequest.model_validate(
        {
            "model": "radiant-local",
            "max_tokens": 10,
            "system": "Top-level instructions",
            "messages": [
                {"role": "system", "content": content},
                {"role": "user", "content": "hello"},
            ],
        }
    ).model_dump(exclude_none=True)
    converted = convert_request(body, config)
    assert converted["messages"] == [
        {"role": "system", "content": "Top-level instructions\nInline instructions"},
        {"role": "user", "content": "hello"},
    ]
