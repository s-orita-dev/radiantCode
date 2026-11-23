"""切り離して起動するバックエンドのライフサイクル管理。シグナル送信前にプロセスの同一性を確認する。"""

import contextlib
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import psutil

from radiant.config import Config, upstream_headers


def private_path(path: Path):
    if os.name == "nt":
        user = psutil.Process().username()
        permission = f"{user}:(OI)(CI)F" if path.is_dir() else f"{user}:F"
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", permission],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        path.chmod(0o700 if path.is_dir() else 0o600)


def ensure_token(state_dir: Path) -> str:
    state_dir.mkdir(parents=True, exist_ok=True)
    private_path(state_dir)
    path = state_dir / "token"
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(secrets.token_urlsafe(48))
    except FileExistsError:
        pass
    private_path(path)
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise RuntimeError(".state/token が不正です。バックエンド停止後に削除してください")
    return token


def process_record(pid: int) -> dict:
    process = psutil.Process(pid)
    return {
        "pid": pid,
        "name": process.name(),
        "created": process.create_time(),
        "command": process.cmdline(),
    }


def read_record(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(value.get("pid"), int):
            return None
        return value
    except (OSError, ValueError):
        return None


def same_process(record: dict | None) -> bool:
    if not record or record.get("pid", 0) <= 0:
        return False
    try:
        process = psutil.Process(record["pid"])
        return (
            process.is_running()
            and process.status() != psutil.STATUS_ZOMBIE
            and process.name().casefold() == record["name"].casefold()
            and abs(process.create_time() - record["created"]) < 0.01
            and process.cmdline() == record["command"]
        )
    except (psutil.Error, KeyError, TypeError, ValueError):
        return False


def port_in_use(port: int) -> bool:
    with socket.socket() as sock:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def server_command(config: Config) -> list[str]:
    binary = (
        config.resolve(config.server.binary_dir)
        / config.server.backend
        / ("llama-server.exe" if os.name == "nt" else "llama-server")
    )
    for arg in config.server.extra_args:
        if arg.split("=", 1)[0] in {
            "--host",
            "--port",
            "--alias",
            "-a",
            "-c",
            "--ctx-size",
            "-np",
            "--parallel",
            "-m",
            "--model",
        }:
            raise ValueError(f"extra_args で管理対象の設定を上書きできません: {arg}")
    command = [
        str(binary),
        "-m",
        str(config.resolve(config.server.model_path)),
        "--alias",
        config.server.model_alias,
        "--host",
        "127.0.0.1",
        "--port",
        str(config.server.port),
        "--jinja",
        "-ngl",
        str(config.server.n_gpu_layers),
        # llama.cpp は全体のコンテキストを並列スロットで分割する。
        "-c",
        str(config.server.ctx_size * config.server.parallel),
        "-fa",
        "on" if config.server.flash_attn else "off",
        "--cache-type-k",
        config.server.cache_type,
        "--cache-type-v",
        config.server.cache_type,
        "-np",
        str(config.server.parallel),
    ]
    if config.server.n_cpu_moe:
        command += ["--n-cpu-moe", str(config.server.n_cpu_moe)]
    return command + config.server.extra_args


def backend_config(config: Config) -> dict:
    """起動中のバックエンドと比較する設定。

    [claude] は起動する Claude Code にだけ渡す設定なので含めない。権限モードを変えただけで
    「起動中の設定が異なります」となり、バックエンドの再起動を求めないようにするため。
    [gui] も GUI サーバーだけが使う設定なので、同じ理由で含めない。
    """
    return config.model_dump(mode="json", exclude={"claude", "gui"})


class ProcessManager:
    def __init__(self, config: Config):
        self.config = config
        self.state = config.state_dir

    @contextmanager
    def lock(self):
        self.state.mkdir(parents=True, exist_ok=True)
        path = self.state / "lifecycle.lock"
        try:
            handle = path.open("x", encoding="utf-8")
        except FileExistsError as exc:
            # 異常終了した所有者のロックで、再起動が永久にできなくならないようにする。
            if same_process(read_record(path)):
                raise RuntimeError("別の radiant が起動・停止処理を実行しています") from exc
            if time.time() - path.stat().st_mtime < 10:
                raise RuntimeError(
                    "起動・停止ロックを取得できません。数秒後に再実行してください"
                ) from exc
            path.unlink()
            handle = path.open("x", encoding="utf-8")
        try:
            with handle:
                json.dump(process_record(os.getpid()), handle)
            yield
        finally:
            path.unlink(missing_ok=True)

    def pid_path(self, name: str) -> Path:
        return self.state / f"{name}.pid"

    @property
    def attached(self) -> bool:
        """推論サーバーを radiant が管理せず、起動済みのものに接続するか。"""
        return self.config.server.engine == "strata"

    def _external_health(self, timeout: float = 3) -> int | None:
        """接続先の /health のステータスコード。接続できなければ None。"""
        try:
            with httpx.Client(trust_env=False, timeout=timeout) as client:
                return client.get(
                    self.config.server_url + "/health", headers=upstream_headers(self.config)
                ).status_code
        except httpx.HTTPError:
            return None

    def status(self) -> dict:
        result = {}
        for name, port in (("server", self.config.server.port), ("proxy", self.config.proxy.port)):
            record = read_record(self.pid_path(name))
            result[name] = {
                "pid": record.get("pid") if record else None,
                "alive": same_process(record),
                "port": port,
            }
        if self.attached:
            # PID は Strata 側の管理なので持たない。生存は /health の応答で判定する。
            # ただし radiant が起動した llama-server が残っていると、その応答を Strata と
            # 取り違えるため、その場合は alive にせず理由を表示する。
            llama_running = result["server"]["alive"]
            health = self._external_health()
            result["server"] = {
                "engine": "strata",
                "managed": False,
                "pid": None,
                "alive": health == 200 and not llama_running,
                "health_status": health,
                "port": self.config.server.port,
            }
            if llama_running:
                result["server"]["error"] = (
                    "radiant が起動した llama-server が動いています。"
                    "radiant stop を実行してください"
                )
        return result

    def _spawn(self, name: str, command: list[str]):
        logs = self.state / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        kwargs = {
            "cwd": self.config.root,
            "stdin": subprocess.DEVNULL,
            "env": {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.DETACHED_PROCESS
                | subprocess.CREATE_NO_WINDOW
            )
        else:
            kwargs["start_new_session"] = True
        with (logs / f"{name}.log").open("ab") as output:
            child = subprocess.Popen(command, stdout=output, stderr=output, **kwargs)
        try:
            record = process_record(child.pid)
            record["config"] = backend_config(self.config)
            self.pid_path(name).write_text(json.dumps(record), encoding="utf-8")
        except BaseException:
            child.terminate()
            child.wait(timeout=10)
            raise

    def _wait_health(self, name: str, url: str):
        deadline = time.monotonic() + self.config.server.startup_wait_secs
        with httpx.Client(trust_env=False, timeout=2) as client:
            while time.monotonic() < deadline:
                if not same_process(read_record(self.pid_path(name))):
                    raise RuntimeError(
                        f"{name} が終了しました。.state/logs/{name}.log を確認してください"
                    )
                try:
                    response = client.get(url)
                    if response.status_code == 200:
                        if name == "proxy" and not self._proxy_authenticated(client):
                            raise RuntimeError(
                                "proxy の認証が一致しません。radiant stop 後に再起動してください"
                            )
                        return
                except httpx.HTTPError:
                    pass
                time.sleep(0.25)
        raise RuntimeError(f"{name} の起動がタイムアウトしました。ログを確認してください")

    def _wait_attached(self):
        """起動済みの Strata が応答するまで待つ。

        起動していない(接続拒否)場合は待たずにエラーにする。利用者が起動し忘れたときに
        startup_wait_secs(既定 300 秒)も待たせないため。読み込み中(503 等)だけ待つ。
        """
        deadline = time.monotonic() + self.config.server.startup_wait_secs
        while True:
            status = self._external_health()
            if status == 200:
                return
            if status is None:
                raise RuntimeError(
                    f"{self.config.engine_label} に接続できません"
                    f"(127.0.0.1:{self.config.server.port})。"
                    "Strata を起動し、radiant.toml の server.port を Strata のポートに"
                    "合わせてください"
                )
            if status in {401, 403}:
                raise RuntimeError(
                    "Strata が認証を拒否しました。環境変数 STRATA_API_KEY を確認してください"
                )
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"{self.config.engine_label} の準備がタイムアウトしました(/health = {status})"
                )
            time.sleep(0.5)

    def _proxy_authenticated(self, client) -> bool:
        token = (self.state / "token").read_text(encoding="utf-8").strip()
        response = client.get(
            self.config.proxy_url + "/v1/models", headers={"Authorization": f"Bearer {token}"}
        )
        return response.status_code == 200

    def start(self):
        with self.lock():
            ensure_token(self.state)
            started = []
            try:
                for name, url, port in (
                    ("server", self.config.server_url + "/health", self.config.server.port),
                    ("proxy", self.config.proxy_url + "/healthz", self.config.proxy.port),
                ):
                    record = read_record(self.pid_path(name))
                    if name == "server" and self.attached:
                        # llama-server を起動したまま engine を切り替えると、同じポートの
                        # llama-server を Strata と誤認して接続してしまうため止めてもらう。
                        if same_process(record):
                            raise RuntimeError(
                                "radiant が起動した llama-server が動いています。"
                                "radiant stop 後に再実行してください"
                            )
                        self._wait_attached()
                        continue
                    if same_process(record):
                        if record.get("config") != backend_config(self.config):
                            raise RuntimeError(
                                "起動中の設定が異なります。radiant stop 後に再起動してください"
                            )
                        self._wait_health(name, url)
                        continue
                    if port_in_use(port):
                        raise RuntimeError(f"ポート {port} は別のプロセスが使用しています")
                    if name == "server":
                        command = server_command(self.config)
                        if not Path(command[0]).is_file():
                            raise RuntimeError(
                                "llama-server がありません。scripts/setup.ps1 を実行してください"
                            )
                        if not self.config.resolve(self.config.server.model_path).is_file():
                            raise RuntimeError(
                                "GGUF モデルがありません。model_path を確認してください"
                            )
                    else:
                        runtime = self.state / "runtime.json"
                        runtime.write_text(self.config.model_dump_json(), encoding="utf-8")
                        command = [
                            sys.executable,
                            "-m",
                            "radiant.proxy.app",
                            "--runtime",
                            str(runtime),
                        ]
                    self._spawn(name, command)
                    started.append(name)
                    self._wait_health(name, url)
            except BaseException:
                for name in reversed(started):
                    self._stop_one(name)
                raise

    def _stop_one(self, name: str):
        path = self.pid_path(name)
        record = read_record(path)
        if not same_process(record):
            path.unlink(missing_ok=True)
            return
        pid = record["pid"]
        # DETACHED_PROCESS で起動した llama-server はコンソールを持たないため、
        # CTRL_BREAK_EVENT(GenerateConsoleCtrlEvent)は届かない。送っても毎回 5 秒待って
        # 強制終了になるだけなので、Windows では待たずに taskkill する。
        # llama-server は終了時に保存すべき状態を持たないため、強制終了で問題ない。
        graceful = name == "proxy" or os.name != "nt"
        if name == "proxy":
            try:
                # radiant.toml が変わっていても、起動時に記録したポートの proxy を停止する。
                port = record["config"]["proxy"]["port"]
                token = (self.state / "token").read_text(encoding="utf-8").strip()
                with httpx.Client(trust_env=False, timeout=2) as client:
                    client.post(
                        f"http://127.0.0.1:{port}/admin/shutdown",
                        headers={"Authorization": f"Bearer {token}"},
                    )
            except (httpx.HTTPError, OSError, KeyError):
                pass
        elif graceful:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + (5 if graceful else 0)
        while same_process(record) and time.monotonic() < deadline:
            time.sleep(0.1)
        if same_process(record):
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            else:
                process = psutil.Process(pid)
                for child in process.children(recursive=True):
                    child.kill()
                process.kill()
            with contextlib.suppress(psutil.NoSuchProcess):
                psutil.Process(pid).wait(timeout=10)
        path.unlink(missing_ok=True)

    def stop(self):
        # 停止対象は PID レコードがあるプロセスだけ。接続方式の Strata は記録しないので、
        # radiant stop で利用者の Strata が止まることはない。
        with self.lock():
            for name in ("proxy", "server"):
                self._stop_one(name)


# 引き継いだプロバイダー設定で、有料のクラウドバックエンドへ接続されないようにする。
PAID_BACKEND_KEYS = (
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)


def claude_environment(config: Config, token: str) -> dict[str, str]:
    env = dict(os.environ)
    # 引き継いだプロバイダー設定で、有料のクラウドバックエンドへ接続されないようにする。
    for key in PAID_BACKEND_KEYS:
        env.pop(key, None)
    env.update(
        ANTHROPIC_BASE_URL=config.proxy_url,
        ANTHROPIC_AUTH_TOKEN=token,
        ANTHROPIC_MODEL="radiant-local",
        API_TIMEOUT_MS="3600000",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        CLAUDE_CODE_MAX_CONTEXT_TOKENS=str(config.server.ctx_size),
        CLAUDE_CODE_MAX_OUTPUT_TOKENS=str(config.proxy.max_tokens_cap),
    )
    for family in ("HAIKU", "SONNET", "OPUS", "FABLE"):
        env[f"ANTHROPIC_DEFAULT_{family}_MODEL"] = "radiant-local"
    return env


# 利用者がコマンドラインで権限モードを指定した場合は、そちらを優先する。
PERMISSION_FLAGS = ("--permission-mode", "--dangerously-skip-permissions")


def _has_option(args: list[str], names: tuple[str, ...]) -> bool:
    return any(arg == name or arg.startswith(name + "=") for arg in args for name in names)


def claude_arguments(config: Config, args: list[str]) -> list[str]:
    """radiant.toml の [claude] を Claude Code の引数に変換し、利用者の引数の前に付ける。"""
    extra = []
    if config.claude.permission_mode and not _has_option(args, PERMISSION_FLAGS):
        extra += ["--permission-mode", config.claude.permission_mode]
    if config.claude.allowed_tools:
        if _has_option(args, ("--settings",)):
            # --settings を重ねて渡したときの扱いが保証されないため、利用者の指定を優先する。
            print(
                "radiant: --settings が指定されたため claude.allowed_tools は適用しません",
                file=sys.stderr,
            )
        else:
            # --allowedTools は値を複数取るため、後ろのプロンプト引数を飲み込むおそれがある。
            # 値を1つだけ取る --settings で permissions.allow として渡す。
            allow = {"permissions": {"allow": config.claude.allowed_tools}}
            extra += ["--settings", json.dumps(allow, ensure_ascii=False)]
    return [*extra, *args]
