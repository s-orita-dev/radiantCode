from pathlib import Path

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from radiant.config import ClaudeConfig, Config
from radiant.gui import protocol
from radiant.gui.session import (
    MAX_TOOL_RESULT_LENGTH,
    SdkGuiSession,
    build_options,
    convert_message,
    scrub_parent_environment,
)


def test_scrub_parent_environment():
    """有料バックエンドの変数を消すテスト"""
    environ = {
        "ANTHROPIC_API_KEY": "key1",
        "CLAUDE_CODE_USE_BEDROCK": "true",
        "CLAUDE_CODE_USE_VERTEX": "true",
        "CLAUDE_CODE_USE_FOUNDRY": "true",
        "OTHER_VAR": "value",
    }

    scrub_parent_environment(environ)

    # 有料バックエンドの変数が消えていること
    assert "ANTHROPIC_API_KEY" not in environ
    assert "CLAUDE_CODE_USE_BEDROCK" not in environ
    assert "CLAUDE_CODE_USE_VERTEX" not in environ
    assert "CLAUDE_CODE_USE_FOUNDRY" not in environ
    # 他の変数は残っていること
    assert environ["OTHER_VAR"] == "value"


def _options(tmp_path, monkeypatch, permission_mode=None):
    # 実行環境の claude の有無に左右されないよう、session モジュールの which を差し替える
    monkeypatch.setattr("radiant.gui.session.shutil.which", lambda name: "claude.exe")
    config = Config(root=tmp_path, claude=ClaudeConfig(permission_mode=permission_mode))
    return config, build_options(config, tmp_path)


def test_build_options_permission_mode_none(tmp_path, monkeypatch):
    """permission_mode が None なら渡さない"""
    config, options = _options(tmp_path, monkeypatch)
    assert options.permission_mode is None
    assert Path(options.cwd) == tmp_path
    assert options.cli_path == "claude.exe"
    assert options.allowed_tools == config.claude.allowed_tools


def test_build_options_permission_mode_set(tmp_path, monkeypatch):
    """permission_mode が設定されていれば、その値を渡す"""
    _, options = _options(tmp_path, monkeypatch, "bypassPermissions")
    assert options.permission_mode == "bypassPermissions"


def test_build_options_env_has_no_paid_backend_keys(tmp_path, monkeypatch):
    """有料バックエンドの変数を消し、接続先をローカルのプロキシにする"""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key1")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "true")
    config, options = _options(tmp_path, monkeypatch)
    assert "ANTHROPIC_API_KEY" not in options.env
    assert "CLAUDE_CODE_USE_BEDROCK" not in options.env
    assert options.env["ANTHROPIC_BASE_URL"] == config.proxy_url
    # トークンは tmp_path の下の状態フォルダーに作られる
    assert (config.state_dir / "token").exists()


def test_convert_message_assistant_text():
    """AssistantMessage の TextBlock を assistant_text に変換するテスト"""
    message = AssistantMessage(
        content=[
            TextBlock(text="Hello, world!"),
        ],
        model="test",
    )

    result = convert_message(message)

    assert len(result) == 1
    assert result[0].type == "assistant_text"
    assert result[0].text == "Hello, world!"


def test_convert_message_tool_use():
    """AssistantMessage の ToolUseBlock を tool_use に変換するテスト"""
    message = AssistantMessage(
        content=[
            ToolUseBlock(id="tool-1", name="search", input={"query": "test"}),
        ],
        model="test",
    )

    result = convert_message(message)

    assert len(result) == 1
    assert result[0].type == "tool_use"
    assert result[0].id == "tool-1"
    assert result[0].name == "search"
    assert result[0].input == {"query": "test"}


def test_convert_message_tool_result_string():
    """UserMessage の ToolResultBlock を tool_result に変換するテスト(文字列)"""
    message = UserMessage(
        content=[
            ToolResultBlock(tool_use_id="tool-1", content="result content", is_error=False),
        ]
    )

    result = convert_message(message)

    assert len(result) == 1
    assert result[0].type == "tool_result"
    assert result[0].tool_use_id == "tool-1"
    assert result[0].content == "result content"
    assert result[0].is_error is False


def test_convert_message_tool_result_list_dict():
    """UserMessage の ToolResultBlock を tool_result に変換するテスト(list[dict])"""
    message = UserMessage(
        content=[
            ToolResultBlock(
                tool_use_id="tool-1",
                content=[{"type": "text", "text": "Hello"}, {"type": "text", "text": "World"}],
                is_error=True,
            ),
        ]
    )

    result = convert_message(message)

    assert len(result) == 1
    assert result[0].type == "tool_result"
    assert result[0].tool_use_id == "tool-1"
    assert result[0].content == "Hello\nWorld"
    assert result[0].is_error is True


def test_convert_message_tool_result_none():
    """UserMessage の ToolResultBlock を tool_result に変換するテスト(None)"""
    message = UserMessage(
        content=[
            ToolResultBlock(tool_use_id="tool-1", content=None, is_error=False),
        ]
    )

    result = convert_message(message)

    assert len(result) == 1
    assert result[0].type == "tool_result"
    assert result[0].tool_use_id == "tool-1"
    assert result[0].content == ""
    assert result[0].is_error is False


def test_convert_message_result():
    """ResultMessage を result に変換するテスト"""
    message = ResultMessage(
        subtype="success",
        duration_ms=1000,
        duration_api_ms=500,
        is_error=False,
        num_turns=1,
        session_id="session-1",
        usage={"input_tokens": 1},
    )

    result = convert_message(message)

    assert len(result) == 1
    assert result[0].type == "result"
    assert result[0].duration_ms == 1000
    assert result[0].usage == {"input_tokens": 1}


def test_convert_message_thinking_block():
    """ThinkingBlock を無視するテスト"""
    message = AssistantMessage(
        content=[
            ThinkingBlock(thinking="thinking...", signature="signature"),
        ],
        model="test",
    )

    result = convert_message(message)

    assert len(result) == 0


def test_convert_message_user_message_string_content():
    """文字列の UserMessage.content を無視するテスト"""
    message = UserMessage(content="string content")

    result = convert_message(message)

    assert len(result) == 0


def test_convert_message_tool_result_truncate():
    """ツール結果が20,000文字を超える場合に切り詰めするテスト"""
    # 20,001文字の文字列を作成
    long_content = "a" * (MAX_TOOL_RESULT_LENGTH + 1)

    message = UserMessage(
        content=[
            ToolResultBlock(tool_use_id="tool-1", content=long_content, is_error=False),
        ]
    )

    result = convert_message(message)

    assert len(result) == 1
    assert result[0].type == "tool_result"
    assert len(result[0].content) == MAX_TOOL_RESULT_LENGTH + len(
        f"({MAX_TOOL_RESULT_LENGTH + 1} 文字中、先頭 {MAX_TOOL_RESULT_LENGTH} 文字を表示)"
    )
    assert result[0].content.endswith(
        f"({MAX_TOOL_RESULT_LENGTH + 1} 文字中、先頭 {MAX_TOOL_RESULT_LENGTH} 文字を表示)"
    )


def test_convert_message_tool_result_exactly_20k():
    """ツール結果がちょうど20,000文字の場合に切り詰めしないテスト"""
    # 20,000文字の文字列を作成
    long_content = "a" * MAX_TOOL_RESULT_LENGTH

    message = UserMessage(
        content=[
            ToolResultBlock(tool_use_id="tool-1", content=long_content, is_error=False),
        ]
    )

    result = convert_message(message)

    assert len(result) == 1
    assert result[0].type == "tool_result"
    assert len(result[0].content) == MAX_TOOL_RESULT_LENGTH
    assert not result[0].content.endswith("文字を表示)")


def test_convert_message_unsupported_type():
    """サポートされていない型のメッセージを無視するテスト"""
    # 任意のオブジェクトでテスト
    message = "unsupported message type"

    result = convert_message(message)

    assert len(result) == 0


def test_permission_broker_request_allow():
    """権限要求が許可されるテスト"""
    import asyncio

    async def run_test():
        from radiant.gui.session import PermissionBroker

        broker = PermissionBroker()

        # 権限要求を非同期で開始
        task = asyncio.create_task(broker.request("Bash", {}))

        # 権限要求メッセージを受け取る
        message = await broker.messages.get()
        assert message.request_id is not None
        assert message.tool_name == "Bash"
        assert message.input == {}

        # 権限を許可する
        result = broker.answer(message.request_id, True)
        assert result is True

        # 要求が完了し、True を返す
        allowed = await task
        assert allowed is True

    asyncio.run(run_test())


def test_permission_broker_request_deny():
    """権限要求が拒否されるテスト"""
    import asyncio

    async def run_test():
        from radiant.gui.session import PermissionBroker

        broker = PermissionBroker()

        # 権限要求を非同期で開始
        task = asyncio.create_task(broker.request("Bash", {}))

        # 権限要求メッセージを受け取る
        message = await broker.messages.get()
        assert message.request_id is not None

        # 権限を拒否する
        result = broker.answer(message.request_id, False)
        assert result is True

        # 要求が完了し、False を返す
        allowed = await task
        assert allowed is False

    asyncio.run(run_test())


def test_permission_broker_answer_unknown_id():
    """不明な権限要求IDに応答するテスト"""
    from radiant.gui.session import PermissionBroker

    broker = PermissionBroker()

    # 不明なIDで応答
    result = broker.answer("unknown", True)
    assert result is False


def test_permission_broker_deny_all():
    """すべての権限要求を拒否するテスト"""
    import asyncio

    async def run_test():
        from radiant.gui.session import PermissionBroker

        broker = PermissionBroker()

        # 権限要求を非同期で開始
        task = asyncio.create_task(broker.request("Bash", {}))

        # 権限要求メッセージを受け取る
        message = await broker.messages.get()
        assert message.request_id is not None

        # すべての権限要求を拒否
        broker.deny_all()

        # 要求が完了し、False を返す
        allowed = await task
        assert allowed is False

    asyncio.run(run_test())


def test_permission_broker_timeout():
    """権限要求がタイムアウトするテスト"""
    import asyncio

    async def run_test():
        from radiant.gui.session import PermissionBroker

        broker = PermissionBroker(timeout_secs=0.05)

        # 権限要求を非同期で開始（応答なし）
        task = asyncio.create_task(broker.request("Bash", {}))

        # タイムアウトし、False を返す
        allowed = await task
        assert allowed is False

    asyncio.run(run_test())


def test_permission_broker_can_use_tool():
    """can_use_tool は許可で PermissionResultAllow、拒否で PermissionResultDeny を返す"""
    import asyncio

    from claude_agent_sdk import (
        PermissionResultAllow,
        PermissionResultDeny,
        ToolPermissionContext,
    )

    from radiant.gui.session import PermissionBroker

    async def call(allow: bool):
        broker = PermissionBroker()
        # can_use_tool 自身の権限確認に答える(固まらないよう待ちに時間制限を付ける)
        task = asyncio.create_task(broker.can_use_tool("Bash", {}, ToolPermissionContext()))
        message = await asyncio.wait_for(broker.messages.get(), 5)
        assert broker.answer(message.request_id, allow) is True
        return await asyncio.wait_for(task, 5)

    assert isinstance(asyncio.run(call(True)), PermissionResultAllow)
    denied = asyncio.run(call(False))
    assert isinstance(denied, PermissionResultDeny)
    assert denied.message == "利用者が拒否しました"


class FakeClient:
    def __init__(self, options):
        self.options = options
        self.calls = []

    async def connect(self):
        self.calls.append("connect")

    async def query(self, text):
        self.calls.append(("query", text))

    async def receive_response(self):
        # 本物の SDK と同じく、応答の途中で権限確認のコールバックを呼んで待つ
        result = await self.options.can_use_tool("Bash", {"command": "ls"}, ToolPermissionContext())
        yield AssistantMessage(
            content=[TextBlock(text=f"behavior={result.behavior}")], model="fake"
        )
        yield ResultMessage(
            subtype="success",
            duration_ms=5,
            duration_api_ms=5,
            is_error=False,
            num_turns=1,
            session_id="s",
        )

    async def interrupt(self):
        self.calls.append("interrupt")

    async def disconnect(self):
        self.calls.append("disconnect")


def test_sdk_gui_session_allow():
    """SdkGuiSession で権限が許可されるテスト"""
    import asyncio

    async def run_test():
        session = SdkGuiSession(ClaudeAgentOptions(), client_factory=FakeClient)
        agen = session.send("hi")
        # 最初の応答は権限確認要求
        message = await anext(agen)
        assert isinstance(message, protocol.PermissionRequestMessage)
        assert message.tool_name == "Bash"
        assert message.input == {"command": "ls"}
        # 権限を許可する
        assert session.answer_permission(message.request_id, True) is True
        # 次の応答は SDK の結果
        message = await anext(agen)
        assert isinstance(message, protocol.AssistantTextMessage)
        assert message.text == "behavior=allow"
        # 次の応答は result メッセージ
        message = await anext(agen)
        assert isinstance(message, protocol.ResultMessage)
        # 最後の応答は StopAsyncIteration で終了
        try:
            await anext(agen)
            pytest.fail("Expected StopAsyncIteration")
        except StopAsyncIteration:
            pass

    asyncio.run(run_test())


def test_sdk_gui_session_deny():
    """SdkGuiSession で権限が拒否されるテスト"""
    import asyncio

    async def run_test():
        session = SdkGuiSession(ClaudeAgentOptions(), client_factory=FakeClient)
        agen = session.send("hi")
        # 最初の応答は権限確認要求
        message = await anext(agen)
        assert isinstance(message, protocol.PermissionRequestMessage)
        # 権限を拒否する
        assert session.answer_permission(message.request_id, False) is True
        # 次の応答は SDK の結果
        message = await anext(agen)
        assert isinstance(message, protocol.AssistantTextMessage)
        assert message.text == "behavior=deny"
        # 次の応答は result メッセージ
        message = await anext(agen)
        assert isinstance(message, protocol.ResultMessage)
        # 最後の応答は StopAsyncIteration で終了
        try:
            await anext(agen)
            pytest.fail("Expected StopAsyncIteration")
        except StopAsyncIteration:
            pass

    asyncio.run(run_test())


def test_sdk_gui_session_connect_once():
    """SdkGuiSession は接続を1回だけ行うテスト"""
    import asyncio

    async def run_test():
        session = SdkGuiSession(ClaudeAgentOptions(), client_factory=FakeClient)
        # 1回目
        agen = session.send("hi")
        message = await anext(agen)
        assert isinstance(message, protocol.PermissionRequestMessage)
        assert session.answer_permission(message.request_id, True) is True
        await anext(agen)
        await anext(agen)
        try:
            await anext(agen)
            raise AssertionError("Expected StopAsyncIteration")
        except StopAsyncIteration:
            pass

        # 2回目
        agen = session.send("hi2")
        message = await anext(agen)
        assert isinstance(message, protocol.PermissionRequestMessage)
        assert session.answer_permission(message.request_id, True) is True
        await anext(agen)
        await anext(agen)
        try:
            await anext(agen)
            raise AssertionError("Expected StopAsyncIteration")
        except StopAsyncIteration:
            pass

        # 接続は1回だけ
        assert session._client.calls == ["connect", ("query", "hi"), ("query", "hi2")]

    asyncio.run(run_test())


def test_sdk_gui_session_close():
    """SdkGuiSession close テスト"""
    import asyncio

    async def run_test():
        session = SdkGuiSession(ClaudeAgentOptions(), client_factory=FakeClient)
        agen = session.send("hi")
        message = await anext(agen)
        assert isinstance(message, protocol.PermissionRequestMessage)
        # close で権限確認を拒否
        await session.close()
        # 次の応答は SDK の結果（deny_all により behavior=deny）
        message = await anext(agen)
        assert isinstance(message, protocol.AssistantTextMessage)
        assert message.text == "behavior=deny"
        # 次の応答は result メッセージ
        message = await anext(agen)
        assert isinstance(message, protocol.ResultMessage)
        # disconnect が呼ばれる
        assert session._client.calls == ["connect", ("query", "hi"), "disconnect"]

    asyncio.run(run_test())


def test_sdk_gui_session_interrupt():
    """SdkGuiSession interrupt テスト"""
    import asyncio

    async def run_test():
        # 接続前に中断
        session = SdkGuiSession(ClaudeAgentOptions(), client_factory=FakeClient)
        await session.interrupt()
        assert session._client.calls == []

        # 接続後に中断
        agen = session.send("hi")
        message = await anext(agen)
        assert isinstance(message, protocol.PermissionRequestMessage)
        assert session.answer_permission(message.request_id, True) is True
        await anext(agen)
        await session.interrupt()
        assert session._client.calls == ["connect", ("query", "hi"), "interrupt"]

    asyncio.run(run_test())


def test_sdk_gui_session_options_can_use_tool():
    """SdkGuiSession が options.can_use_tool を設定するテスト"""

    options = ClaudeAgentOptions()
    SdkGuiSession(options, client_factory=FakeClient)
    assert options.can_use_tool is not None
