import os
import subprocess
import sys

import pytest

from radiant import cli
from radiant.config import load_config


def test_cp932_help_and_unicode_guardlog(tmp_path):
    settings = tmp_path / "radiant.toml"
    settings.write_text("", encoding="utf-8")
    state = tmp_path / ".state"
    state.mkdir()
    (state / "guard.log").write_text("🛑 Guard テスト\n", encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "cp932", "RADIANT_CONFIG": str(settings)}
    for args in (["--help"], ["guardlog"]):
        result = subprocess.run(
            [sys.executable, "-m", "radiant.cli", *args], capture_output=True, env=env, timeout=5
        )
        assert result.returncode == 0, result.stderr.decode("cp932")
        assert result.stdout


@pytest.mark.parametrize("contents", ["[server]\nctx_size = 1024\n", "[broken", None])
def test_stop_uses_state_location_without_validating_current_settings(
    tmp_path, monkeypatch, contents
):
    settings = tmp_path / "radiant.toml"
    if contents is not None:
        settings.write_text(contents, encoding="utf-8")
    monkeypatch.setenv("RADIANT_CONFIG", str(settings))
    monkeypatch.setenv("CTX_SIZE", "invalid")
    monkeypatch.setenv("GUARD", "invalid")
    with pytest.raises(ValueError):
        load_config()
    stopped = []
    monkeypatch.setattr(cli.ProcessManager, "stop", lambda self: stopped.append(self.state))
    assert cli.run(["stop"]) == 0
    assert stopped == [tmp_path / ".state"]


def test_gui_args_validation(tmp_path, monkeypatch):
    # 無効なポート番号のテスト
    with pytest.raises(SystemExit):
        cli.run(["gui", "--port", "0"])

    with pytest.raises(SystemExit):
        cli.run(["gui", "--port", "65536"])

    # サーバーとポートが同じ場合のテスト
    monkeypatch.setenv("SERVER_PORT", "8080")
    monkeypatch.setenv("PROXY_PORT", "8082")
    with pytest.raises(SystemExit):
        cli.run(["gui", "--port", "8080"])

    # プロキシとポートが同じ場合のテスト
    monkeypatch.setenv("SERVER_PORT", "8080")
    monkeypatch.setenv("PROXY_PORT", "8082")
    with pytest.raises(SystemExit):
        cli.run(["gui", "--port", "8082"])

    # 存在しないディレクトリのテスト
    with pytest.raises(SystemExit):
        cli.run(["gui", "--cwd", "/non/existent/directory"])
