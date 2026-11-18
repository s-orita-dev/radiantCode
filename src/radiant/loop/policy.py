"""ループの判断ロジック(docs/LOOP_PLAN.md 5.3、6 章)。

採否・対象項目の選択・打開レベル・停止条件を、副作用のない純粋関数として集める。
状態は引数で受け取り、更新した新しい値を返す(引数は変更しない)。
"""

import math
from dataclasses import dataclass, replace
from enum import StrEnum

from radiant.loop.config import BudgetConfig, EscalationConfig, PlateauConfig
from radiant.loop.evaluate import Evaluation

# 重みの合計は浮動小数で計算するため、丸め誤差による「わずかな上昇」を改善とみなさない
SCORE_EPSILON = 1e-9


@dataclass(frozen=True)
class CheckProgress:
    """評価項目ごとの打開の進み具合。項目の改善を含む試行が採用されたら初期状態に戻す。"""

    failures: int = 0  # 対象にした試行が連続で不採用になった回数
    decomposed: bool = False  # レベル 2(タスク分解)を実施済み
    escalated: bool = False  # レベル 3(Claude への相談)を実施済み、または不要と判断済み
    parked: bool = False  # レベル 4(保留)
    retry_pending: bool = False  # 保留中だが、他の項目の採用により 1 回だけ再挑戦できる
    accepts_since_parked: int = 0  # 保留中(または前回の再挑戦以降)に他の項目が採用された回数
    parked_retries: int = 0  # 保留後に再挑戦の機会を与えた回数


class Action(StrEnum):
    IMPLEMENT = "implement"  # レベル 0: 基本の指示
    ALTERNATIVE = "alternative"  # レベル 1: 失敗した方法を示し、別の方法を強制
    DECOMPOSE = "decompose"  # レベル 2: 調査専用の試行でタスクを分解
    ESCALATE = "escalate"  # レベル 3: escalation.mode に従う
    RETRY_PARKED = "retry_parked"  # 保留中の項目への再挑戦


class Reason(StrEnum):
    ACCEPTED = "accepted"
    PROTECTED_PATH = "protected_path"
    EVAL_ERROR = "eval_error"
    REGRESSION = "regression"
    NO_IMPROVEMENT = "no_improvement"
    TIMEOUT = "timeout"  # 1 試行の制限時間を超えた(loop.py が判定する)
    NO_CHANGE = "no_change"  # 催促しても、ファイルを 1 つも変更しなかった(loop.py が判定する)
    HARDCODED = "hardcoded"  # テストの値をそのまま実装に書いた(決め打ち)
    HOLDOUT_REGRESSION = "holdout_regression"  # 非公開の評価項目が後退した


@dataclass(frozen=True)
class Decision:
    accepted: bool
    reason: Reason
    regressions: tuple[str, ...] = ()  # 試行前は合格し、試行後に合格でなくなった項目
    violations: tuple[str, ...] = ()  # 変更された保護パス


def judge(before: Evaluation, after: Evaluation, violations: list[str]) -> Decision:
    """試行を採用するか判定する(5.3 の 4 条件をすべて満たすときだけ採用)。

    「点数の合計が上がれば良い」にはしない。ある項目を壊して別の 2 項目を通す変更が
    積み重なると、品質が崩れていくため。試行後に項目そのものが消えた場合も後退とみなす。
    """
    if not before.ok:
        # 試行前に採点できない状態ではループを始めない(stop_reason が eval_error を返す)
        raise ValueError("試行前の評価が失敗しているため、採否を判定できません")
    if violations:
        return Decision(False, Reason.PROTECTED_PATH, violations=tuple(violations))
    if not after.ok:
        return Decision(False, Reason.EVAL_ERROR)
    regressions = tuple(sorted(before.passed_ids - after.passed_ids))
    if regressions:
        return Decision(False, Reason.REGRESSION, regressions=regressions)
    if after.score <= before.score + SCORE_EPSILON:
        return Decision(False, Reason.NO_IMPROVEMENT)
    return Decision(True, Reason.ACCEPTED)


def judge_holdout(before: Evaluation, after: Evaluation) -> Decision | None:
    """非公開の評価(eval.holdout_command)による追加の判定。不採用にするなら Decision を返す。

    公開の評価項目だけを見ると、テストの入力を決め打ちして点数を上げる変更も採用されて
    しまう。非公開の項目が後退した変更は、汎化していない疑いがあるため採用しない。
    試行前の非公開評価が失敗している場合は判定できないので、何もしない。
    """
    if not before.ok:
        return None
    if not after.ok:
        return Decision(False, Reason.HOLDOUT_REGRESSION)
    regressions = tuple(sorted(before.passed_ids - after.passed_ids))
    if regressions or after.score < before.score - SCORE_EPSILON:
        return Decision(False, Reason.HOLDOUT_REGRESSION)
    return None


def _eligible(progress: CheckProgress) -> bool:
    return not progress.parked or progress.retry_pending


def select_target(evaluation: Evaluation, progress: dict[str, CheckProgress]) -> str | None:
    """次に取り組む項目。候補は不合格かつ保留でない(または再挑戦できる)項目。

    取り組み中(失敗が 1 回以上)の項目があれば、失敗回数が最も多いものを続けて狙う。
    なければ評価器の出力順で最初の項目。候補がなければ None。

    失敗回数が少ない項目を優先すると、失敗のたびに対象が次の項目へ移り、どの項目も
    失敗 1 回のまま一巡するため、打開レベル(別案・分解・相談・保留)が発動しない
    (L5 の実地試験で確認した)。保留になるか合格するまで同じ項目に集中させる。
    """
    candidates = [
        (progress.get(check.id, CheckProgress()), index, check.id)
        for index, check in enumerate(evaluation.failed)
        if _eligible(progress.get(check.id, CheckProgress()))
    ]
    if not candidates:
        return None
    started = [c for c in candidates if c[0].failures > 0]
    if started:
        return min(started, key=lambda c: (-c[0].failures, c[1]))[2]
    return candidates[0][2]


def next_action(
    progress: CheckProgress,
    plateau: PlateauConfig,
    escalation: EscalationConfig,
    escalation_calls: int,
    elapsed_hours: float = 0.0,
) -> Action:
    """対象項目に対して次に行う試行の種類。分解と相談は項目ごとに 1 回だけ行う。

    分解と相談は、しきい値を超えたほうから行う(escalate_after < decompose_after なら相談が先)。
    相談の上限に達しているときは、相談を飛ばして分解・別の方法へ進む。

    保留からの再挑戦では、mode = "claude" なら先に相談し直す。保留の間に他の実装が進み、
    以前のヒントの前提が変わっているため(L5 第 8 回の link_title は、相談済みのまま
    再挑戦して 2 回とも失敗した)。stop では利用者を待たせないよう、そのまま再挑戦する。
    """
    if progress.retry_pending:
        if (
            escalation.mode == "claude"
            and not progress.escalated
            and escalation_available(escalation, escalation_calls, elapsed_hours)
        ):
            return Action.ESCALATE
        return Action.RETRY_PARKED
    failures = progress.failures
    if failures >= plateau.escalate_after and not progress.escalated:
        if escalation_available(escalation, escalation_calls, elapsed_hours):
            return Action.ESCALATE
    if failures >= plateau.decompose_after and not progress.decomposed:
        return Action.DECOMPOSE
    if failures >= plateau.retry_with_history:
        return Action.ALTERNATIVE
    return Action.IMPLEMENT


def escalation_available(
    escalation: EscalationConfig, calls: int, elapsed_hours: float = 0.0
) -> bool:
    if escalation.mode == "off":
        return False
    if escalation.mode == "claude":
        if calls >= escalation.max_calls:
            return False
        per_hour = escalation.max_calls_per_hour
        return per_hour == 0 or calls < per_hour * (math.floor(elapsed_hours) + 1)
    return True  # stop: 停止して利用者に知らせる。回数の上限はない


def record_attempt(
    progress: dict[str, CheckProgress],
    target: str,
    decision: Decision,
    before: Evaluation,
    after: Evaluation,
    plateau: PlateauConfig,
) -> dict[str, CheckProgress]:
    """実装の試行(IMPLEMENT / ALTERNATIVE / RETRY_PARKED)の結果を反映する。"""
    updated = dict(progress)
    if decision.accepted:
        # 対象項目と、新たに合格した項目は、問題が変わったので打開の進み具合を初期化する
        for check_id in {target} | (after.passed_ids - before.passed_ids):
            updated.pop(check_id, None)
        # 他の実装が進むと解けることがあるため、保留中の項目に再挑戦の機会を与える。
        # ただし採用のたびに与えると、L5 第 4 回のように同じ失敗を繰り返して時間を使うので、
        # retry_parked_every 回の採用ごとに 1 回、合計 retry_parked_max 回までにする
        for check_id, item in updated.items():
            if item.parked and not item.retry_pending:
                updated[check_id] = _count_parked_accept(item, plateau)
        return updated
    item = updated.get(target, CheckProgress())
    step = plateau.timeout_failures if decision.reason == Reason.TIMEOUT else 1
    failures = item.failures + step
    if item.retry_pending:
        # 再挑戦は 1 回だけ。失敗したら保留に戻る
        updated[target] = replace(item, failures=failures, retry_pending=False)
    else:
        updated[target] = replace(item, failures=failures, parked=failures >= plateau.park_after)
    return updated


def _count_parked_accept(item: CheckProgress, plateau: PlateauConfig) -> CheckProgress:
    accepts = item.accepts_since_parked + 1
    if accepts >= plateau.retry_parked_every and item.parked_retries < plateau.retry_parked_max:
        return replace(
            item,
            retry_pending=True,
            escalated=False,  # 再挑戦の前に相談し直せるようにする(next_action)
            accepts_since_parked=0,
            parked_retries=item.parked_retries + 1,
        )
    return replace(item, accepts_since_parked=accepts)


def mark_decomposed(progress: dict[str, CheckProgress], target: str) -> dict[str, CheckProgress]:
    """調査専用の試行(DECOMPOSE)を終えた。失敗回数には数えない。"""
    updated = dict(progress)
    updated[target] = replace(updated.get(target, CheckProgress()), decomposed=True)
    return updated


def mark_escalated(progress: dict[str, CheckProgress], target: str) -> dict[str, CheckProgress]:
    """相談(ESCALATE)を終えた。失敗回数には数えない。"""
    updated = dict(progress)
    updated[target] = replace(updated.get(target, CheckProgress()), escalated=True)
    return updated


class StopReason(StrEnum):
    COMPLETE = "complete"  # 全項目合格
    EVAL_ERROR = "eval_error"  # 現在のコミットを採点できない
    REQUESTED = "requested"  # radiant loop stop
    MAX_ITERATIONS = "max_iterations"
    MAX_HOURS = "max_hours"
    STALLED = "stalled"  # stall_iterations 回連続でコミットがない
    ALL_PARKED = "all_parked"  # 不合格の項目がすべて保留
    # 以下は stop_reason ではなく、loop.py が実行中の状況から判断する
    ESCALATED = "escalated"  # レベル 3 で利用者の判断を待つ(escalation.mode = "stop")
    BACKEND_ERROR = "backend_error"  # バックエンドが復旧しない
    VCS_ERROR = "vcs_error"  # git 操作の失敗、またはループ用ブランチから外れた


def stop_reason(
    evaluation: Evaluation,
    progress: dict[str, CheckProgress],
    *,
    iterations: int,
    iterations_since_commit: int,
    elapsed_hours: float,
    stop_requested: bool,
    budget: BudgetConfig,
    plateau: PlateauConfig,
) -> StopReason | None:
    """次の試行の前に呼ぶ。止めるべきなら理由を、続けるなら None を返す。"""
    if not evaluation.ok:
        return StopReason.EVAL_ERROR
    if not evaluation.failed:
        return StopReason.COMPLETE
    if stop_requested:
        return StopReason.REQUESTED
    if budget.max_iterations and iterations >= budget.max_iterations:
        return StopReason.MAX_ITERATIONS
    if budget.max_hours and elapsed_hours >= budget.max_hours:
        return StopReason.MAX_HOURS
    if iterations_since_commit >= plateau.stall_iterations:
        return StopReason.STALLED
    if select_target(evaluation, progress) is None:
        return StopReason.ALL_PARKED
    return None
