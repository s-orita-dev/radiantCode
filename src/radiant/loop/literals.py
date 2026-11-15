"""テストの値の決め打ちの検出(docs/LOOP_PLAN.md 5.3)。

L5 の実地試験で、radiant が `if text.strip() == '[radiant](https://example.com)':` のように
テストの入力そのものを条件にして期待値を返し、点数だけを上げる変更が採用された。
これを防ぐため、試行で新たに追加された文字列リテラルのうち、保護されたテストファイルの
文字列リテラルと(前後の空白を除いて)完全に一致するものを決め打ちとみなす。

- 部分一致ではなく完全一致にする。実装が出力の断片(`</code></pre>` など)を書くのは
  正当なので、断片がテストの期待値に含まれるだけでは決め打ちとみなさない。
- 短いリテラル(`*` や `<hr />` など)は正当な実装にも現れるため対象外にする。
- 対象は Python のファイルだけ。構文エラーのファイルは評価で不合格になるので無視する。
"""

import ast
import logging
import subprocess
from pathlib import Path

from radiant.loop import vcs

logger = logging.getLogger(__name__)

# この長さ未満(前後の空白を除く)のリテラルは、正当な実装にも現れやすいので対象外
MIN_LITERAL_LENGTH = 8


def string_literals(source: str) -> set[str]:
    """ソースに含まれる文字列リテラル(前後の空白を除いたもの)。構文エラーなら空集合。"""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    values = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value.strip()
            if len(value) >= MIN_LITERAL_LENGTH:
                values.add(value)
    return values


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _read_at(root: Path, base: str, path: str) -> str:
    """base コミット時点のファイルの内容。存在しなければ空文字列。"""
    result = subprocess.run(
        ["git", "show", f"{base}:{path}"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.stdout if result.returncode == 0 else ""


def protected_literals(root: Path, protected: list[str]) -> set[str]:
    """保護されたパスにある Python ファイル(テストなど)の文字列リテラル。"""
    tracked = vcs.git(root, "ls-files", "-z").split("\0")
    paths = [p for p in tracked if p.endswith(".py")]
    values: set[str] = set()
    for path in vcs.protected_violations(paths, protected):
        values |= string_literals(_read(root / path))
    return values


def hardcoded_literals(
    root: Path, base: str, changed: list[str], protected: list[str]
) -> list[str]:
    """変更されたファイルで新たに追加された、テストの値と一致するリテラル(決め打ち)。"""
    candidates = [
        path
        for path in changed
        if path.endswith(".py") and not vcs.protected_violations([path], protected)
    ]
    if not candidates:
        return []
    tests = protected_literals(root, protected)
    if not tests:
        return []
    found: set[str] = set()
    for path in candidates:
        added = string_literals(_read(root / path)) - string_literals(_read_at(root, base, path))
        found |= added & tests
    return sorted(found)
