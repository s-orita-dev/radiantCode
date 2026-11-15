import pytest
from pydantic import ValidationError

from radiant.config import load_config


def test_precedence(tmp_path):
    path = tmp_path / "radiant.toml"
    path.write_text(
        '[proxy]\nmax_tokens_cap = 123\nthinking = false\n[guard]\nmode="on"\n', encoding="utf-8"
    )
    config = load_config(
        path,
        {
            "MAX_TOKENS_CAP": "456",
            "THINKING": "1",
            "GUARD": "warn",
            "GUARD_ALLOW_HOSTS": "example.org,example.com",
        },
    )
    assert config.proxy.max_tokens_cap == 456
    assert config.proxy.thinking is True
    assert config.guard.mode == "warn"
    assert config.guard.allow_hosts == ["example.org", "example.com"]
    assert config.server.port == 8080
    assert config.root == tmp_path


def test_generic_env_names_are_ignored(tmp_path, monkeypatch):
    # 無関係な汎用環境変数で設定が上書き・起動不能にならないこと
    monkeypatch.chdir(tmp_path)
    config = load_config(
        env={
            "MODE": "production",
            "BACKEND": "cuda",
            "PARALLEL": "8",
            "MODEL_PATH": "other.gguf",
            "TIMEOUT_SECS": "1",
        }
    )
    assert config.guard.mode == "on"
    assert config.server.backend == "vulkan"
    assert config.server.parallel == 2
    assert config.proxy.timeout_secs == 3600
    # セクション付きの名前なら指定できる
    config = load_config(env={"GUARD_MODE": "warn", "SERVER_PARALLEL": "3"})
    assert config.guard.mode == "warn" and config.server.parallel == 3


def test_explicit_missing(tmp_path):
    with pytest.raises(ValueError, match="設定ファイル"):
        load_config(tmp_path / "missing.toml", {})


@pytest.mark.parametrize(
    "env",
    [
        {"PROXY_HOST": "0.0.0.0"},
        {"SERVER_PORT": "8082"},
        {"PROXY_CONCURRENCY": "3"},
        {"COMPACT_THRESHOLD": "60000"},
        {"PING_SECS": "0"},
        {"GUARD": "invalid"},
    ],
)
def test_invalid_config(tmp_path, monkeypatch, env):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError):
        load_config(env=env)


def test_example():
    assert load_config("radiant.example.toml", {}).server.ctx_size == 65536


def test_claude_section(tmp_path):
    path = tmp_path / "radiant.toml"
    path.write_text(
        '[claude]\npermission_mode = "acceptEdits"\nallowed_tools = ["Bash(python:*)"]\n',
        encoding="utf-8",
    )
    config = load_config(path, {})
    assert config.claude.permission_mode == "acceptEdits"
    assert config.claude.allowed_tools == ["Bash(python:*)"]
    config = load_config(
        path,
        {"CLAUDE_PERMISSION_MODE": "bypassPermissions", "CLAUDE_ALLOWED_TOOLS": "Edit,Write"},
    )
    assert config.claude.permission_mode == "bypassPermissions"
    assert config.claude.allowed_tools == ["Edit", "Write"]
    # 汎用名では上書きされない
    assert load_config(path, {"PERMISSION_MODE": "plan"}).claude.permission_mode == "acceptEdits"


@pytest.mark.parametrize(
    "env", [{"CLAUDE_PERMISSION_MODE": "yolo"}, {"CLAUDE_ALLOWED_TOOLS": '["Edit", " "]'}]
)
def test_invalid_claude_section(tmp_path, monkeypatch, env):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError):
        load_config(env=env)


def test_gui_config(tmp_path):
    # GUI ポートの重複エラー
    path = tmp_path / "radiant.toml"
    path.write_text('[gui]\nport = 8080\n', encoding="utf-8")
    with pytest.raises(ValidationError, match="gui.port と server.port は別のポートにしてください"):
        load_config(path, {})

    # GUI ポートの重複エラー (proxy)
    path.write_text('[gui]\nport = 8082\n', encoding="utf-8")
    with pytest.raises(ValidationError, match="gui.port と proxy.port は別のポートにしてください"):
        load_config(path, {})

    # GUI ポートの環境変数による上書き
    config = load_config(
        path,
        {"GUI_PORT": "8091", "SERVER_PORT": "8080", "PROXY_PORT": "8082"}
    )
    assert config.gui.port == 8091
