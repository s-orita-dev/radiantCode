import asyncio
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
    InterruptRequest,
    NewSessionRequest,
    PermissionResponseRequest,
    ServerMessage,
    UserMessageRequest,
    parse_client_message,
)

logger = logging.getLogger(__name__)


def create_app(
    *,
    token: str,
    port: int,
    cwd: str = "",
    session_factory: Callable[[], GuiSession],
    backend_status: Callable[[], dict],
) -> FastAPI:
    """GUI サーバーの FastAPI アプリケーションを作成する。

    Args:
        token: 認証トークン
        port: ポート番号
        cwd: 作業ディレクトリ
        session_factory: セッションを生成するファクトリ関数
        backend_status: バックエンドの状態を返す関数

    Returns:
        FastAPI アプリケーション
    """
    app = FastAPI()

    # 接続中のセッションを管理
    _current_session: GuiSession | None = None
    _response_task: asyncio.Task | None = None

    @app.get("/api/status")
    async def get_status(request: Request):
        """バックエンドの状態を取得する。"""
        token_param = request.query_params.get("token")
        if not token_param or not secrets.compare_digest(token_param, token):
            raise HTTPException(status_code=403, detail="Invalid token")
        return {"backend": await asyncio.to_thread(backend_status), "cwd": cwd}

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        nonlocal _current_session, _response_task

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

            async def send_response_messages(messages):
                """応答メッセージを送信する"""
                try:
                    async for message in messages:
                        await send_message(message)
                except Exception:
                    logger.exception("応答の処理中にエラーが発生しました")
                    # エラーが発生した場合はエラーメッセージを送信
                    await send_message(ErrorMessage(message="応答の処理中にエラーが発生しました"))

            while True:
                data = await websocket.receive_text()
                try:
                    message = parse_client_message(data)
                except ValidationError as exc:
                    # 不正なJSONや未知のtype、型違反はエラーとして返す
                    logger.warning("不正なメッセージ: %s", exc)
                    await websocket.send_json(
                        ErrorMessage(message="不正なメッセージです").model_dump()
                    )
                    continue

                if isinstance(message, UserMessageRequest):
                    # ユーザーメッセージの処理
                    if _response_task is not None and not _response_task.done():
                        # 応答中はエラーを返す
                        await send_message(ErrorMessage(message="応答中です"))
                    else:
                        # 新しい応答タスクを作成
                        _response_task = asyncio.create_task(
                            send_response_messages(session.send(message.text))
                        )
                elif isinstance(message, PermissionResponseRequest):
                    # 権限回答の処理
                    if not session.answer_permission(message.request_id, message.allow):
                        await send_message(ErrorMessage(message="不明な権限確認です"))
                elif isinstance(message, InterruptRequest):
                    # 中断要求の処理
                    await session.interrupt()
                elif isinstance(message, NewSessionRequest):
                    # 新規セッション要求の処理
                    if _response_task is not None:
                        # 応答タスクがあればキャンセル
                        _response_task.cancel()
                        try:
                            await _response_task
                        except asyncio.CancelledError:
                            # 自分で取り消したので CancelledError は想定どおり
                            pass
                    # セッションを閉じる
                    await session.close()
                    # 新しいセッションを作成
                    session = session_factory()
                    _current_session = session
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
                # 応答タスクがあればキャンセルして待機
                if _response_task is not None:
                    _response_task.cancel()
                    try:
                        await _response_task
                    except asyncio.CancelledError:
                        # 自分で取り消したので CancelledError は想定どおり
                        pass
                await session.close()

    # 静的ファイルの配信
    static_dir = Path(__file__).parent / "static"
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")

    return app
