"""ローカル推論サーバー(llama-server / Strata)との通信。要約と生成で1つのセマフォを共有する。"""

import asyncio
import json
import time
from contextlib import asynccontextmanager

import httpx

from radiant.config import upstream_headers


class UpstreamError(Exception):
    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status = status
        self.kind = kind


def translate_error(status: int, label: str = "llama-server") -> UpstreamError:
    if status == 503:
        return UpstreamError(529, "overloaded_error", f"{label} は読み込み中、または混雑しています")
    if status == 429:
        return UpstreamError(529, "overloaded_error", f"{label} は混雑しています")
    if status in {401, 403} and label == "Strata":
        # 上流の認証失敗を Claude Code の認証エラー(401)として返すと、プロキシのトークンが
        # 誤っているように見えるため、原因が分かるメッセージの 502 にする。
        return UpstreamError(
            502, "api_error", "Strata が認証を拒否しました。STRATA_API_KEY を確認してください"
        )
    if 400 <= status < 500:
        return UpstreamError(
            400,
            "invalid_request_error",
            "上流が要求を拒否しました。コンテキスト超過時は EoCC の閾値を下げてください",
        )
    return UpstreamError(502, "api_error", f"{label} がエラーを返しました")


class Upstream:
    def __init__(self, config, transport=None):
        self.config = config
        self.label = config.engine_label
        self.client = httpx.AsyncClient(
            base_url=config.server_url,
            transport=transport,
            trust_env=False,
            timeout=httpx.Timeout(config.proxy.timeout_secs, connect=5),
            headers=upstream_headers(config),
        )
        self.semaphore = asyncio.Semaphore(config.proxy.concurrency)

    async def close(self):
        await self.client.aclose()

    async def health(self) -> int:
        try:
            return (await self.client.get("/health", timeout=3)).status_code
        except httpx.HTTPError:
            return 503

    @asynccontextmanager
    async def _request(self, path: str, body: dict, stream: bool = False):
        deadline = time.monotonic() + self.config.server.startup_wait_secs
        try:
            while True:
                request = self.client.build_request("POST", path, json=body)
                response = await self.client.send(request, stream=stream)
                if response.status_code == 503 and time.monotonic() < deadline:
                    await response.aclose()
                    await asyncio.sleep(min(0.5, max(0, deadline - time.monotonic())))
                    continue
                break
            try:
                if response.is_error:
                    raise translate_error(response.status_code, self.label)
                yield response
            finally:
                await response.aclose()
        except httpx.TimeoutException as exc:
            raise UpstreamError(504, "api_error", f"{self.label} がタイムアウトしました") from exc
        except httpx.ConnectError as exc:
            hint = (
                "Strata を起動してください"
                if self.config.server.engine == "strata"
                else "radiant start を実行してください"
            )
            raise UpstreamError(
                503, "overloaded_error", f"{self.label} に接続できません。{hint}"
            ) from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(502, "api_error", f"{self.label} との通信に失敗しました") from exc

    async def post(self, path: str, body: dict) -> dict:
        async with self._request(path, body) as response:
            return response.json()

    async def complete(self, body: dict) -> dict:
        return await self.post("/v1/chat/completions", {**body, "stream": False})

    async def stream(self, body: dict):
        async with self._request("/v1/chat/completions", body, stream=True) as response:
            data_lines = []
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                elif not line and data_lines:
                    data = "\n".join(data_lines)
                    data_lines = []
                    if data == "[DONE]":
                        return
                    yield json.loads(data)
            if data_lines:
                data = "\n".join(data_lines)
                if data != "[DONE]":
                    yield json.loads(data)
