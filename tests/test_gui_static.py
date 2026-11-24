import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from radiant.gui.protocol import AssistantTextMessage, ResultMessage
from radiant.gui.server import create_app


class MockGuiSession:
    """テスト用の擬似GuiSession"""

    def __init__(self):
        self.closed = False

    async def send(self, text: str):
        # テスト用に固定のメッセージをyield
        yield AssistantTextMessage(text="mock assistant response")
        yield ResultMessage(duration_ms=100, usage=None)

    async def interrupt(self):
        pass

    def answer_permission(self, request_id: str, allow: bool):
        pass

    async def close(self):
        self.closed = True


@pytest.fixture
def static_dir():
    # このテストファイルのディレクトリを基準にstaticディレクトリを取得
    return Path(__file__).parent.parent / "src" / "radiant" / "gui" / "static"


@pytest.fixture
def test_client():
    app = create_app(
        token="test-token",
        port=8090,
        session_factory=lambda: MockGuiSession(),
        backend_status=lambda: {"status": "ok"},
    )
    return TestClient(app)


@pytest.mark.parametrize(
    "element_id",
    [
        "cwd",
        "backend",
        "elapsed",
        "new-session",
        "banner",
        "log",
        "input-form",
        "input",
        "send",
        "interrupt",
        "permission-dialog",
        "permission-tool",
        "permission-input",
        "permission-allow",
        "permission-deny",
    ],
)
def test_index_html_has_all_ids(static_dir, element_id):
    index_html = static_dir / "index.html"
    assert index_html.exists(), f"{index_html} が存在しません"

    content = index_html.read_text(encoding="utf-8")
    # id属性を持つ要素を検索
    pattern = rf'id=["\']{element_id}["\']'
    assert re.search(pattern, content), f'index.html に id="{element_id}" が含まれていません'


def test_index_html_references_css_and_js(static_dir):
    index_html = static_dir / "index.html"
    assert index_html.exists(), f"{index_html} が存在しません"

    content = index_html.read_text(encoding="utf-8")
    # style.css と app.js の参照を確認
    assert '<link rel="stylesheet" href="style.css">' in content
    assert '<script src="app.js"></script>' in content


def test_static_files_exist(static_dir):
    files_to_check = ["index.html", "app.js", "style.css"]
    for filename in files_to_check:
        file_path = static_dir / filename
        assert file_path.exists(), f"{filename} が存在しません"


def test_no_external_urls_in_static_files(static_dir):
    files_to_check = ["index.html", "app.js", "style.css"]
    for filename in files_to_check:
        file_path = static_dir / filename
        content = file_path.read_text(encoding="utf-8")
        # http:// または https:// が含まれていないことを確認
        assert "http://" not in content, f"{filename} に http:// が含まれています"
        assert "https://" not in content, f"{filename} に https:// が含まれています"


def test_app_js_no_xss_vulnerabilities(static_dir):
    app_js = static_dir / "app.js"
    assert app_js.exists(), f"{app_js} が存在しません"

    content = app_js.read_text(encoding="utf-8")
    # XSS 対策のための禁止語を確認
    forbidden_patterns = [
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
    ]
    for pattern in forbidden_patterns:
        assert pattern not in content, f"app.js に禁止されたパターン '{pattern}' が含まれています"


def test_static_files_accessible_via_api(test_client):
    # GET /app.js と GET /style.css が 200 を返すことを確認
    response = test_client.get("/app.js")
    assert response.status_code == 200, "GET /app.js が 200 を返しません"

    response = test_client.get("/style.css")
    assert response.status_code == 200, "GET /style.css が 200 を返しません"


@pytest.mark.parametrize(
    "message_type",
    [
        # サーバー → ブラウザ(6.2 章)
        "status",
        "assistant_text",
        "tool_use",
        "tool_result",
        "permission_request",
        "result",
        "error",
        # ブラウザ → サーバー(6.1 章)
        "user_message",
        "permission_response",
        "interrupt",
        "new_session",
    ],
)
def test_app_js_handles_message_type(static_dir, message_type):
    """app.js がプロトコルのすべての type を扱っている"""
    content = (static_dir / "app.js").read_text(encoding="utf-8")
    assert f'"{message_type}"' in content


def test_app_js_uses_text_content_and_ime_guard(static_dir):
    """文字列は textContent で入れ、変換確定の Enter では送信しない"""
    content = (static_dir / "app.js").read_text(encoding="utf-8")
    assert "textContent" in content
    assert "isComposing" in content
