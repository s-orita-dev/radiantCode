from typing import Any, Literal

from pydantic import BaseModel


class StatusMessage(BaseModel):
    type: Literal["status"] = "status"
    state: Literal["idle", "running"]
    cwd: str
    backend: dict[str, object]


class AssistantTextMessage(BaseModel):
    type: Literal["assistant_text"] = "assistant_text"
    text: str


class ToolUseMessage(BaseModel):
    type: Literal["tool_use"] = "tool_use"
    id: str
    name: str
    input: dict[str, Any]


class ToolResultMessage(BaseModel):
    type: Literal["tool_result"] = "tool_result"
    tool_use_id: str
    content: str
    is_error: bool


class PermissionRequestMessage(BaseModel):
    type: Literal["permission_request"] = "permission_request"
    request_id: str
    tool_name: str
    input: dict[str, Any]


class ResultMessage(BaseModel):
    type: Literal["result"] = "result"
    duration_ms: int
    usage: dict[str, Any] | None


class ErrorMessage(BaseModel):
    type: Literal["error"] = "error"
    message: str


ServerMessage = (
    StatusMessage
    | AssistantTextMessage
    | ToolUseMessage
    | ToolResultMessage
    | PermissionRequestMessage
    | ResultMessage
    | ErrorMessage
)
