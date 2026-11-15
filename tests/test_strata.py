"""engine = "strata"(起動済みの Strata に接続する方式)の検証。実際の Strata は使わない。"""

import json
import os
import time

import httpx
import pytest
from pydantic import ValidationError

from radiant.config import Config, load_config, upstream_headers
from radiant.procman import ProcessManager, process_record
from radiant.proxy.convert_request import convert_request
from radiant.proxy.upstream import Upstream, UpstreamError

BODY = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}


@pytest.fixture
def strata(tmp_path):
    return Config(root=tmp_path, server={"engine": "strata"})


def test_engine_setting_and_validation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert load_config(env={}).server.engine == "llama"
    assert load_config(env={"SERVER_ENGINE": "strata"}).server.engine == "strata"
    # 汎用名 ENGINE は他ツールと衝突しやすいため受け付けない
    assert load_config(env={"ENGINE": "strata"}).server.engine == "llama"
    with pytest.raises(ValidationError):
        load_config(env={"SERVER_ENGINE": "unknown"})
    # Strata には /tokenize がないため、サーバーでの正確な計数は選べない
    with pytest.raises(ValidationError):
        load_config(env={"SERVER_ENGINE": "strata", "TOKEN_ESTIMATOR": "server"})


def test_api_key_is_sent_only_to_strata(config, strata):
    env = {"STRATA_API_KEY": "  strata-key  "}
    assert upstream_headers(strata, env) == {"Authorization": "Bearer strata-key"}
    assert upstream_headers(strata, {}) == {}
    # llama-server には Strata のキーを送らない
    assert upstream_headers(config, env) == {}
    # 秘密情報を runtime.json・PID レコード(設定の dump)に残さない
    assert "strata-key" not in strata.model_dump_json()


def test_request_omits_llama_only_parameters(config, strata):
    llama = convert_request(BODY, config)
    assert llama["cache_prompt"] is True
    converted = convert_request(BODY, strata)
    assert "cache_prompt" not in converted
    # Strata の思考モードの既定は high なので、無効化の指定は必ず送る
    assert converted["chat_template_kwargs"] == {"enable_thinking": False}


async def test_upstream_sends_key_and_reports_strata_errors(strata, monkeypatch):
    monkeypatch.setenv("STRATA_API_KEY", "strata-key")
    seen = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(401, json={"error": "unauthorized"})

    upstream = Upstream(strata, httpx.MockTransport(handler))
    try:
        with pytest.raises(UpstreamError) as error:
            await upstream.complete(convert_request(BODY, strata))
        # Claude Code にはプロキシの認証失敗と区別できる 502 として返す
        assert error.value.status == 502
        assert "STRATA_API_KEY" in str(error.value)
        assert seen == ["Bearer strata-key"]
    finally:
        await upstream.close()


async def test_upstream_connect_error_names_strata(strata):
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    upstream = Upstream(strata, httpx.MockTransport(handler))
    try:
        with pytest.raises(UpstreamError) as error:
            await upstream.complete(convert_request(BODY, strata))
        assert error.value.status == 503
        assert "Strata を起動してください" in str(error.value)
    finally:
        await upstream.close()


def test_wait_attached(strata, monkeypatch):
    manager = ProcessManager(strata)
    # 読み込み中(503)の間は待ち、200 になったら戻る
    statuses = iter([503, 503, 200])
    monkeypatch.setattr(manager, "_external_health", lambda: next(statuses))
    monkeypatch.setattr("radiant.procman.time.sleep", lambda _: None)
    manager._wait_attached()
    # 起動していなければ startup_wait_secs を待たずにすぐエラーにする
    monkeypatch.setattr(manager, "_external_health", lambda: None)
    begin = time.monotonic()
    with pytest.raises(RuntimeError, match="接続できません"):
        manager._wait_attached()
    assert time.monotonic() - begin < 1
    monkeypatch.setattr(manager, "_external_health", lambda: 401)
    with pytest.raises(RuntimeError, match="STRATA_API_KEY"):
        manager._wait_attached()


def test_start_never_spawns_server_for_strata(strata, monkeypatch):
    manager = ProcessManager(strata)
    spawned = []
    monkeypatch.setattr(manager, "_spawn", lambda name, command: spawned.append(name))
    monkeypatch.setattr(manager, "_external_health", lambda: None)
    with pytest.raises(RuntimeError, match="接続できません"):
        manager.start()
    assert spawned == []
    assert not manager.pid_path("server").exists()


def test_start_refuses_running_llama_server_when_switching(strata, monkeypatch):
    # llama-server を起動したまま engine を切り替えた状態(同じポートを Strata と誤認しうる)
    manager = ProcessManager(strata)
    manager.state.mkdir(parents=True, exist_ok=True)
    manager.pid_path("server").write_text(json.dumps(process_record(os.getpid())), encoding="utf-8")
    monkeypatch.setattr(manager, "_external_health", lambda: 200)
    with pytest.raises(RuntimeError, match="radiant stop"):
        manager.start()
    # status でも llama-server の応答を Strata の生存と取り違えない
    server = manager.status()["server"]
    assert server["alive"] is False
    assert "radiant stop" in server["error"]


def test_status_reports_attached_server(strata, monkeypatch):
    manager = ProcessManager(strata)
    monkeypatch.setattr(manager, "_external_health", lambda: 200)
    server = manager.status()["server"]
    assert server["engine"] == "strata"
    assert server["managed"] is False
    assert server["alive"] is True
    assert server["pid"] is None


def test_benchmark_without_tokenize_or_prompt_cache(strata, tmp_path, monkeypatch):
    from radiant.bench import CASES, benchmark

    monkeypatch.setenv("STRATA_API_KEY", "strata-key")
    original_client = httpx.Client
    paths, prompts = [], []

    def handler(request):
        paths.append(request.url.path)
        assert request.headers["authorization"] == "Bearer strata-key"
        body = json.loads(request.content)
        assert "cache_prompt" not in body
        if "tools" not in body:
            prompts.append(body["messages"][0]["content"])
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "review"}}],
                    "usage": {"prompt_tokens": 19000, "completion_tokens": 256},
                },
            )
        name = body["messages"][0]["content"]
        case = next(case for case in CASES if case[2] == name)
        call = {"function": {"name": case[0], "arguments": json.dumps(case[1])}}
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [call]}}]})

    monkeypatch.setattr(
        "radiant.bench.httpx.Client",
        lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handler)),
    )
    first = benchmark(strata, tmp_path / "a.json")
    benchmark(strata, tmp_path / "b.json")
    assert "/tokenize" not in paths
    # 前回のプロンプトキャッシュが効かないよう、毎回プロンプトの先頭を変える
    assert prompts[0] != prompts[1]
    assert first["engine"] == "strata"
    assert first["prompt_tokens_corpus_estimated"] is True
    assert first["model_path"] is None
    # Strata が llama 形式の timings を返さなければ速度は推測せず None にする
    assert first["prefill_tokens_per_sec"] is None
    assert first["tool_success_rate"] == 1.0
