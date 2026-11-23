import logging
import secrets
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from radiant.gui.protocol import (
    ErrorMessage,
    GuiSession,
    ServerMessage,
    UserMessageRequest,
    parse_client_message,
)


def create_app(
    *,
    token: str,
    port: int,
    session_factory: Callable[[], GuiSession],
    backend_status: Callable[[], dict],
) -> FastAPI:
    """GUI サーバーの FastAPI アプリケーションを作成する。

    Args:
        token: 認証トークン
        port: ポート番号
        session_factory: セッションを生成するファクトリ関数
        backend_status: バックエンドの状態を返す関数

    Returns:
        FastAPI アプリケーション
    """
    app = FastAPI()

    # 接続中のセッションを管理
    _current_session: GuiSession | None = None

    @app.get("/api/status")
    async def get_status(request: Request):
        """バックエンドの状態を取得する。"""
        token_param = request.query_params.get("token")
        if not token_param or not secrets.compare_digest(token_param, token):
            raise HTTPException(status_code=403, detail="Invalid token")
        return {"backend": backend_status()}

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        nonlocal _current_session

        # トークンの確認
        token_param = websocket.query_params.get("token")
        if not token_param or not secrets.compare_digest(token_param, token):
            await websocket.close(code=1008)
            return

        # Origin の確認
        origin = websocket.headers.get("origin")
        allowed_origins = [
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
        ]
        if not origin or origin not in allowed_origins:
            await websocket.close(code=1008)
            return

        # 同時接続の確認
        if _current_session is not None:
            await websocket.accept()
            error_message = ErrorMessage(message="すでに別の画面が接続しています")
            await websocket.send_json(error_message.model_dump())
            await websocket.close(code=1008)
            return

        # セッションの作成
        session = session_factory()
        _current_session = session

        try:
            await websocket.accept()

            async def send_message(message: ServerMessage):
                """メッセージをWebSocketに送信する"""
                await websocket.send_json(message.model_dump())

            while True:
                data = await websocket.receive_text()
                try:
                    message = parse_client_message(data)
                except ValidationError as exc:
                    # 不正なJSONや未知のtype、型違反はエラーとして返す
                    logger = logging.getLogger(__name__)
                    logger.warning("不正なメッセージ: %s", exc)
                    await websocket.send_json(
                        ErrorMessage(message="不正なメッセージです").model_dump()
                    )
                    continue

                if isinstance(message, UserMessageRequest):
                    # ユーザーメッセージの処理
                    async for server_message in session.send(message.text):
                        await send_message(server_message)
                else:
                    # 他の種類のメッセージは未対応
                    await websocket.send_json(
                        ErrorMessage(message="未対応のメッセージです").model_dump()
                    )

        except WebSocketDisconnect:
            pass
        finally:
            # セッションを閉じる
            if _current_session is session:
                _current_session = None
                await session.close()

    # 静的ファイルの配信
    static_dir = Path(__file__).parent / "static"
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")

    return app
