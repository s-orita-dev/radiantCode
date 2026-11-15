"""型付きの TOML 設定。環境変数は TOML と既定値より優先する。"""

import json
import logging
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class ServerConfig(Section):
    # llama: radiant が llama-server を起動・停止する。
    # strata: 利用者が起動した Strata に接続するだけ(接続方式)。起動・停止はしない。
    #         接続先は 127.0.0.1:port。以下の llama-server 用の項目は使わない。
    engine: Literal["llama", "strata"] = "llama"
    backend: Literal["vulkan", "hip"] = "vulkan"
    binary_dir: Path = Path("vendor/llama.cpp")
    model_path: Path = Path("models/Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf")
    model_alias: str = "radiant-local"
    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    ctx_size: int = Field(default=65536, ge=1024)
    n_gpu_layers: int = Field(default=999, ge=0)
    n_cpu_moe: int = Field(default=0, ge=0)
    parallel: int = Field(default=2, ge=1)
    flash_attn: bool = True
    cache_type: str = "q8_0"
    extra_args: list[str] = Field(default_factory=list)
    startup_wait_secs: float = Field(default=300, gt=0)


class ProxyConfig(Section):
    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: int = Field(default=8082, ge=1, le=65535)
    concurrency: int = Field(default=2, ge=1)
    max_tokens_cap: int = Field(default=8192, ge=1, le=1048576)
    max_body_bytes: int = Field(default=32 * 1024 * 1024, ge=1)
    ping_secs: float = Field(default=5, gt=0)
    timeout_secs: float = Field(default=3600, gt=0)
    thinking: bool = False
    toolcall_fallback: bool = True
    log_bodies: bool = False


class EoccConfig(Section):
    compact_threshold: int = Field(default=48000, ge=0)
    keep_recent_turns: int = Field(default=4, ge=1)
    summary_max_tokens: int = Field(default=2048, ge=1)
    chars_per_token: float = Field(default=3, gt=0)
    token_estimator: Literal["chars", "server"] = "chars"
    ttl_hours: float = Field(default=72, gt=0)
    summary_language: Literal["en", "ja"] = "en"


class GuardConfig(Section):
    mode: Literal["on", "warn", "off"] = "on"
    allow_hosts: list[str] = Field(default_factory=list)


class ClaudeConfig(Section):
    """radiant から起動する Claude Code に渡す設定(バックエンドの起動には影響しない)。"""

    # Claude Code の --permission-mode。None なら指定せず Claude Code の既定に従う。
    # auto モードは安全判定のモデルがローカルプロキシ経由では動かず、確認が出続ける。
    permission_mode: (
        Literal["acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan"] | None
    ) = None
    # 確認なしで許可するツール(Claude Code の permissions.allow と同じ書式)。
    allowed_tools: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_tools(self):
        if any(not tool.strip() for tool in self.allowed_tools):
            raise ValueError("claude.allowed_tools に空の要素は指定できません")
        return self


class GuiConfig(Section):
    port: int = Field(default=8090, ge=1, le=65535)
    open_browser: bool = True


class Config(Section):
    root: Path = Field(default_factory=Path.cwd)
    server: ServerConfig = Field(default_factory=ServerConfig)
    proxy: ProxyConfig = Field(default_factory=ProxyConfig)
    eocc: EoccConfig = Field(default_factory=EoccConfig)
    guard: GuardConfig = Field(default_factory=GuardConfig)
    claude: ClaudeConfig = Field(default_factory=ClaudeConfig)
    gui: GuiConfig = Field(default_factory=GuiConfig)

    @model_validator(mode="after")
    def check_limits(self):
        if self.server.port == self.proxy.port:
            raise ValueError("server.port と proxy.port は別のポートにしてください")
        if self.proxy.concurrency > self.server.parallel:
            raise ValueError("proxy.concurrency は server.parallel 以下にしてください")
        if self.eocc.compact_threshold > self.server.ctx_size * 0.75:
            raise ValueError("compact_threshold は ctx_size × 0.75 以下にしてください")
        # Strata の公開資料には /apply-template・/tokenize がないため、正確な計数はできない。
        if self.server.engine == "strata" and self.eocc.token_estimator == "server":
            raise ValueError('engine = "strata" では token_estimator = "chars" にしてください')
        # GUI ポートと他のポートの重複チェック
        if self.gui.port == self.server.port:
            raise ValueError("gui.port と server.port は別のポートにしてください")
        if self.gui.port == self.proxy.port:
            raise ValueError("gui.port と proxy.port は別のポートにしてください")
        return self

    @property
    def engine_label(self) -> str:
        """エラーメッセージ・ログに出す推論サーバー名。"""
        return "Strata" if self.server.engine == "strata" else "llama-server"

    @property
    def state_dir(self) -> Path:
        return self.root / ".state"

    @property
    def server_url(self) -> str:
        return f"http://127.0.0.1:{self.server.port}"

    @property
    def proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.proxy.port}"

    def resolve(self, path: Path) -> Path:
        return (self.root / path).resolve()


def upstream_headers(config: Config, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """推論サーバーへのリクエストに付けるヘッダー。

    Strata に API キーを設定している場合だけ、環境変数 STRATA_API_KEY を Bearer で送る。
    キーを radiant.toml に書かせないのは、runtime.json や PID レコードに設定全体を
    保存しており、そこへ秘密情報を残さないため。
    """
    env = os.environ if env is None else env
    key = env.get("STRATA_API_KEY", "").strip()
    if config.server.engine == "strata" and key:
        return {"Authorization": f"Bearer {key}"}
    return {}


ALIASES = {
    ("proxy", "concurrency"): "PROXY_CONCURRENCY",
    ("guard", "mode"): "GUARD",
    ("guard", "allow_hosts"): "GUARD_ALLOW_HOSTS",
    ("eocc", "ttl_hours"): "EOCC_TTL_HOURS",
}
# 他のツールやシェル設定と衝突しやすい汎用名は、接頭辞なしの環境変数では受け付けない
# (例: MODE=production で guard.mode が上書きされ起動不能になる、MODEL_PATH で別モデルを読む)。
# これらはセクション付きの名前(SERVER_PARALLEL、GUARD_MODE 等)か ALIASES で指定する。
GENERIC_KEYS = {
    "host",
    "port",
    "mode",
    "engine",
    "backend",
    "parallel",
    "concurrency",
    "allow_hosts",
    "extra_args",
    "model_path",
    "binary_dir",
    "timeout_secs",
    "permission_mode",
    "allowed_tools",
}


def resolve_config_path(
    path: Path | str | None = None, env: Mapping[str, str] | None = None
) -> Path:
    env = os.environ if env is None else env
    return Path(path or env.get("RADIANT_CONFIG", "radiant.toml")).resolve()


def load_config(path: Path | str | None = None, env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    explicit = path is not None or "RADIANT_CONFIG" in env
    config_path = resolve_config_path(path, env)
    if explicit and not config_path.is_file():
        raise ValueError(f"設定ファイルが見つかりません: {config_path}")
    data = tomllib.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    sections = {
        "server": ServerConfig,
        "proxy": ProxyConfig,
        "eocc": EoccConfig,
        "guard": GuardConfig,
        "claude": ClaudeConfig,
        "gui": GuiConfig,
    }
    for section, cls in sections.items():
        values = data.setdefault(section, {})
        for key, field in cls.model_fields.items():
            names = [f"{section}_{key}".upper()]
            if key not in GENERIC_KEYS:
                names.append(key.upper())
            if (section, key) in ALIASES:
                names.insert(0, ALIASES[section, key])
            for name in names:
                if name not in env:
                    continue
                raw = env[name]
                if field.annotation == list[str]:
                    raw = json.loads(raw) if raw.startswith("[") else raw.split(",")
                values[key] = raw
                break
        if values.get("host", "127.0.0.1") != "127.0.0.1":
            logging.getLogger(__name__).warning("外部バインドを拒否しました: %s.host", section)
    data["root"] = config_path.parent
    return Config.model_validate(data)
