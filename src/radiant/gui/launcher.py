import logging
import os
import secrets
import shutil
import subprocess
import threading
import webbrowser
from pathlib import Path

import uvicorn

from radiant.config import Config
from radiant.gui.server import create_app
from radiant.gui.session import SdkGuiSession, build_options, scrub_parent_environment
from radiant.procman import ProcessManager

logger = logging.getLogger(__name__)


def backend_summary(manager: ProcessManager) -> dict[str, str]:
    """画面のヘッダーに出すバックエンドの状態(server / proxy が動いているか)。"""
    status = manager.status()
    return {
        name: "OK" if status.get(name, {}).get("alive") else "停止" for name in ("server", "proxy")
    }


def run_gui(config: Config, *, port: int, cwd: Path, open_browser: bool) -> int:
    # SDK は親プロセスの環境変数を子プロセスに引き継ぐため、有料バックエンドの変数を先に消す(7 章)
    scrub_parent_environment(os.environ)
    claude = shutil.which("claude")
    if not claude:
        raise RuntimeError("Claude Code がありません。公式インストーラーで導入してください")
    # SDK が求めるバージョンより古いと動かないことがあるので、調査用にログへ残す(11 章)
    version = subprocess.run(
        [claude, "--version"], capture_output=True, text=True, timeout=30, check=False
    )
    logger.info("Claude Code のバージョン: %s", version.stdout.strip())
    manager = ProcessManager(config)
    manager.start()
    token = secrets.token_urlsafe(32)
    app = create_app(
        token=token,
        port=port,
        cwd=str(cwd),
        session_factory=lambda: SdkGuiSession(build_options(config, cwd)),
        backend_status=lambda: backend_summary(manager),
    )
    url = f"http://127.0.0.1:{port}/?token={token}"
    print(f"radiant gui: {url}")
    print("Ctrl+C で止めます(バックエンドは止めません。止めるときは radiant stop)")
    if open_browser:
        # uvicorn.run は戻らないので、起動を少し待ってから別スレッドでブラウザを開く
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    # host は 127.0.0.1 固定(7 章)。access_log はクエリのトークンを出さないために切る
    uvicorn.run(app, host="127.0.0.1", port=port, access_log=False)
    return 0
