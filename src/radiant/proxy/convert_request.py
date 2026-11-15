import json
import logging

from radiant.config import Config

log = logging.getLogger(__name__)


def text_content(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        kind = block.get("type")
        if kind == "text":
            parts.append(block.get("text", ""))
        elif kind in {"image", "document"}:
            parts.append("[image omitted]")
        elif kind not in {"tool_use", "tool_result", "thinking", "redacted_thinking"}:
            log.warning("Dropped unsupported content block: %s", kind)
    return "\n".join(parts)


def convert_request(body: dict, config: Config) -> dict:
    messages = []
    system = text_content(body.get("system", ""))
    if system:
        messages.append({"role": "system", "content": system})
    for message in body["messages"]:
        content = message["content"]
        if message["role"] == "system":
            text = text_content(content)
            if text:
                if messages and messages[-1]["role"] == "system":
                    messages[-1]["content"] += "\n" + text
                else:
                    messages.append({"role": "system", "content": text})
            continue
        if isinstance(content, str):
            messages.append({"role": message["role"], "content": content})
            continue
        text = text_content(content)
        if message["role"] == "system":
            messages.append({"role": "system", "content": text})
        elif message["role"] == "user":
            for block in content:
                if block["type"] == "tool_result":
                    result = text_content(block.get("content", ""))
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": block["tool_use_id"],
                            "content": ("[ERROR] " if block.get("is_error") else "") + result,
                        }
                    )
            if text:
                messages.append({"role": "user", "content": text})
        else:
            assistant = {"role": "assistant", "content": text or None}
            calls = [
                {
                    "id": b["id"],
                    "type": "function",
                    "function": {
                        "name": b["name"],
                        "arguments": json.dumps(b["input"], ensure_ascii=False),
                    },
                }
                for b in content
                if b["type"] == "tool_use"
            ]
            if calls:
                assistant["tool_calls"] = calls
            if text or calls:
                messages.append(assistant)
    result = {
        "model": config.server.model_alias,
        "messages": messages,
        "max_tokens": min(body["max_tokens"], config.proxy.max_tokens_cap),
        "stream": body.get("stream", False),
        # Strata は思考モードの既定が high のため、無効にする場合もこの指定を必ず送る。
        "chat_template_kwargs": {"enable_thinking": config.proxy.thinking},
    }
    if config.server.engine == "llama":
        # cache_prompt は llama-server 固有の拡張パラメータなので、他のエンジンには送らない。
        result["cache_prompt"] = True
    tools = []
    for tool in body.get("tools", []):
        if tool.get("type", "custom") != "custom":
            log.warning("Dropped unsupported server tool: %s", tool.get("type"))
            continue
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool["input_schema"],
                },
            }
        )
    if tools:
        result["tools"] = tools
        choice = body.get("tool_choice")
        if choice:
            kind = choice["type"]
            result["tool_choice"] = (
                {"type": "function", "function": {"name": choice["name"]}}
                if kind == "tool"
                else {"any": "required"}.get(kind, kind)
            )
            if choice.get("disable_parallel_tool_use"):
                result["parallel_tool_calls"] = False
    for key in ("temperature", "top_p", "top_k"):
        if body.get(key) is not None:
            result[key] = body[key]
    if body.get("stop_sequences"):
        result["stop"] = body["stop_sequences"]
    if result["stream"]:
        result["stream_options"] = {"include_usage": True}
    return result
