import asyncio
import shutil
import uuid
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from radiant.config import Config
from radiant.gui import protocol
from radiant.procman import PAID_BACKEND_KEYS, claude_environment, ensure_token

# ツール結果の最大文字数
MAX_TOOL_RESULT_LENGTH = 20_000


def scrub_parent_environment(environ: MutableMapping[str, str]) -> None:
    """GUI の起動時に os.environ を渡して呼び出す想定。

    SDK が親の環境変数をマージするため、有料バックエンドの変数を消す。
    """
    for key in PAID_BACKEND_KEYS:
        environ.pop(key, None)


def build_options(config: Config, cwd: Path) -> ClaudeAgentOptions:
    """Config から ClaudeAgentOptions を構築する。"""
    options = ClaudeAgentOptions(
        cwd=str(cwd),
        env=claude_environment(config, ensure_token(config.state_dir)),
        cli_path=shutil.which("claude") or None,
        allowed_tools=config.claude.allowed_tools,
    )
    if config.claude.permission_mode is not None:
        options.permission_mode = config.claude.permission_mode
    return options


def convert_message(message) -> list[protocol.ServerMessage]:
    """SDK のメッセージを protocol.py で定義した型に変換する。

    ThinkingBlock、文字列の UserMessage.content、その他のメッセージは無視される。
    """
    result = []

    if isinstance(message, AssistantMessage):
        # TextBlock を assistant_text に変換
        for content_block in message.content:
            if isinstance(content_block, TextBlock):
                result.append(protocol.AssistantTextMessage(text=content_block.text))
            elif isinstance(content_block, ToolUseBlock):
                result.append(
                    protocol.ToolUseMessage(
                        id=content_block.id, name=content_block.name, input=content_block.input
                    )
                )
    elif isinstance(message, UserMessage):
        # 文字列の content は無視
        if isinstance(message.content, str):
            return []

        # ToolResultBlock を tool_result に変換
        for content_block in message.content:
            if isinstance(content_block, ToolResultBlock):
                # content の処理
                content = content_block.content
                if isinstance(content, list):
                    # type == "text" の要素の text をつなげる
                    text_parts = [item["text"] for item in content if item.get("type") == "text"]
                    content_str = "\n".join(text_parts)
                elif content is None:
                    content_str = ""
                else:
                    content_str = str(content)

                # 文字数制限の処理
                if len(content_str) > MAX_TOOL_RESULT_LENGTH:
                    truncated_content = content_str[:MAX_TOOL_RESULT_LENGTH]
                    suffix = (
                        f"({len(content_str)} 文字中、先頭 {MAX_TOOL_RESULT_LENGTH} 文字を表示)"
                    )
                    content_str = truncated_content + suffix

                result.append(
                    protocol.ToolResultMessage(
                        tool_use_id=content_block.tool_use_id,
                        content=content_str,
                        is_error=content_block.is_error
                        if content_block.is_error is not None
                        else False,
                    )
                )
    elif isinstance(message, ResultMessage):
        # ResultMessage を result に変換
        result.append(protocol.ResultMessage(duration_ms=message.duration_ms, usage=message.usage))

    # ThinkingBlock、その他のメッセージは無視

    return result


class PermissionBroker:
    def __init__(self, timeout_secs: float = 600) -> None:
        self.timeout_secs = timeout_secs
        self._pending_requests: dict[str, asyncio.Future[bool]] = {}
        self.messages: asyncio.Queue[protocol.PermissionRequestMessage] = asyncio.Queue()

    async def request(self, tool_name: str, tool_input: dict[str, Any]) -> bool:
        """権限要求を送信し、許可を得る。

        Returns:
            許可された場合は True、タイムアウトまたは拒否の場合は False
        """
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending_requests[request_id] = future

        try:
            # 権限要求を送信
            message = protocol.PermissionRequestMessage(
                request_id=request_id, tool_name=tool_name, input=tool_input
            )
            await self.messages.put(message)

            # 許可を得るまで待機
            return await asyncio.wait_for(future, self.timeout_secs)
        except TimeoutError:
            # タイムアウト時は拒否として扱う
            return False
        finally:
            # 後片付け
            self._pending_requests.pop(request_id, None)

    def answer(self, request_id: str, allow: bool) -> bool:
        """権限要求に回答する。

        Returns:
            要求が存在し、まだ処理されていない場合は True、それ以外は False
        """
        future = self._pending_requests.get(request_id)
        if future is not None and not future.done():
            future.set_result(allow)
            return True
        return False

    def deny_all(self) -> None:
        """すべての保留中の権限要求を拒否する。"""
        for future in self._pending_requests.values():
            if not future.done():
                future.set_result(False)

    async def can_use_tool(
        self, tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        """SDK がツール使用を許可するか判断するコールバック。

        Returns:
            許可された場合は PermissionResultAllow、拒否された場合は PermissionResultDeny
        """
        allowed = await self.request(tool_name, tool_input)
        if allowed:
            return PermissionResultAllow()
        else:
            return PermissionResultDeny(message="利用者が拒否しました")
