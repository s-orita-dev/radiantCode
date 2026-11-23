import pytest
from pydantic import ValidationError

from radiant import cli
from radiant.loop.config import (
    ALWAYS_PROTECTED,
    TEMPLATE,
    init_project,
    load_loop_config,
)


def write(tmp_path, text: str):
    (tmp_path / "loop.toml").write_text(text, encoding="utf-8")


def test_template_matches_defaults(tmp_path):
    # 雛形は読み込めて、内容が型の既定値と一致する(雛形と既定値のずれを防ぐ)
    write(tmp_path, TEMPLATE)
    from_template = load_loop_config(tmp_path)
    write(tmp_path, "")
    defaults = load_loop_config(tmp_path)
    assert from_template == defaults
    assert defaults.root == tmp_path.resolve()
    assert defaults.eval.builtin == "pytest"
    assert defaults.escalation.mode == "stop"
    assert defaults.state_dir == tmp_path.resolve() / ".loop"
    assert defaults.spec_path == tmp_path.resolve() / "docs/SPEC.md"


def test_custom_command_disables_builtin(tmp_path):
    write(tmp_path, '[eval]\ncommand = ["python", "eval.py"]\n')
    config = load_loop_config(tmp_path)
    assert config.eval.builtin is None
    assert config.eval.command == ["python", "eval.py"]


def test_always_protected_paths_are_added(tmp_path):
    write(tmp_path, '[guard]\nprotected = ["src/secret.py", "loop.toml"]\n')
    protected = load_loop_config(tmp_path).guard.all_protected
    assert protected[: len(ALWAYS_PROTECTED)] == list(ALWAYS_PROTECTED)
    assert protected.count("loop.toml") == 1
    assert "src/secret.py" in protected
    # 空にしても常時保護は外れない
    write(tmp_path, "[guard]\nprotected = []\n")
    assert load_loop_config(tmp_path).guard.all_protected == list(ALWAYS_PROTECTED)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[eval]\nbuiltin = "pytest"\ncommand = ["x"]\n', "同時に指定できません"),
        ("[eval]\nbuiltin = 'unknown'\n", "builtin"),
        ('[eval]\ncommand = ["python", " "]\n', "空の要素"),
        ("[eval]\npytest_command = []\n", "空にできません"),
        ("[eval]\ntimeout_secs = 0\n", "timeout_secs"),
        ('[goal]\nspec = "../outside.md"\n', "相対パス"),
        ('[goal]\nspec = "C:/abs.md"\n', "相対パス"),
        ('[guard]\nprotected = ["/etc/**"]\n', "相対パス"),
        ('[guard]\nprotected = [""]\n', "空の値"),
        ('[guard]\nimplementation_paths = ["../src/**"]\n', "implementation_paths"),
        ("[budget]\nmax_turns = 0\n", "max_turns"),
        ("[budget]\nmax_hours = -1\n", "max_hours"),
        ("[plateau]\ndecompose_after = 1\n", "retry_with_history < decompose_after"),
        ("[plateau]\npark_after = 3\n", "escalate_after < park_after"),
        ("[plateau]\nescalate_after = 3\n", "別の値"),
        ("[plateau]\nescalate_after = 1\n", "retry_with_history < escalate_after"),
        ('[escalation]\nmode = "always"\n', "mode"),
        ("[budget]\nunknown = 1\n", "unknown"),
        ("[unknown]\n", "unknown"),
    ],
)
def test_invalid_values(tmp_path, text, message):
    write(tmp_path, text)
    with pytest.raises(ValidationError, match=message):
        load_loop_config(tmp_path)


def test_decompose_before_escalate_is_allowed(tmp_path):
    # 既定は相談が先(提案 27)。分解を先にする設定も認める
    write(tmp_path, "[plateau]\nescalate_after = 3\ndecompose_after = 2\n")
    plateau = load_loop_config(tmp_path).plateau
    assert (plateau.escalate_after, plateau.decompose_after) == (3, 2)


def test_missing_config_points_to_init(tmp_path):
    with pytest.raises(ValueError, match="radiant loop init"):
        load_loop_config(tmp_path)


def test_init_creates_files_and_gitignore(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("dist/", encoding="utf-8")  # 末尾に改行がない
    done = init_project(tmp_path)
    assert (tmp_path / "loop.toml").read_text(encoding="utf-8") == TEMPLATE
    assert (tmp_path / ".loop").is_dir()
    assert (tmp_path / ".gitignore").read_text(encoding="utf-8") == "dist/\n.loop/\n"
    assert not any("git init" in line for line in done)
    load_loop_config(tmp_path)


def test_init_keeps_existing_entries_and_refuses_overwrite(tmp_path):
    (tmp_path / ".gitignore").write_text(".loop\n", encoding="utf-8")
    done = init_project(tmp_path)
    assert (tmp_path / ".gitignore").read_text(encoding="utf-8") == ".loop\n"
    assert any("git init" in line for line in done)
    with pytest.raises(ValueError, match="上書きはしません"):
        init_project(tmp_path)
    assert (tmp_path / "loop.toml").read_text(encoding="utf-8") == TEMPLATE


def test_init_rejects_missing_directory(tmp_path):
    with pytest.raises(ValueError, match="ディレクトリがありません"):
        init_project(tmp_path / "missing")


def test_cli_loop_init(tmp_path, monkeypatch, capsys):
    # radiant.toml の内容に依存しないことを確かめるため、壊れた設定を指定しておく
    broken = tmp_path / "radiant.toml"
    broken.write_text("[broken", encoding="utf-8")
    monkeypatch.setenv("RADIANT_CONFIG", str(broken))
    project = tmp_path / "app"
    project.mkdir()
    assert cli.run(["loop", "init", str(project)]) == 0
    assert (project / "loop.toml").is_file()
    assert "loop.toml" in capsys.readouterr().out
    with pytest.raises(SystemExit) as error:
        cli.run(["loop"])
    assert error.value.code == 2
    assert "radiant loop init" in cli.HELP
