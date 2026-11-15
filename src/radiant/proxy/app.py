import argparse
import asyncio
import contextlib
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException

from radiant.config import Config, load_config
from radiant.eocc.compactor import Compactor, session_key
from radiant.guard.engine import Guard
from radiant.proxy.convert_request import convert_request
from radiant.proxy.convert_response import convert_response, identifier
from radiant.proxy.schemas import CountRequest, MessagesRequest
from radiant.proxy.stream import StreamConverter, encode_sse, event
from radiant.proxy.tokens import count_tokens
from radiant.proxy.upstream import Upstream, UpstreamError

log = logging.getLogger("radiant.proxy")


def error_body(kind: str, message: str) -> dict:
    return {"type": "error", "error": {"type": kind, "message": message}}


def error_response(status: int, kind: str, message: str):
    return JSONResponse(error_body(kind, message), status_code=status)


async def stop_task(task: asyncio.Task):
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


class TaskStreamingResponse(StreamingResponse):
    """本文の送出が始まらずに終わっても、生成タスクを必ず止める StreamingResponse。

    本文ジェネレーターの finally は、一度も反復されないまま破棄されると実行されない
    (送出開始前の切断やキャンセル)。その場合でも生成タスクがキューの空きを待って
    upstream.semaphore を握り続けないよう、応答処理自体の終了時に止める。
    """

    def __init__(self, content, task: asyncio.Task, **kwargs):
        super().__init__(content, **kwargs)
        self.task = task

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await stop_task(self.task)


async def read_body(request: Request, schema, limit: int) -> dict:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise UpstreamError(400, "invalid_request_error", "リクエスト本文が上限を超えています")
        data.extend(chunk)
    try:
        return schema.model_validate_json(data).model_dump(exclude_none=True)
    except (ValidationError, ValueError) as exc:
        # プロンプト・認証情報・pydantic の入力値をエラーやログに出さない。
        raise UpstreamError(
            400, "invalid_request_error", "リクエストのJSONまたは型が不正です"
        ) from exc


def create_app(
    config: Config | None = None, *, token: str | None = None, transport=None, shutdown=None
) -> FastAPI:
    config = config or load_config()
    if token is None:
        from radiant.procman import ensure_token

        token = ensure_token(config.state_dir)
    if not token:
        raise ValueError("認証トークンは空にできません")
    upstream = Upstream(config, transport)
    compactor = Compactor(config, upstream)
    guard = Guard(config.guard, config.state_dir / "guard.log")

    @asynccontextmanager
    async def lifespan(app):
        compactor.store.cleanup()
        yield
        await upstream.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.upstream = upstream
    app.state.config = config
    app.state.shutdown = shutdown

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        if request.url.path != "/healthz":
            auth = request.headers.get("authorization", "")
            bearer = auth[7:] if auth.lower().startswith("bearer ") else ""
            candidates = [request.headers.get("x-api-key", ""), bearer]
            if not any(hmac.compare_digest(c.encode(), token.encode()) for c in candidates):
                return error_response(401, "authentication_error", "認証トークンが一致しません")
        length = request.headers.get("content-length")
        if length is not None:
            try:
                if int(length) < 0 or int(length) > config.proxy.max_body_bytes:
                    return error_response(400, "invalid_request_error", "本文サイズが不正です")
            except ValueError:
                return error_response(400, "invalid_request_error", "Content-Length が不正です")
        return await call_next(request)

    @app.exception_handler(UpstreamError)
    async def upstream_error(request, exc):
        return error_response(exc.status, exc.kind, str(exc))

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        kind = "not_found_error" if exc.status_code in {404, 405} else "invalid_request_error"
        return error_response(
            404 if exc.status_code == 405 else exc.status_code,
            kind,
            "エンドポイントが見つかりません",
        )

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        log.error("Unexpected proxy error", exc_info=(type(exc), exc, exc.__traceback__))
        return error_response(500, "api_error", "プロキシ内部でエラーが発生しました")

    @app.get("/healthz")
    async def health():
        status = await upstream.health()
        return {
            "status": "ok",
            "upstream": "ok" if status == 200 else "unavailable",
            "upstream_status": status,
        }

    @app.get("/v1/models")
    async def models():
        return {
            "data": [
                {
                    "type": "model",
                    "id": "radiant-local",
                    "display_name": "radiant-local",
                    "created_at": "2026-11-14T00:00:00Z",
                }
            ],
            "has_more": False,
            "first_id": "radiant-local",
            "last_id": "radiant-local",
        }

    @app.post("/v1/messages/count_tokens")
    async def tokens(request: Request):
        body = await read_body(request, CountRequest, config.proxy.max_body_bytes)
        async with upstream.semaphore:
            return {"input_tokens": await count_tokens(body, config, upstream)}

    @app.post("/admin/shutdown")
    async def stop(request: Request):
        if request.client and request.client.host not in {"127.0.0.1", "::1"}:
            return error_response(403, "permission_error", "ローカル接続のみ許可されています")
        if app.state.shutdown is None:
            return error_response(503, "api_error", "この起動方法では停止を管理できません")
        app.state.shutdown()
        return {"status": "shutting_down"}

    @app.post("/v1/messages")
    async def messages(request: Request):
        body = await read_body(request, MessagesRequest, config.proxy.max_body_bytes)
        req_id = identifier("req_")
        begin = time.monotonic()
        metrics = {
            "status": "error",
            "queue_wait": 0.0,
            "first_token": None,
            "in_tok": 0,
            "out_tok": 0,
            "tools": 0,
            "eocc": "none",
            "guard": "ok",
        }
        if config.proxy.log_bodies:
            directory = config.state_dir / "logs" / "bodies"
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f"{req_id}.json").write_text(
                json.dumps(body, ensure_ascii=False), encoding="utf-8"
            )

        def log_request():
            log.info(
                "[REQ %s] %s dur=%.3f queue_wait=%.3f first_token=%s "
                "in_tok=%s out_tok=%s tools=%s eocc=%s guard=%s",
                req_id,
                metrics["status"],
                time.monotonic() - begin,
                metrics["queue_wait"],
                metrics["first_token"],
                metrics["in_tok"],
                metrics["out_tok"],
                metrics["tools"],
                metrics["eocc"],
                metrics["guard"],
            )

        async def prepare():
            compacted = await compactor.compact(body)
            metrics["eocc"] = compacted.status
            return compacted.body

        if not body.get("stream"):
            try:
                prepared = await prepare()
                queued = time.monotonic()
                async with upstream.semaphore:
                    metrics["queue_wait"] = time.monotonic() - queued
                    metrics["in_tok"] = await count_tokens(prepared, config, upstream)
                    data = await upstream.complete(convert_request(prepared, config))
                response = convert_response(
                    data,
                    config,
                    guard,
                    metrics["in_tok"],
                    session_key(body),
                    body.get("stop_sequences"),
                    body.get("tools"),
                )
                metrics.update(
                    status="ok",
                    out_tok=response["usage"]["output_tokens"],
                    tools=sum(b["type"] == "tool_use" for b in response["content"]),
                )
                if any("🛑" in b.get("text", "") for b in response["content"]):
                    metrics["guard"] = "blocked"
                if config.proxy.log_bodies:
                    (directory / f"{req_id}.response.json").write_text(
                        json.dumps(response, ensure_ascii=False), encoding="utf-8"
                    )
                return response
            finally:
                log_request()

        queue = asyncio.Queue(maxsize=8)

        async def generate():
            stream = None
            try:
                prepared = await prepare()
                queued = time.monotonic()
                async with upstream.semaphore:
                    metrics["queue_wait"] = time.monotonic() - queued
                    metrics["in_tok"] = await count_tokens(prepared, config, upstream)
                    converter = StreamConverter(
                        config.server.model_alias,
                        guard,
                        metrics["in_tok"],
                        config.proxy.toolcall_fallback,
                        session_key(body),
                        config.eocc.chars_per_token,
                        body.get("stop_sequences"),
                        body.get("tools"),
                    )
                    stream = upstream.stream(convert_request(prepared, config))
                    # message_start より先に上流を開き、初期の HTTP エラーを
                    # そのまま返せるようにする。
                    first = await anext(stream, None)
                    if first is None:
                        raise UpstreamError(502, "api_error", "上流のストリームが空でした")
                    for item in converter.start() + converter.feed(first):
                        await queue.put(item)
                    if converter.first_token:
                        metrics["first_token"] = round(time.monotonic() - begin, 3)
                    async for chunk in stream:
                        for item in converter.feed(chunk):
                            await queue.put(item)
                        if converter.first_token and metrics["first_token"] is None:
                            metrics["first_token"] = round(time.monotonic() - begin, 3)
                    if converter.finish_reason is None:
                        raise UpstreamError(
                            502, "api_error", "上流のストリームが途中で終了しました"
                        )
                    for item in converter.finish():
                        await queue.put(item)
                    metrics.update(
                        status="ok",
                        tools=converter.tool_count,
                        out_tok=converter.usage["completion_tokens"],
                        guard="blocked" if converter.blocked else "ok",
                    )
            except asyncio.CancelledError:
                metrics["status"] = "cancelled"
                raise
            except UpstreamError as exc:
                await queue.put(exc)
            except Exception:
                log.exception("Stream generation failed [REQ %s]", req_id)
                await queue.put(UpstreamError(502, "api_error", "上流の応答を変換できませんでした"))
            finally:
                if stream is not None:
                    await stream.aclose()
                log_request()
            await queue.put(None)

        task = asyncio.create_task(generate())
        try:
            first_event = await asyncio.wait_for(queue.get(), timeout=config.proxy.ping_secs)
        except TimeoutError:
            first_event = event("ping")
        except BaseException:
            await stop_task(task)
            raise
        if isinstance(first_event, UpstreamError):
            await stop_task(task)
            raise first_event

        async def relay():
            debug = None
            try:
                if config.proxy.log_bodies:
                    debug = (directory / f"{req_id}.sse").open("wb")
                item = first_event
                while item is not None:
                    if await request.is_disconnected():
                        return
                    if isinstance(item, UpstreamError):
                        data = encode_sse(error_body(item.kind, str(item)))
                        if debug:
                            debug.write(data)
                        yield data
                        return
                    data = encode_sse(item)
                    if debug:
                        debug.write(data)
                    yield data
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=config.proxy.ping_secs)
                    except TimeoutError:
                        item = event("ping")
            finally:
                if debug:
                    debug.close()
                await stop_task(task)

        return TaskStreamingResponse(
            relay(),
            task,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


def main():
    parser = argparse.ArgumentParser(description="radiantCode local Anthropic API proxy")
    parser.add_argument("--runtime", type=str)
    args = parser.parse_args()
    if args.runtime:
        from pathlib import Path

        config = Config.model_validate_json(Path(args.runtime).read_text(encoding="utf-8"))
    else:
        config = load_config()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = create_app(config)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=config.proxy.port, access_log=False, log_level="info"
        )
    )
    app.state.shutdown = lambda: setattr(server, "should_exit", True)
    server.run()


if __name__ == "__main__":
    main()
