import shutil
from collections.abc import MutableMapping
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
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
