from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, Field, TypeAdapter


class UserMessageRequest(BaseModel):
    type: Literal["user_message"] = "user_message"
    text: str = Field(min_length=1, max_length=100_000)


class PermissionResponseRequest(BaseModel):
    type: Literal["permission_response"] = "permission_response"
    request_id: str
    allow: bool


class InterruptRequest(BaseModel):
    type: Literal["interrupt"] = "interrupt"


class NewSessionRequest(BaseModel):
    type: Literal["new_session"] = "new_session"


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


# ブラウザからサーバーへのメッセージ
ClientMessage = Annotated[
    UserMessageRequest | PermissionResponseRequest | InterruptRequest | NewSessionRequest,
    Field(discriminator="type"),
]

_CLIENT_ADAPTER = TypeAdapter(ClientMessage)


def parse_client_message(text: str) -> ClientMessage:
    """ブラウザから送信されたJSON文字列をパースする。

    Args:
        text: JSON文字列

    Returns:
        パースしたClientMessageオブジェクト

    Raises:
        pydantic.ValidationError: 不正なJSON、未知のtype、型違反の場合
    """
    return _CLIENT_ADAPTER.validate_json(text)


ServerMessage = (
    StatusMessage
    | AssistantTextMessage
    | ToolUseMessage
    | ToolResultMessage
    | PermissionRequestMessage
    | ResultMessage
    | ErrorMessage
)


class GuiSession(Protocol):
    """GUI セッションのプロトコル"""

    async def send(self, text: str) -> AsyncIterator[ServerMessage]: ...

    async def interrupt(self) -> None: ...

    def answer_permission(self, request_id: str, allow: bool) -> None: ...

    async def close(self) -> None: ...
