import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from radiant.proxy.app import create_app
from radiant.proxy.upstream import Upstream, UpstreamError

TOKEN = "test-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
BODY = {"model": "claude", "max_tokens": 64, "messages": [{"role": "user", "content": "hello"}]}


def completion():
    return {
        "choices": [{"message": {"content": "Hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 1},
    }


def test_endpoints_auth_and_nonstream(config):
    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        payload = json.loads(request.content)
        assert payload["model"] == "radiant-local"
        return httpx.Response(200, json=completion())

    app = create_app(config, token=TOKEN, transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        assert client.post("/v1/messages", json=BODY).status_code == 401
        assert client.get("/healthz").json()["upstream"] == "ok"
        assert client.get("/v1/models", headers=HEADERS).json()["data"][0]["id"] == "radiant-local"
        assert client.get("/unknown", headers=HEADERS).json()["error"]["type"] == "not_found_error"
        assert client.get("/v1/messages", headers=HEADERS).status_code == 404
        assert (
            client.post(
                "/v1/messages/count_tokens",
                headers=HEADERS,
                json={k: v for k, v in BODY.items() if k != "max_tokens"},
            ).json()["input_tokens"]
            > 0
        )
        response = client.post("/v1/messages", headers=HEADERS, json=BODY)
        assert response.status_code == 200
        assert response.json()["content"] == [{"type": "text", "text": "Hi"}]
        assert response.json()["usage"]["input_tokens"] == 10
        assert (
            client.post("/v1/messages", headers={"x-api-key": TOKEN}, json=BODY).status_code == 200
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"max_tokens": 0},
        {"max_tokens": "64"},
        {"messages": []},
        {"stream": "yes"},
        {"messages": [{"role": "user", "content": [{"type": "tool_use", "input": []}]}]},
        {"messages": [{"role": "user", "content": [{"type": "text", "text": 42}]}]},
        {"tools": [{"name": "Read"}]},
        {"tool_choice": {"type": "bad"}},
        {"system": [{"type": "text", "text": 12}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "a", "content": [42]}],
                }
            ]
        },
    ],
)
def test_bad_input(config, changes):
    with TestClient(create_app(config, token=TOKEN)) as client:
        response = client.post("/v1/messages", headers=HEADERS, json={**BODY, **changes})
        assert response.status_code == 400
        assert response.json()["error"]["type"] == "invalid_request_error"


def test_body_limit(config):
    config.proxy.max_body_bytes = 10
    with TestClient(create_app(config, token=TOKEN)) as client:
        assert client.post("/v1/messages", headers=HEADERS, json=BODY).status_code == 400
        # Content-Length なし: ストリーミング受信時の本文上限も検査する。
        assert (
            client.post("/v1/messages", headers=HEADERS, content=iter([b"x" * 11])).status_code
            == 400
        )


@pytest.mark.parametrize("status,expected", [(400, 400), (429, 529), (500, 502), (503, 529)])
def test_upstream_errors(config, status, expected):
    config.server.startup_wait_secs = 0.001
    transport = httpx.MockTransport(lambda req: httpx.Response(status))
    with TestClient(create_app(config, token=TOKEN, transport=transport)) as client:
        assert client.post("/v1/messages", json=BODY, headers=HEADERS).status_code == expected
        assert (
            client.post("/v1/messages", json={**BODY, "stream": True}, headers=HEADERS).status_code
            == expected
        )


class SlowStream(httpx.AsyncByteStream):
    def __init__(self, fail=False):
        self.closed = False
        self.fail = fail

    async def __aiter__(self):
        await asyncio.sleep(0.035)
        first = {"choices": [{"delta": {"content": "Hi"}, "finish_reason": None}]}
        payload = ("data: " + json.dumps(first) + "\n\n").encode()
        # SSE の行が任意のバイト境界で分割されても処理できることを確かめる。
        yield payload[:5]
        yield payload[5:]
        if self.fail:
            raise httpx.ReadError("broken")
        await asyncio.sleep(0.035)
        final = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
        yield ("data: " + json.dumps(final) + "\n\n").encode()
        yield b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":1}}\n\n'
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("fail", [False, True])
def test_stream_pings_and_errors(config, fail):
    config.proxy.ping_secs = 0.01
    stream = SlowStream(fail)
    transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=stream))
    with TestClient(create_app(config, token=TOKEN, transport=transport)) as client:
        response = client.post("/v1/messages", headers=HEADERS, json={**BODY, "stream": True})
        assert response.status_code == 200
        assert "event: ping" in response.text
        assert "event: message_start" in response.text
        assert ("event: error" if fail else "event: message_stop") in response.text
        if not fail:
            assert '"output_tokens": 1' in response.text
        assert stream.closed


async def test_upstream_stream_close(config):
    stream = SlowStream()
    upstream = Upstream(config, httpx.MockTransport(lambda req: httpx.Response(200, stream=stream)))
    iterator = upstream.stream({"stream": True})
    assert (await anext(iterator))["choices"][0]["delta"]["content"] == "Hi"
    await iterator.aclose()
    assert stream.closed
    await upstream.close()


async def test_connection_refused_translation(config):
    def handler(request):
        raise httpx.ConnectError("refused")

    upstream = Upstream(config, httpx.MockTransport(handler))
    with pytest.raises(UpstreamError, match="radiant start") as exc:
        await upstream.complete({})
    assert exc.value.status == 503
    await upstream.close()


async def test_client_disconnect_closes_generation(config):
    config.proxy.concurrency = 1
    disconnected = asyncio.Event()
    body_sent = False
    stream = SlowStream()

    class HangingStream(SlowStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"Hi"},"finish_reason":null}]}\n\n'
            await asyncio.sleep(10)

    stream = HangingStream()
    app = create_app(
        config,
        token=TOKEN,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=stream)),
    )
    payload = json.dumps({**BODY, "stream": True}).encode()

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if b"text_delta" in message.get("body", b""):
            disconnected.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/messages",
        "raw_path": b"/v1/messages",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"authorization", f"Bearer {TOKEN}".encode()),
            (b"content-type", b"application/json"),
        ],
        "server": ("127.0.0.1", 8082),
        "client": ("127.0.0.1", 1234),
    }
    try:
        await asyncio.wait_for(app(scope, receive, send), timeout=2)
        assert disconnected.is_set()
        assert stream.closed
        # キャンセル時に生成スロットが解放されること。
        assert not app.state.upstream.semaphore.locked()
    finally:
        await app.state.upstream.close()


async def test_queue_sends_pings(config):
    config.proxy.ping_secs = 0.005
    app = create_app(
        config,
        token=TOKEN,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=SlowStream())),
    )
    upstream = app.state.upstream
    for _ in range(config.proxy.concurrency):
        await upstream.semaphore.acquire()

    async def release():
        await asyncio.sleep(0.025)
        for _ in range(config.proxy.concurrency):
            upstream.semaphore.release()

    task = asyncio.create_task(release())
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/v1/messages", json={**BODY, "stream": True}, headers=HEADERS
            )
            assert response.text.index("event: ping") < response.text.index("event: message_start")
            assert "event: message_stop" in response.text
    finally:
        await task
        await upstream.close()


async def test_stream_task_is_stopped_when_body_never_starts():
    from radiant.proxy.app import TaskStreamingResponse

    # 本文ジェネレーターが一度も反復されずに応答が終わっても、生成タスクを止めること
    task = asyncio.create_task(asyncio.sleep(3600))

    async def body():
        yield b"never"

    async def send(message):
        raise OSError("client disconnected")

    async def receive():
        return {"type": "http.disconnect"}

    response = TaskStreamingResponse(body(), task, media_type="text/event-stream")
    scope = {"type": "http", "asgi": {"spec_version": "2.0"}}
    with pytest.raises(OSError):
        await response(scope, receive, send)
    assert task.cancelled()
