from collections.abc import AsyncIterator

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from radiant.gui.protocol import (
    AssistantTextMessage,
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
    assert response.json() == {"backend": {"status": "ok", "version": "1.0"}}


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
