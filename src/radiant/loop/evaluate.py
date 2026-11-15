"""評価コマンドの実行と採点(docs/LOOP_PLAN.md 4.3)。"""

import json
import logging
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from radiant.loop.config import LoopConfig
from radiant.loop.process import run_command

MESSAGE_LIMIT = 2000
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Check:
    id: str
    passed: bool
    weight: float = 1
    message: str = ""


@dataclass
class Evaluation:
    checks: list[Check] = field(default_factory=list)
    # 評価コマンド自体の失敗(JSON が出ない、タイムアウト等)。None なら正常に採点できた。
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def score(self) -> float:
        return sum(check.weight for check in self.checks if check.passed)

    @property
    def max_score(self) -> float:
        return sum(check.weight for check in self.checks)

    @property
    def passed_ids(self) -> set[str]:
        return {check.id for check in self.checks if check.passed}

    @property
    def failed(self) -> list[Check]:
        return [check for check in self.checks if not check.passed]


class _CheckModel(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=1)
    passed: bool
    weight: float = Field(default=1, gt=0)
    message: str = ""


class _OutputModel(BaseModel):
    model_config = ConfigDict(extra="ignore")
    checks: list[_CheckModel]


def parse_output(stdout: str) -> list[Check]:
    """独自の評価コマンドの出力(最後の空でない行の JSON)を解釈する。不正なら ValueError。"""
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise ValueError("評価コマンドが何も出力しませんでした")
    try:
        output = _OutputModel.model_validate(json.loads(lines[-1]))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ValueError(f"評価結果の JSON が不正です: {exc}") from exc
    ids = [check.id for check in output.checks]
    if len(ids) != len(set(ids)):
        raise ValueError("評価項目の id が重複しています")
    if not output.checks:
        raise ValueError("評価項目が 1 つもありません")
    return [
        Check(item.id, item.passed, item.weight, item.message[:MESSAGE_LIMIT])
        for item in output.checks
    ]


def _tail(text: str, limit: int = MESSAGE_LIMIT) -> str:
    return text[-limit:].strip()


def run_evaluation(config: LoopConfig) -> Evaluation:
    """評価を実行する。失敗しても例外は投げず、error に理由を入れて返す。"""
    from radiant.loop.evaluators.pytest_eval import parse_junit

    timeout = config.eval.timeout_secs
    try:
        if config.eval.builtin == "pytest":
            with tempfile.TemporaryDirectory(prefix="radiant-loop-") as temp:
                report = Path(temp) / "junit.xml"
                # 1 ファイルの収集エラー(import 失敗など)で全体が中断されると、他のテストが
                # 採点されず点数が大きく落ちる。収集エラーのファイルだけを不合格にして続行させる。
                command = [
                    *config.eval.pytest_command,
                    f"--junitxml={report}",
                    "--continue-on-collection-errors",
                ]
                result = run_command(command, config.root, timeout)
                if result.timed_out:
                    return Evaluation(error=f"評価が {timeout:g} 秒以内に終わりませんでした")
                if not report.exists():
                    # pytest が起動できない、引数が不正など。XML がなければ採点できない。
                    return Evaluation(
                        error=f"pytest の結果がありません(終了コード {result.returncode}): "
                        + _tail(result.stderr or result.stdout)
                    )
                checks = parse_junit(report)
                if not checks:
                    return Evaluation(error="テストが 1 件も見つかりませんでした")
                return Evaluation(checks=checks)
        result = run_command(config.eval.command, config.root, timeout)
        if result.timed_out:
            return Evaluation(error=f"評価が {timeout:g} 秒以内に終わりませんでした")
        return Evaluation(checks=parse_output(result.stdout))
    except (OSError, ValueError, SyntaxError) as exc:
        # OSError: コマンドが見つからない等。ValueError: 出力が不正。
        # SyntaxError: XML の解析失敗(ElementTree.ParseError は SyntaxError の派生)。
        logger.warning("評価に失敗しました: %s", exc)
        return Evaluation(error=str(exc))


def run_holdout(config: LoopConfig) -> Evaluation | None:
    """非公開の評価(eval.holdout_command)を実行する。未設定なら None。

    失敗しても例外は投げず、error に理由を入れて返す。
    """
    if not config.eval.holdout_command:
        return None
    timeout = config.eval.timeout_secs
    try:
        result = run_command(config.eval.holdout_command, config.root, timeout)
        if result.timed_out:
            return Evaluation(error=f"非公開の評価が {timeout:g} 秒以内に終わりませんでした")
        return Evaluation(checks=parse_output(result.stdout))
    except (OSError, ValueError) as exc:
        logger.warning("非公開の評価に失敗しました: %s", exc)
        return Evaluation(error=str(exc))
