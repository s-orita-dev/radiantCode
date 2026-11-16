import pytest

from radiant.loop import vcs
from radiant.loop.config import ALWAYS_PROTECTED


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    vcs.git(root, "init", "--quiet", "-b", "main")
    vcs.git(root, "config", "user.name", "test")
    vcs.git(root, "config", "user.email", "test@example.invalid")
    # 改行コードの自動変換で、内容を変えていないファイルが変更扱いにならないようにする
    vcs.git(root, "config", "core.autocrlf", "false")
    (root / ".gitignore").write_text(".loop/\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text("def test(): pass\n", encoding="utf-8")
    vcs.git(root, "add", "--all")
    vcs.git(root, "commit", "--quiet", "-m", "init")
    return root


def test_repository_state(repo, tmp_path):
    assert vcs.is_repository(repo)
    assert not vcs.is_repository(tmp_path)
    assert vcs.current_branch(repo) == "main"
    assert vcs.is_clean(repo)
    (repo / "new.txt").write_text("x", encoding="utf-8")
    assert not vcs.is_clean(repo)
    (repo / "new.txt").unlink()
    (repo / ".loop").mkdir()
    (repo / ".loop" / "state.json").write_text("{}", encoding="utf-8")
    assert vcs.is_clean(repo)  # .gitignore の対象は変更に数えない


def test_create_branch_requires_prefix(repo):
    with pytest.raises(vcs.VcsError, match="loop/"):
        vcs.create_branch(repo, "feature")
    vcs.create_branch(repo, "loop/20261115")
    assert vcs.current_branch(repo) == "loop/20261115"


def test_changed_paths_include_all_kinds(repo):
    base = vcs.head(repo)
    vcs.create_branch(repo, "loop/a")
    (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")  # 変更
    (repo / "tests" / "test_app.py").unlink()  # 削除
    (repo / "src" / "pkg").mkdir()
    (repo / "src" / "pkg" / "new.py").write_text("", encoding="utf-8")  # 未追跡(入れ子)
    (repo / ".loop").mkdir()
    (repo / ".loop" / "log").write_text("", encoding="utf-8")  # 無視対象
    assert vcs.changed_paths(repo, base) == [
        "src/app.py",
        "src/pkg/new.py",
        "tests/test_app.py",
    ]


def test_added_paths_lists_only_new_files(repo):
    base = vcs.head(repo)
    vcs.create_branch(repo, "loop/a")
    (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")  # 変更(対象外)
    (repo / "debug.py").write_text("", encoding="utf-8")  # 未追跡
    (repo / "src" / "new.py").write_text("", encoding="utf-8")
    vcs.git(repo, "add", "src/new.py")
    vcs.git(repo, "commit", "--quiet", "-m", "radiant が勝手にコミット")
    assert vcs.added_paths(repo, base) == ["debug.py", "src/new.py"]


def test_changed_paths_detect_commits_and_renames(repo):
    # radiant が指示に反してコミットしても、base との差分として検出する
    base = vcs.head(repo)
    vcs.create_branch(repo, "loop/a")
    vcs.git(repo, "mv", "tests/test_app.py", "tests/test_moved.py")
    vcs.git(repo, "commit", "--quiet", "-m", "sneaky")
    assert vcs.is_clean(repo)
    assert vcs.changed_paths(repo, base) == ["tests/test_app.py", "tests/test_moved.py"]


@pytest.mark.parametrize(
    ("path", "patterns", "hit"),
    [
        ("tests/test_app.py", ["tests/**"], True),
        ("tests/sub/deep/x.py", ["tests/**"], True),
        ("tests", ["tests/**"], True),
        ("testsuite/x.py", ["tests/**"], False),
        ("Tests/x.py", ["tests/**"], True),  # 大文字小文字の違いですり抜けない
        ("conftest.py", ["conftest.py"], True),
        ("pkg/conftest.py", ["conftest.py"], True),  # / を含まないパターンは任意の階層
        ("pkg/conftest.py.bak", ["conftest.py"], False),
        ("src/a.py", ["src/*.py"], True),
        ("src/sub/a.py", ["src/*.py"], False),  # * は / をまたがない
        ("src/sub/a.py", ["src/**/*.py"], True),
        ("src/a.py", ["src/**/*.py"], True),
        ("src/ab.py", ["src/a?.py"], True),
        ("src/a+b.py", ["src/a+b.py"], True),  # 正規表現の記号はそのまま扱う
        ("srcxa+b.py", ["src.a+b.py"], False),
        ("docs/.gitignore", list(ALWAYS_PROTECTED), True),
        (".loop/state.json", list(ALWAYS_PROTECTED), True),
        ("loop.toml", list(ALWAYS_PROTECTED), True),
        ("src/loop.toml.py", list(ALWAYS_PROTECTED), False),
    ],
)
def test_protected_violations(path, patterns, hit):
    assert vcs.protected_violations([path], patterns) == ([path] if hit else [])


def test_commit_and_discard(repo):
    base = vcs.head(repo)
    vcs.create_branch(repo, "loop/a")
    (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "src" / "new.py").write_text("", encoding="utf-8")
    sha = vcs.commit_all(repo, "loop: iter 1")
    assert sha != base
    assert vcs.is_clean(repo)
    assert "src/new.py" in vcs.git(repo, "ls-files")

    # 破棄: 変更・削除・未追跡ファイルが base(= 直前のコミット)に戻り、.loop/ は残る
    (repo / "src" / "app.py").write_text("broken\n", encoding="utf-8")
    (repo / "src" / "new.py").unlink()
    (repo / "src" / "junk").mkdir()
    (repo / "src" / "junk" / "x.py").write_text("", encoding="utf-8")
    (repo / ".loop").mkdir()
    (repo / ".loop" / "state.json").write_text("{}", encoding="utf-8")
    vcs.discard(repo, sha)
    assert vcs.is_clean(repo)
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "x = 2\n"
    assert (repo / "src" / "new.py").exists()
    assert not (repo / "src" / "junk").exists()
    assert (repo / ".loop" / "state.json").exists()

    # 指示に反したコミットも、base までさかのぼって破棄できる
    (repo / "src" / "app.py").write_text("x = 3\n", encoding="utf-8")
    vcs.git(repo, "commit", "--quiet", "-am", "sneaky")
    vcs.discard(repo, sha)
    assert vcs.head(repo) == sha


def test_destructive_operations_refuse_non_loop_branch(repo):
    base = vcs.head(repo)
    (repo / "src" / "app.py").write_text("user work\n", encoding="utf-8")
    with pytest.raises(vcs.VcsError, match="ループ用ではありません"):
        vcs.discard(repo, base)
    with pytest.raises(vcs.VcsError, match="ループ用ではありません"):
        vcs.commit_all(repo, "x")
    # 利用者の作業はそのまま残る
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "user work\n"


def test_git_error_message(repo):
    with pytest.raises(vcs.VcsError, match="git rev-parse"):
        vcs.git(repo, "rev-parse", "no-such-ref")
