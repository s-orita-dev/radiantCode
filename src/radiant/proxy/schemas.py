import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

log = logging.getLogger(__name__)


def validate_text_blocks(content):
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or not isinstance(block.get("type"), str):
                raise ValueError("invalid content block")
            if block["type"] == "text" and not isinstance(block.get("text"), str):
                raise ValueError("text block requires text")


class Message(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str | list[dict[str, Any]]

    @model_validator(mode="after")
    def validate_blocks(self):
        if isinstance(self.content, str):
            return self
        for block in self.content:
            kind = block.get("type")
            if not isinstance(kind, str):
                raise ValueError("content block requires type")
            if kind == "text" and not isinstance(block.get("text"), str):
                raise ValueError("text block requires text")
            if kind == "tool_use":
                if (
                    self.role != "assistant"
                    or not all(isinstance(block.get(k), str) and block[k] for k in ("id", "name"))
                    or not isinstance(block.get("input"), dict)
                ):
                    raise ValueError("invalid tool_use block")
            if kind == "tool_result":
                if self.role != "user" or not isinstance(block.get("tool_use_id"), str):
                    raise ValueError("invalid tool_result block")
                content = block.get("content", "")
                if not isinstance(content, (str, list)):
                    raise ValueError("invalid tool_result content")
                validate_text_blocks(content)
                if "is_error" in block and not isinstance(block["is_error"], bool):
                    raise ValueError("is_error must be a boolean")
        return self


class MessagesRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    model: str = Field(min_length=1)
    max_tokens: int = Field(strict=True, ge=1, le=1048576)
    messages: list[Message] = Field(min_length=1)
    system: str | list[dict[str, Any]] = ""
    tools: list[dict[str, Any]] = Field(default_factory=list)
    tool_choice: dict[str, Any] | None = None
    stream: StrictBool = False
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    top_k: int | None = Field(default=None, ge=0)
    stop_sequences: list[str] | None = None

    @model_validator(mode="after")
    def validate_tools(self):
        validate_text_blocks(self.system)
        for tool in self.tools:
            if tool.get("type", "custom") != "custom":
                continue
            if not isinstance(tool.get("name"), str) or not tool["name"]:
                raise ValueError("tool requires name")
            if not isinstance(tool.get("input_schema"), dict):
                raise ValueError("tool requires input_schema")
            if "description" in tool and not isinstance(tool["description"], str):
                raise ValueError("tool description must be a string")
        if self.tool_choice:
            kind = self.tool_choice.get("type")
            if kind not in {"auto", "any", "none", "tool"}:
                raise ValueError("invalid tool_choice")
            if kind == "tool" and self.tool_choice.get("name") not in {
                t.get("name") for t in self.tools if t.get("type", "custom") == "custom"
            }:
                raise ValueError("tool_choice names an unavailable tool")
        return self


class CountRequest(MessagesRequest):
    max_tokens: int = Field(default=1, strict=True, ge=1, le=1048576)
