import json

import httpx

from radiant.bench import CASES, benchmark


def test_benchmark_measures_timings_and_arguments(config, tmp_path, monkeypatch):
    original_client = httpx.Client
    case_index = 0

    def handler(request):
        nonlocal case_index
        body = json.loads(request.content)
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"tokens": [1] * (len(body["content"]) // 3)})
        if "tools" not in body:
            assert body["cache_prompt"] is False
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "review"}}],
                    "usage": {"prompt_tokens": 20015, "completion_tokens": 256},
                    "timings": {"prompt_per_second": 123.5, "predicted_per_second": 25.5},
                },
            )
        name, args, _ = CASES[case_index]
        case_index += 1
        # ツール名が正しくても引数が誤っていれば失敗として数えること。
        if case_index == 10:
            args = {**args, "content": "incorrect"}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {"function": {"name": name, "arguments": json.dumps(args)}}
                            ]
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        "radiant.bench.httpx.Client",
        lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handler)),
    )
    output = tmp_path / "bench.json"
    report = benchmark(config, output)
    assert report["prefill_tokens_per_sec"] == 123.5
    assert report["generation_tokens_per_sec"] == 25.5
    assert report["tool_success_rate"] == 0.9
    assert len(report["cases"]) == 10
    assert json.loads(output.read_text(encoding="utf-8")) == report
