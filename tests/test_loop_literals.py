"""決め打ちの検出(radiant.loop.literals)のテスト。"""

import pytest

from radiant.loop import vcs
from radiant.loop.literals import hardcoded_literals, string_literals

PROTECTED = ["tests/**"]

CASES = r"""CASES = [
    ("[radiant](https://example.com)\n", "<p><a href=\"x\">r</a></p>\n"),
    ("***\n", "<hr />\n"),
]
"""


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    vcs.git(root, "init", "--quiet", "-b", "main")
    vcs.git(root, "config", "user.name", "test")
    vcs.git(root, "config", "user.email", "test@example.invalid")
    vcs.git(root, "config", "core.autocrlf", "false")
    (root / "tests" / "cases.py").write_text(CASES, encoding="utf-8")
    (root / "src" / "app.py").write_text('OLD = "already existing literal"\n', encoding="utf-8")
    vcs.git(root, "add", "--all")
    vcs.git(root, "commit", "--quiet", "-m", "init")
    return root


def test_string_literals_strips_and_skips_short_values():
    source = 'a = "  long enough value  "\nb = "<hr />"\nc = f"x{a}"\n'
    assert string_literals(source) == {"long enough value"}
    assert string_literals("def broken(:\n") == set()


def detect(repo, source: str, path: str = "src/app.py") -> list[str]:
    (repo / path).write_text(source, encoding="utf-8")
    base = vcs.head(repo)
    return hardcoded_literals(repo, base, vcs.changed_paths(repo, base), PROTECTED)


def test_detects_test_input_written_into_implementation(repo):
    source = (
        'OLD = "already existing literal"\n'
        'if t.strip() == "[radiant](https://example.com)":\n'
        "    pass\n"
    )
    assert detect(repo, source) == ["[radiant](https://example.com)"]


def test_detects_in_new_untracked_file(repo):
    found = detect(repo, r"""X = '<p><a href="x">r</a></p>\n'""" + "\n", path="src/new.py")
    assert found == ['<p><a href="x">r</a></p>']


def test_ignores_fragments_short_values_and_existing_literals(repo):
    # 期待値の断片、短い値(<hr />)、試行前からあるリテラルは決め打ちとみなさない
    source = 'OLD = "already existing literal"\nA = "</a></p>"\nB = "<hr />\\n"\n'
    assert detect(repo, source) == []


def test_ignores_changes_inside_protected_paths(repo):
    # 保護パスの変更は保護違反として別に扱う
    source = 'X = "[radiant](https://example.com)"\n'
    assert detect(repo, source, path="tests/new.py") == []
