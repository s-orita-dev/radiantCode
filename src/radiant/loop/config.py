"""対象プロジェクトの loop.toml の型と読み込み(docs/LOOP_PLAN.md 4.2)。

radiant.toml と違い、環境変数による上書きは行わない。ループの設定は対象プロジェクトに
固定されたもので、実行環境によって採点方法や保護パスが変わるのを避けるため。
"""

import tomllib
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import Field, model_validator

from radiant.config import Section

CONFIG_NAME = "loop.toml"
STATE_DIR_NAME = ".loop"
# 設定に関係なく常に保護するパス。ループ自身の設定・状態・生成物を radiant に書き換えさせない。
# .gitignore も含める。radiant が無視対象を増やすと、作ったファイルが差分に現れず保護の検査を
# すり抜けるうえ、破棄時の git clean(-x なし)でも消えずに次の試行へ持ち越されるため。
ALWAYS_PROTECTED = (CONFIG_NAME, f"{STATE_DIR_NAME}/**", "PROGRESS.md", ".gitignore")


def _check_relative(value: str, label: str) -> str:
    """プロジェクト内を指す相対パス(区切りは /)であることを確認する。"""
    if not value.strip():
        raise ValueError(f"{label} に空の値は指定できません")
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or ":" in value or ".." in path.parts:
        raise ValueError(f"{label} はプロジェクト内の相対パスにしてください: {value}")
    return value


class GoalConfig(Section):
    spec: str = "docs/SPEC.md"

    @model_validator(mode="after")
    def check_spec(self):
        _check_relative(self.spec, "goal.spec")
        return self


class EvalConfig(Section):
    # builtin と command はどちらか一方だけを指定する。両方とも省略したら builtin = "pytest"。
    builtin: Literal["pytest"] | None = None
    pytest_command: list[str] = Field(default_factory=lambda: ["uv", "run", "pytest"])
    command: list[str] = Field(default_factory=list)
    timeout_secs: float = Field(default=600, gt=0)
    # 非公開の評価(任意)。出力形式は command と同じ JSON。radiant への指示には含めず、
    # 項目が後退した変更を採用しない(決め打ちなど、汎化していない変更を防ぐ)。
    # 評価項目は radiant が読めないよう、プロジェクトの外に置くことを想定している。
    holdout_command: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def default_builtin(cls, data):
        # どちらも省略された場合だけ同梱の pytest 評価器を使う。after で代入すると
        # validate_assignment により検証が再実行されるため、入力の段階で補う。
        if isinstance(data, dict) and "builtin" not in data and not data.get("command"):
            return {**data, "builtin": "pytest"}
        return data

    @model_validator(mode="after")
    def check_method(self):
        if self.builtin is not None and self.command:
            raise ValueError("eval.builtin と eval.command は同時に指定できません")
        if self.builtin is None and not self.command:
            raise ValueError("eval.builtin か eval.command のどちらかを指定してください")
        for name in ("pytest_command", "command", "holdout_command"):
            if any(not part.strip() for part in getattr(self, name)):
                raise ValueError(f"eval.{name} に空の要素は指定できません")
        if not self.pytest_command:
            raise ValueError("eval.pytest_command は空にできません")
        return self


class LoopGuardConfig(Section):
    protected: list[str] = Field(
        default_factory=lambda: ["tests/**", "conftest.py", "pyproject.toml"]
    )
    # 保護パスの Python ファイルにある文字列リテラルを、実装にそのまま書いた変更を
    # 決め打ちとして採用しない(literals.py)
    forbid_test_literals: bool = True
    # 実装を書くパス(glob)。空なら制限しない。設定すると、試行で新しく作られたファイルのうち
    # ここにも保護パスにも一致しないもの(デバッグ用スクリプトなど)を評価の前に捨て、
    # 決め打ちの検出もここに一致するファイルだけを対象にする
    implementation_paths: list[str] = Field(default_factory=list)
    # Edit の old_string の上限(文字数)。超える Edit は拒否し、小さく分けさせる(edit_hook.py)。
    # 0 なら制限しない(フックを使わない)
    max_edit_chars: int = Field(default=3000, ge=0)

    @model_validator(mode="after")
    def check_paths(self):
        for pattern in self.protected:
            _check_relative(pattern, "guard.protected")
        for pattern in self.implementation_paths:
            _check_relative(pattern, "guard.implementation_paths")
        return self

    @property
    def all_protected(self) -> list[str]:
        """設定値に常時保護のパスを加えたもの(重複は除く)。"""
        return list(dict.fromkeys([*ALWAYS_PROTECTED, *self.protected]))


class BudgetConfig(Section):
    # L5 では第 6 回以降、15 分で回した。長い試行は大きな Edit の書き写しに時間を使っていた
    iteration_timeout_secs: float = Field(default=900, gt=0)
    max_turns: int = Field(default=80, ge=1)
    max_iterations: int = Field(default=0, ge=0)  # 0 = 無制限
    max_hours: float = Field(default=0, ge=0)  # 0 = 無制限


class PlateauConfig(Section):
    # 既定は 1 / 3 / 2 / 6。L5 第 6・7 回で、早めに分解・相談するほうが停滞が短く点数も高かった
    # (第 5 回の 2 / 4 / 6 では、相談までに約 1 時間 10 分かかった)。
    # 第 11 回以降は相談を分解より先にし、相談した項目はほぼ次の試行で通った(L5 の終わりに既定化)
    retry_with_history: int = Field(default=1, ge=1)
    decompose_after: int = Field(default=3, ge=1)
    escalate_after: int = Field(default=2, ge=1)
    # L5 第 17・20 回では、相談しても通らない項目(backslash_escape)に約 1 時間かかった。
    # 第 20 回は保留の後の再挑戦で通ったので、早めに保留にして他の項目に時間を回す(提案 52)
    park_after: int = Field(default=6, ge=1)
    # 保留と再挑戦があるので、6 時間程度回す前提で少し長めにする(L5 では 30 で回した)
    stall_iterations: int = Field(default=30, ge=1)
    # 保留中の項目に再挑戦させる間隔(他の項目の採用回数)と、再挑戦の回数の上限
    retry_parked_every: int = Field(default=3, ge=1)
    retry_parked_max: int = Field(default=2, ge=0)
    # 時間切れの試行を何回分の失敗として数えるか。時間切れは制限時間をまるごと使い、
    # 点数も手がかりも残さないので、打開レベルを早く上げる(L5 第 6 回で計約 1 時間を失った)
    timeout_failures: int = Field(default=2, ge=1)

    @model_validator(mode="after")
    def check_order(self):
        # 別の方法(レベル 1)が最初で、保留(レベル 4)が最後という前提。崩れると、
        # 例えば分解する前に保留になり、打開策が試されないまま項目が放置される。
        # 分解(レベル 2)と相談(レベル 3)は、どちらを先にしてもよい。L5 第 10 回で、
        # 相談した項目は相談から 0〜1 試行で通り、分解の直後に通った項目は 9 項目中 2 項目だった。
        # 同じ値は、どちらが先かが分かりにくいため認めない。
        first, last = self.retry_with_history, self.park_after
        middle = (self.decompose_after, self.escalate_after)
        if any(not first < value < last for value in middle) or middle[0] == middle[1]:
            raise ValueError(
                "plateau は retry_with_history < decompose_after < park_after、"
                "retry_with_history < escalate_after < park_after にし、"
                "decompose_after と escalate_after は別の値にしてください"
            )
        return self


class EscalationConfig(Section):
    # 初版の既定は stop。claude は利用者の Claude の利用枠を消費するため、明示的に選ばせる。
    mode: Literal["stop", "claude", "off"] = "stop"
    max_calls: int = Field(default=5, ge=0)
    # 1 時間あたりの相談の回数(0 = 制限なし)。経過時間 h 時間目(0 始まり)までの累計を
    # (h + 1) × この値までにする。使わなかった分は持ち越す。長時間の実行で前半に上限を
    # 使い切らないようにするため(L5 第 8 回では 5 時間目に上限に達し、残りは停滞した)
    max_calls_per_hour: int = Field(default=0, ge=0)
    model: str = ""  # mode = "claude" で使うモデル。空なら Claude Code の既定


class LoopConfig(Section):
    root: Path
    goal: GoalConfig = Field(default_factory=GoalConfig)
    eval: EvalConfig = Field(default_factory=EvalConfig)
    guard: LoopGuardConfig = Field(default_factory=LoopGuardConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    plateau: PlateauConfig = Field(default_factory=PlateauConfig)
    escalation: EscalationConfig = Field(default_factory=EscalationConfig)

    @property
    def state_dir(self) -> Path:
        return self.root / STATE_DIR_NAME

    @property
    def spec_path(self) -> Path:
        return self.root / self.goal.spec


def load_loop_config(project_dir: Path | str) -> LoopConfig:
    root = Path(project_dir).resolve()
    path = root / CONFIG_NAME
    if not path.is_file():
        raise ValueError(f"{path} がありません。radiant loop init で作成してください")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    data["root"] = root
    return LoopConfig.model_validate(data)


TEMPLATE = """\
# radiant loop の設定(docs/LOOP_PLAN.md 4.2)。
# このファイルはループ中は保護され、radiant は変更できない。

[goal]
spec = "docs/SPEC.md"                 # 仕様書。毎回の指示でパスを渡す

[eval]
# 採点方法。builtin と command はどちらか一方を指定する
builtin = "pytest"                    # 同梱評価器。pytest の結果をテストケース単位で採点する
pytest_command = ["uv", "run", "pytest"]   # --junitxml は radiant が付ける
# command = ["python", "eval.py"]     # 独自の評価コマンド。最後の行に採点 JSON を出す
timeout_secs = 600
# holdout_command = ["python", "../holdout/eval.py"]  # 非公開の評価(任意)。出力は command と同じ
#                                     # JSON。項目が後退した変更を採用しない。プロジェクトの外に置く

[guard]
# 変更すると試行が失格になるパス(glob)。
# loop.toml / .loop/** / PROGRESS.md / .gitignore は常に保護される
protected = ["tests/**", "conftest.py", "pyproject.toml"]
# 保護パスの .py にある文字列をそのまま実装に書く変更(決め打ち)を採用しない
forbid_test_literals = true
# 実装を書くパス(glob)。設定すると、それ以外に新しく作られたファイル(デバッグ用など)は
# 評価の前に捨てる。空なら制限しない
# implementation_paths = ["src/**"]
# Edit の old_string の上限(文字数)。超える Edit は拒否し、小さく分けさせる。0 なら制限しない
max_edit_chars = 3000

[budget]
iteration_timeout_secs = 900          # 1 試行の制限時間
max_turns = 80                        # 1 試行あたりの Claude Code のターン数
max_iterations = 0                    # 0 = 無制限
max_hours = 0                         # 0 = 無制限

[plateau]
# 同じ項目の連続失敗回数で、打開レベルを上げる(retry_with_history が最小、park_after が最大)
retry_with_history = 1                # レベル 1: 失敗した方法を示し、別の方法を強制
decompose_after = 3                   # レベル 2: 調査専用の試行でタスクを分解(相談の後)
escalate_after = 2                    # レベル 3: escalation.mode に従う(分解より先。逆にしてもよい)
park_after = 6                        # レベル 4: 保留して他の項目へ
stall_iterations = 30                 # 全体でこの回数コミットがなければ停止
retry_parked_every = 3                # 保留中の項目は、他の項目がこの回数採用されるごとに再挑戦
retry_parked_max = 2                  # 保留中の項目の再挑戦の回数の上限
timeout_failures = 2                  # 時間切れの試行を、この回数分の失敗として数える

[escalation]
# stop: 停止して知らせる / claude: Claude にヒントを書かせる / off
mode = "stop"
max_calls = 5                         # 1 回の run で Claude を呼ぶ上限
max_calls_per_hour = 0                # 1 時間あたりの相談の回数(0 = 制限なし。未使用分は持ち越す)
model = ""                            # mode = "claude" のモデル。空なら Claude Code の既定
"""


def init_project(project_dir: Path | str) -> list[str]:
    """loop.toml の雛形と .loop/ を作り、.loop/ を .gitignore に加える。

    既存の loop.toml は上書きしない。行った操作の説明を返す。
    """
    root = Path(project_dir).resolve()
    if not root.is_dir():
        raise ValueError(f"ディレクトリがありません: {root}")
    config_path = root / CONFIG_NAME
    if config_path.exists():
        raise ValueError(f"{config_path} はすでにあります。上書きはしません")
    done = []
    config_path.write_text(TEMPLATE, encoding="utf-8")
    done.append(f"作成: {config_path}")
    state_dir = root / STATE_DIR_NAME
    if not state_dir.exists():
        state_dir.mkdir()
        done.append(f"作成: {state_dir}")
    # .loop/ にはログや radiant の出力が溜まるため、対象プロジェクトの git 管理から外す
    gitignore = root / ".gitignore"
    entry = f"{STATE_DIR_NAME}/"
    lines = gitignore.read_text(encoding="utf-8").splitlines() if gitignore.exists() else []
    if not any(line.strip() in {entry, STATE_DIR_NAME, f"/{entry}"} for line in lines):
        prefix = "" if not lines or gitignore.read_bytes().endswith(b"\n") else "\n"
        with gitignore.open("a", encoding="utf-8") as handle:
            handle.write(f"{prefix}{entry}\n")
        done.append(f"追記: {gitignore} に {entry}")
    if not (root / ".git").exists():
        done.append(
            "注意: git リポジトリではありません。radiant loop run の前に git init が必要です"
        )
    return done
