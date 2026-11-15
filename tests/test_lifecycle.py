"""実際の子プロセスと小さな偽 llama HTTP サービスを使う結合テスト(GGUF/GPU 不要)。"""

import json
import os
import socket
import subprocess
import sys

import httpx

from radiant.procman import ProcessManager


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_real_lifecycle(config, monkeypatch):
    config.server.port = free_port()
    config.proxy.port = free_port()
    config.server.startup_wait_secs = 15
    config.resolve(config.server.model_path).parent.mkdir(parents=True)
    config.resolve(config.server.model_path).touch()
    script = config.root / "fake_server.py"
    script.write_text(
        """import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        choice = {"message":{"content":"hello from fake llama"},"finish_reason":"stop"}
        payload = {"choices":[choice]}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())
HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "radiant.procman.server_command",
        lambda cfg: [sys.executable, str(script), str(cfg.server.port)],
    )
    manager = ProcessManager(config)
    try:
        manager.start()
        status = manager.status()
        assert all(value["alive"] for value in status.values())
        # 再利用時は両方の PID が変わらないこと。
        manager.start()
        assert manager.status() == status
        token = (config.state_dir / "token").read_text(encoding="utf-8")
        with httpx.Client(base_url=config.proxy_url, trust_env=False) as client:
            assert client.get("/healthz").json()["upstream"] == "ok"
            assert client.post("/v1/messages", json={}).status_code == 401
            result = client.post(
                "/v1/messages",
                headers={"x-api-key": token},
                json={
                    "model": "test",
                    "max_tokens": 10,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            ).json()
            assert result["content"][0]["text"] == "hello from fake llama"
            assert token not in json.dumps(result)
        # 現在の設定ファイル・環境変数が壊れていても、起動時に記録したポートの
        # proxy を停止できること。
        settings = config.root / "radiant.toml"
        settings.write_text("[invalid TOML", encoding="utf-8")
        stopped = subprocess.run(
            [sys.executable, "-m", "radiant.cli", "stop"],
            env={**os.environ, "RADIANT_CONFIG": str(settings), "CTX_SIZE": "invalid"},
            capture_output=True,
            timeout=20,
        )
        assert stopped.returncode == 0, stopped.stderr.decode("utf-8", errors="replace")
        assert not any(value["alive"] for value in manager.status().values())
    finally:
        manager.stop()
    assert not any(value["alive"] for value in manager.status().values())
    assert not (config.state_dir / "proxy.pid").exists()
    assert not (config.state_dir / "server.pid").exists()
