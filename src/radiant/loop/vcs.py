"""ループで使う git 操作と保護パスの検査(docs/LOOP_PLAN.md 5.3、5.4)。

`git reset --hard` / `git clean` による破棄は、ループ専用ブランチ(loop/ で始まる)上で
のみ実行する。実行のたびに現在のブランチを確認し、利用者のブランチを壊さないようにする。
"""

import re
import subprocess
from pathlib import Path

BRANCH_PREFIX = "loop/"


class VcsError(RuntimeError):
    pass


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise VcsError(f"git {' '.join(args)} が失敗しました: {message}")
    return result.stdout.decode("utf-8", errors="replace")


def _split_z(output: str) -> list[str]:
    return [item for item in output.split("\0") if item]


def is_repository(root: Path) -> bool:
    try:
        return git(root, "rev-parse", "--is-inside-work-tree").strip() == "true"
    except VcsError:
        return False


def current_branch(root: Path) -> str:
    # detached HEAD の場合は空文字を返す
    return git(root, "branch", "--show-current").strip()


def head(root: Path) -> str:
    return git(root, "rev-parse", "HEAD").strip()


def is_clean(root: Path) -> bool:
    """未コミットの変更と未追跡ファイルがないか(.gitignore の対象は除く)。"""
    return not git(root, "status", "--porcelain", "--untracked-files=all").strip()


def create_branch(root: Path, name: str):
    if not name.startswith(BRANCH_PREFIX):
        raise VcsError(f"ループ用のブランチ名は {BRANCH_PREFIX} で始めてください: {name}")
    git(root, "switch", "-c", name)


def ensure_loop_branch(root: Path) -> str:
    branch = current_branch(root)
    if not branch.startswith(BRANCH_PREFIX):
        raise VcsError(
            f"現在のブランチ({branch or 'detached HEAD'})はループ用ではありません。"
            "利用者の作業を壊さないよう、操作を中止します"
        )
    return branch


def changed_paths(root: Path, base: str) -> list[str]:
    """base コミットから見て、変更・追加・削除されたパス(区切りは /)。

    radiant が指示に反してコミットした場合も検出できるよう、HEAD ではなく base と
    作業ツリーを比較する。リネームは削除と追加の両方として扱う。
    """
    tracked = _split_z(git(root, "diff", "--name-only", "--no-renames", "-z", base))
    untracked = _split_z(git(root, "ls-files", "--others", "--exclude-standard", "-z"))
    return sorted(set(tracked) | set(untracked))


def _glob_regex(pattern: str) -> re.Pattern:
    """glob を正規表現に変換する。

    - `**` は / を含む任意の文字列、`*` と `?` は / を含まない
    - `dir/**` は dir 自体にも一致する
    - / を含まないパターン(例: conftest.py)は、.gitignore と同様に任意の階層の名前に一致する
    - 大文字小文字は区別しない。Windows のファイルシステムは区別しないため、
      Tests/x.py のような書き方で保護をすり抜けられないようにする(保護を広げる側に倒す)
    """
    pattern = pattern.replace("\\", "/").strip("/")
    anywhere = "/" not in pattern
    regex = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("/**", i) and i + 3 == len(pattern):
            regex += "(?:/.*)?"
            i += 3
        elif pattern.startswith("**/", i):
            regex += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            regex += ".*"
            i += 2
        elif pattern[i] == "*":
            regex += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            regex += "[^/]"
            i += 1
        else:
            regex += re.escape(pattern[i])
            i += 1
    prefix = "(?:.*/)?" if anywhere else ""
    return re.compile(f"{prefix}{regex}", re.IGNORECASE)


def matching_paths(paths: list[str], patterns: list[str]) -> list[str]:
    """glob のいずれかに一致したパスを返す。"""
    compiled = [_glob_regex(pattern) for pattern in patterns]
    return [path for path in paths if any(regex.fullmatch(path) for regex in compiled)]


def protected_violations(paths: list[str], patterns: list[str]) -> list[str]:
    """保護パスに一致した変更パスを返す。"""
    return matching_paths(paths, patterns)


def added_paths(root: Path, base: str) -> list[str]:
    """base コミットになく、作業ツリーに新しく作られたファイル(区切りは /)。"""
    existing = set(_split_z(git(root, "ls-tree", "-r", "--name-only", "-z", base)))
    return [
        path
        for path in changed_paths(root, base)
        if path not in existing and (root / path).is_file()
    ]


def commit_all(root: Path, message: str) -> str:
    """作業ツリーの変更をすべてコミットし、コミットの SHA を返す。"""
    ensure_loop_branch(root)
    git(root, "add", "--all")
    git(root, "commit", "--quiet", "-m", message)
    return head(root)


def uncommit(root: Path, base: str):
    """base 以降のコミットを取り消し、内容は作業ツリーの変更として残す。

    radiant が指示に反してコミットした場合に使う。採用時はループが 1 つのコミットに
    まとめ直し、不採用時は discard で破棄できるようにするため。
    """
    ensure_loop_branch(root)
    if head(root) != base:
        git(root, "reset", "--quiet", "--soft", base)


def discard(root: Path, base: str):
    """作業ツリーを base コミットの状態に戻す。

    `git clean -fd` は -x を付けないため、.gitignore の対象(.loop/ を含む)は消さない。
    """
    ensure_loop_branch(root)
    git(root, "reset", "--quiet", "--hard", base)
    git(root, "clean", "--quiet", "-fd")
