import asyncio
from collections.abc import AsyncIterator

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from radiant.gui.protocol import (
    AssistantTextMessage,
    PermissionRequestMessage,
    ResultMessage,
)
from radiant.gui.server import create_app

# 定数
PORT = 8090
TOKEN = "test-token"


class MockGuiSession:
    """テスト用の擬似GuiSession"""

    def __init__(self):
        self.closed = False

    async def send(self, text: str) -> AsyncIterator[AssistantTextMessage | ResultMessage]:
        # テスト用に固定のメッセージをyield
        yield AssistantTextMessage(text="mock assistant response")
        yield ResultMessage(duration_ms=100, usage=None)

    async def interrupt(self):
        pass

    def answer_permission(self, request_id: str, allow: bool):
        pass

    async def close(self):
        self.closed = True


def test_create_app():
    """create_app関数が正しく作成されることを確認"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    assert app is not None


def test_get_status_no_token():
    """トークンなしの/api/statusアクセスは403エラーになる"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    response = client.get("/api/status")
    assert response.status_code == 403


def test_get_status_wrong_token():
    """誤ったトークンの/api/statusアクセスは403エラーになる"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    response = client.get("/api/status?token=wrong-token")
    assert response.status_code == 403


def test_get_status_correct_token():
    """正しいトークンの/api/statusアクセスは200でJSONを返す"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok", "version": "1.0"},
    )
    client = TestClient(app)
    response = client.get(f"/api/status?token={TOKEN}")
    assert response.status_code == 200
    assert response.json() == {"backend": {"status": "ok", "version": "1.0"}, "cwd": ""}


def test_create_app_with_cwd():
    """create_app に cwd を渡した場合、/api/status に cwd が含まれることをテスト"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        cwd="C:/work",
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    response = client.get(f"/api/status?token={TOKEN}")
    assert response.status_code == 200
    assert response.json() == {"backend": {"status": "ok"}, "cwd": "C:/work"}


def test_get_index():
    """GET / でindex.htmlが返る"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    response = client.get("/")
    assert response.status_code == 200
    assert "<title>radiant gui</title>" in response.text


def test_websocket_no_token():
    """トークンなしの/ws接続は1008で拒否される"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws"):
            pass
    assert exc_info.value.code == 1008


def test_websocket_wrong_token():
    """誤ったトークンの/ws接続は1008で拒否される"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws?token=wrong-token"):
            pass
    assert exc_info.value.code == 1008


def test_websocket_wrong_origin():
    """誤ったOriginの/ws接続は1008で拒否される"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/ws?token={TOKEN}", headers={"origin": "http://127.0.0.1:8091"}
        ):
            pass
    assert exc_info.value.code == 1008


def test_websocket_no_origin():
    """Originなしの/ws接続は1008で拒否される"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws?token={TOKEN}"):
            pass
    assert exc_info.value.code == 1008


def test_websocket_correct_origin():
    """正しいOriginの/ws接続は成功する"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    with client.websocket_connect(
        f"/ws?token={TOKEN}", headers={"origin": f"http://127.0.0.1:{PORT}"}
    ):
        # 接続は成功するが、何も送信しないとWebSocketが閉じる
        pass


def test_websocket_correct_origin_localhost():
    """正しいOrigin (localhost) の/ws接続は成功する"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    with client.websocket_connect(
        f"/ws?token={TOKEN}", headers={"origin": f"http://localhost:{PORT}"}
    ):
        # 接続は成功するが、何も送信しないとWebSocketが閉じる
        pass


def test_websocket_invalid_json():
    """不正なJSONの/ws接続はエラーを返すが接続は維持される"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    with client.websocket_connect(
        f"/ws?token={TOKEN}", headers={"origin": f"http://127.0.0.1:{PORT}"}
    ) as ws:
        # 不正なJSONを送信
        ws.send_text("not json")
        # エラーメッセージを受け取る
        response = ws.receive_json()
        assert response["type"] == "error"
        assert response["message"] == "不正なメッセージです"
        # その後user_messageを送信して接続が維持されることを確認
        ws.send_json({"type": "user_message", "text": "hi"})
        # assistant_textを受信
        response1 = ws.receive_json()
        assert response1["type"] == "assistant_text"
        assert response1["text"] == "mock assistant response"


def test_websocket_unknown_type():
    """未知のtypeの/ws接続はエラーを返すが接続は維持される"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    with client.websocket_connect(
        f"/ws?token={TOKEN}", headers={"origin": f"http://127.0.0.1:{PORT}"}
    ) as ws:
        # 未知のtypeを送信
        ws.send_json({"type": "unknown_type", "data": "test"})
        # エラーメッセージを受け取る
        response = ws.receive_json()
        assert response["type"] == "error"
        assert response["message"] == "不正なメッセージです"
        # その後user_messageを送信して接続が維持されることを確認
        ws.send_json({"type": "user_message", "text": "hi"})
        # assistant_textを受信
        response1 = ws.receive_json()
        assert response1["type"] == "assistant_text"
        assert response1["text"] == "mock assistant response"


def test_websocket_user_message():
    """user_messageの/ws接続は擬似セッションの出力が返る"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)
    with client.websocket_connect(
        f"/ws?token={TOKEN}", headers={"origin": f"http://127.0.0.1:{PORT}"}
    ) as ws:
        # user_messageを送信
        ws.send_json({"type": "user_message", "text": "hi"})
        # assistant_textを受信
        response1 = ws.receive_json()
        assert response1["type"] == "assistant_text"
        assert response1["text"] == "mock assistant response"
        # resultを受信
        response2 = ws.receive_json()
        assert response2["type"] == "result"
        assert response2["duration_ms"] == 100


def test_websocket_multiple_connections():
    """2つ目の/ws接続はエラーで閉じられる"""
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)

    # 1つ目を確立
    with client.websocket_connect(
        f"/ws?token={TOKEN}", headers={"origin": f"http://127.0.0.1:{PORT}"}
    ):
        # 2つ目を試みる
        with client.websocket_connect(
            f"/ws?token={TOKEN}", headers={"origin": f"http://127.0.0.1:{PORT}"}
        ) as ws2:
            error_response = ws2.receive_json()
            assert error_response["type"] == "error"
            assert error_response["message"] == "すでに別の画面が接続しています"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws2.receive_json()
            assert exc_info.value.code == 1008

    # 1つ目を閉じた後、新しい接続が可能になることを確認
    with client.websocket_connect(
        f"/ws?token={TOKEN}", headers={"origin": f"http://127.0.0.1:{PORT}"}
    ) as ws3:
        # 新しい接続は成功する
        ws3.send_json({"type": "user_message", "text": "hi"})
        # assistant_textを受信
        response1 = ws3.receive_json()
        assert response1["type"] == "assistant_text"
        assert response1["text"] == "mock assistant response"


def test_websocket_disconnect_closes_session():
    """WebSocket切断時にセッションが閉じられる"""
    session = MockGuiSession()
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=lambda: session,
        backend_status=lambda: {"status": "ok"},
    )
    client = TestClient(app)

    with client.websocket_connect(
        f"/ws?token={TOKEN}", headers={"origin": f"http://127.0.0.1:{PORT}"}
    ):
        pass  # 接続を確立してすぐに閉じる

    # セッションが閉じられていることを確認
    assert session.closed is True


class PermissionFakeSession:
    def __init__(self) -> None:
        self.answered = asyncio.Event()
        self.allow: bool | None = None
        self.interrupted = False
        self.closed = False

    async def send(self, text: str):
        yield PermissionRequestMessage(request_id="r1", tool_name="Bash", input={})
        await self.answered.wait()
        yield AssistantTextMessage(text=f"allow={self.allow}")
        yield ResultMessage(duration_ms=1, usage=None)

    async def interrupt(self) -> None:
        self.interrupted = True

    def answer_permission(self, request_id: str, allow: bool) -> bool:
        if request_id != "r1":
            return False
        self.allow = allow
        self.answered.set()
        return True

    async def close(self) -> None:
        self.closed = True


def _permission_client(session_factory) -> TestClient:
    app = create_app(
        token=TOKEN,
        port=PORT,
        session_factory=session_factory,
        backend_status=lambda: {"status": "ok"},
    )
    return TestClient(app)


def _connect(client: TestClient):
    return client.websocket_connect(
        f"/ws?token={TOKEN}", headers={"origin": f"http://127.0.0.1:{PORT}"}
    )


def _start_response(ws) -> None:
    """user_message を送り、応答の途中(権限確認の待ち)まで進める"""
    ws.send_json({"type": "user_message", "text": "hi"})
    message = ws.receive_json()
    assert message["type"] == "permission_request"
    assert message["request_id"] == "r1"
    assert message["tool_name"] == "Bash"


def _answer(ws, request_id: str, allow: bool) -> None:
    ws.send_json({"type": "permission_response", "request_id": request_id, "allow": allow})


@pytest.mark.parametrize("allow", [True, False])
def test_permission_response_reaches_session(allow):
    """許可・拒否の回答がセッションに届き、応答が続く"""
    session = PermissionFakeSession()
    with _connect(_permission_client(lambda: session)) as ws:
        _start_response(ws)
        _answer(ws, "r1", allow)
        assert ws.receive_json() == {"type": "assistant_text", "text": f"allow={allow}"}
        assert ws.receive_json()["type"] == "result"
    assert session.allow is allow


def test_permission_response_unknown_id():
    """知らない request_id は error になり、接続は続く"""
    session = PermissionFakeSession()
    with _connect(_permission_client(lambda: session)) as ws:
        _start_response(ws)
        _answer(ws, "unknown", True)
        assert ws.receive_json() == {"type": "error", "message": "不明な権限確認です"}
        _answer(ws, "r1", True)
        assert ws.receive_json()["text"] == "allow=True"


def test_user_message_during_response():
    """応答中の user_message は error(応答中です)になる"""
    session = PermissionFakeSession()
    with _connect(_permission_client(lambda: session)) as ws:
        _start_response(ws)
        ws.send_json({"type": "user_message", "text": "second"})
        assert ws.receive_json() == {"type": "error", "message": "応答中です"}
        _answer(ws, "r1", True)
        assert ws.receive_json()["text"] == "allow=True"


def test_interrupt_during_response():
    """応答の途中で interrupt を送ると、セッションの interrupt が呼ばれる"""
    session = PermissionFakeSession()
    with _connect(_permission_client(lambda: session)) as ws:
        _start_response(ws)
        ws.send_json({"type": "interrupt"})
        # 次の受信を挟み、サーバーが interrupt を処理し終えたことを保証する
        _answer(ws, "r1", True)
        assert ws.receive_json()["text"] == "allow=True"
        assert session.interrupted is True


def test_new_session_during_response():
    """応答の途中で new_session を送ると、古いセッションを閉じて新しいセッションで続く"""
    sessions: list[PermissionFakeSession] = []

    def factory() -> PermissionFakeSession:
        sessions.append(PermissionFakeSession())
        return sessions[-1]

    with _connect(_permission_client(factory)) as ws:
        _start_response(ws)
        ws.send_json({"type": "new_session"})
        # 新しいセッションで応答が始まる(古い応答は取り消されている)
        _start_response(ws)
        assert len(sessions) == 2
        assert sessions[0].closed is True
        assert sessions[1].closed is False
        _answer(ws, "r1", True)
        assert ws.receive_json()["text"] == "allow=True"
    assert sessions[0].allow is None
    assert sessions[1].allow is True


def test_disconnect_during_response():
    """応答の途中で切断すると、セッションの close が呼ばれる"""
    session = PermissionFakeSession()
    with _connect(_permission_client(lambda: session)) as ws:
        _start_response(ws)
    assert session.closed is True
