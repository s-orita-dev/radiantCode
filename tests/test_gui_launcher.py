import subprocess
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from radiant.config import Config
from radiant.gui import launcher
from radiant.gui.launcher import backend_summary, run_gui
from radiant.procman import PAID_BACKEND_KEYS


class FakeManager:
    def __init__(self, config):
        self.started = False

    def start(self):
        self.started = True

    def status(self):
        return {"server": {"alive": True}, "proxy": {"alive": False}}


class FakeTimer:
    created: list["FakeTimer"] = []

    def __init__(self, interval, function, args=()):
        self.interval = interval
        self.function = function
        self.args = args
        FakeTimer.created.append(self)

    def start(self):
        # 本物のブラウザは開かない
        pass


@pytest.fixture
def fakes(monkeypatch):
    """外部への副作用(バックエンド・claude・uvicorn・ブラウザ)をすべて差し替える"""
    # run_gui は os.environ から有料バックエンドの変数を消すので、テスト後に元へ戻す
    for key in PAID_BACKEND_KEYS:
        monkeypatch.delenv(key, raising=False)
    managers: list[FakeManager] = []

    def make_manager(config):
        manager = FakeManager(config)
        managers.append(manager)
        return manager

    uvicorn_calls: list[tuple[tuple, dict]] = []
    FakeTimer.created = []
    monkeypatch.setattr(launcher, "ProcessManager", make_manager)
    monkeypatch.setattr(launcher.shutil, "which", lambda name: "claude")
    monkeypatch.setattr(
        launcher.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0, stdout="1.2.3\n"),
    )
    monkeypatch.setattr(
        launcher.uvicorn, "run", lambda *args, **kwargs: uvicorn_calls.append((args, kwargs))
    )
    monkeypatch.setattr(launcher.threading, "Timer", FakeTimer)
    return {"managers": managers, "uvicorn": uvicorn_calls}


def test_backend_summary():
    assert backend_summary(FakeManager(None)) == {"server": "OK", "proxy": "停止"}


def test_run_gui_starts_backend_and_uvicorn(fakes, tmp_path):
    assert run_gui(Config(root=tmp_path), port=8123, cwd=tmp_path, open_browser=True) == 0
    assert fakes["managers"][0].started
    [(args, kwargs)] = fakes["uvicorn"]
    assert kwargs == {"host": "127.0.0.1", "port": 8123, "access_log": False}
    [timer] = FakeTimer.created
    assert timer.function is launcher.webbrowser.open
    assert timer.args[0].startswith("http://127.0.0.1:8123/?token=")


def test_run_gui_no_browser(fakes, tmp_path):
    run_gui(Config(root=tmp_path), port=8123, cwd=tmp_path, open_browser=False)
    assert FakeTimer.created == []
    assert len(fakes["uvicorn"]) == 1


def test_run_gui_scrubs_paid_backend_env(fakes, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    run_gui(Config(root=tmp_path), port=8123, cwd=tmp_path, open_browser=False)
    assert "ANTHROPIC_API_KEY" not in launcher.os.environ


def test_run_gui_without_claude(fakes, tmp_path, monkeypatch):
    monkeypatch.setattr(launcher.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="Claude Code がありません"):
        run_gui(Config(root=tmp_path), port=8123, cwd=tmp_path, open_browser=False)
    assert fakes["uvicorn"] == []
    assert fakes["managers"] == []


def test_run_gui_app_status(fakes, tmp_path):
    run_gui(Config(root=tmp_path), port=8123, cwd=tmp_path, open_browser=True)
    [(args, _)] = fakes["uvicorn"]
    # トークンはブラウザに渡す URL から取り出す
    token = parse_qs(urlparse(FakeTimer.created[0].args[0]).query)["token"][0]
    client = TestClient(args[0])
    response = client.get(f"/api/status?token={token}")
    assert response.status_code == 200
    assert response.json() == {
        "backend": {"server": "OK", "proxy": "停止"},
        "cwd": str(tmp_path),
    }
    assert client.get("/api/status?token=wrong").status_code == 403
