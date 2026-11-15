import httpx

from radiant.proxy.tokens import count_tokens, estimate_tokens
from radiant.proxy.upstream import Upstream


async def test_server_estimator_uses_template_and_tools(config):
    config.eocc.token_estimator = "server"
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/apply-template":
            assert b'"tools"' in request.content
            return httpx.Response(200, json={"prompt": "formatted template"})
        assert b"formatted template" in request.content
        return httpx.Response(200, json={"tokens": [1, 2, 3]})

    upstream = Upstream(config, httpx.MockTransport(handler))
    try:
        assert (
            await count_tokens(
                {
                    "messages": [{"role": "user", "content": "hi"}],
                    "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
                },
                config,
                upstream,
            )
            == 3
        )
        assert paths == ["/apply-template", "/tokenize"]
    finally:
        await upstream.close()


def test_char_estimator_counts_non_ascii_as_one_token_each():
    assert estimate_tokens("abcdef", 3) == 2
    # 日本語は1文字1トークンで数え、文字数÷3 の過小評価をしない
    assert estimate_tokens("日本語の文章です。" * 100, 3) == 900
    assert estimate_tokens("abc日本", 3) == 3
