import pytest

from radiant.loop.config import BudgetConfig, EscalationConfig, PlateauConfig
from radiant.loop.evaluate import Check, Evaluation
from radiant.loop.policy import (
    Action,
    CheckProgress,
    Decision,
    Reason,
    StopReason,
    judge,
    judge_holdout,
    mark_decomposed,
    mark_escalated,
    next_action,
    record_attempt,
    select_target,
    stop_reason,
)

# 段階の間隔を広げた設定で、各レベルへの移り変わりを確かめる
PLATEAU = PlateauConfig(
    retry_with_history=2, decompose_after=4, escalate_after=6, park_after=8
)  # 停滞 20


def test_plateau_defaults():
    plateau = PlateauConfig()
    assert (
        plateau.retry_with_history,
        plateau.decompose_after,
        plateau.escalate_after,
        plateau.park_after,
        plateau.timeout_failures,
    ) == (1, 3, 2, 6, 2)  # 提案 52 で park_after を 6 に、L5 の終わりに相談を分解より先に


def ev(*passed: str, failed: tuple[str, ...] = (), weights: dict | None = None) -> Evaluation:
    """合格項目と不合格項目から評価結果を作る(並び順は failed → passed)。"""
    weights = weights or {}
    return Evaluation(
        checks=[Check(i, False, weights.get(i, 1)) for i in failed]
        + [Check(i, True, weights.get(i, 1)) for i in passed]
    )


# ---- 採否(5.3) -------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after", "violations", "accepted", "reason", "regressions"),
    [
        # 点数が上がり、後退なし → 採用
        (ev("a", failed=("b", "c")), ev("a", "b", failed=("c",)), [], True, "accepted", ()),
        # 保護パス違反は点数に関係なく失格
        (ev("a", failed=("b",)), ev("a", "b"), ["tests/x.py"], False, "protected_path", ()),
        # 評価コマンドの失敗
        (ev("a", failed=("b",)), Evaluation(error="timeout"), [], False, "eval_error", ()),
        # 1 つ壊して 2 つ通しても不採用(合計点は上がっている)
        (
            ev("a", failed=("b", "c")),
            ev("b", "c", failed=("a",)),
            [],
            False,
            "regression",
            ("a",),
        ),
        # 合格していた項目が消えた場合も後退
        (ev("a", "z", failed=("b",)), ev("a", "b"), [], False, "regression", ("z",)),
        # 変化なし
        (ev("a", failed=("b",)), ev("a", failed=("b",)), [], False, "no_improvement", ()),
        # 新しい不合格項目が増えただけ(点数は同じ)
        (ev("a", failed=("b",)), ev("a", failed=("b", "c")), [], False, "no_improvement", ()),
        # 重み付き: 重い項目を通せば採用
        (
            ev("a", failed=("b",), weights={"b": 3}),
            ev("a", "b", weights={"b": 3}),
            [],
            True,
            "accepted",
            (),
        ),
        # 浮動小数の丸め誤差程度の上昇は改善とみなさない
        (
            Evaluation(checks=[Check("a", True, 0.1), Check("b", True, 0.2), Check("c", False)]),
            Evaluation(
                checks=[
                    Check("a", True, 0.1),
                    Check("b", True, 0.2),
                    Check("c", False),
                    Check("d", True, 1e-12),
                ]
            ),
            [],
            False,
            "no_improvement",
            (),
        ),
    ],
)
def test_judge(before, after, violations, accepted, reason, regressions):
    decision = judge(before, after, violations)
    assert decision.accepted is accepted
    assert decision.reason == Reason(reason)
    assert decision.regressions == regressions
    assert decision.violations == tuple(violations)


def test_judge_holdout():
    before = ev("h1", failed=("h2",))
    assert judge_holdout(before, ev("h1", failed=("h2",))) is None  # 変化なしは通す
    assert judge_holdout(before, ev("h1", "h2")) is None  # 改善も通す
    assert judge_holdout(before, ev(failed=("h1", "h2"))).reason == Reason.HOLDOUT_REGRESSION
    assert judge_holdout(before, Evaluation(error="x")).reason == Reason.HOLDOUT_REGRESSION
    # 項目が消えた場合も後退とみなす
    assert judge_holdout(before, ev(failed=("h2",))).reason == Reason.HOLDOUT_REGRESSION
    # 試行前に採点できていなければ判定しない
    assert judge_holdout(Evaluation(error="x"), ev(failed=("h1",))) is None


def test_judge_requires_valid_baseline():
    with pytest.raises(ValueError, match="試行前の評価"):
        judge(Evaluation(error="x"), ev("a"), [])


# ---- 対象項目の選択 ----------------------------------------------------------


def test_select_target_focuses_on_started_check():
    """失敗した項目を保留か合格まで続けて狙う(失敗の少ない項目へ移ると打開レベルが上がらない)。"""
    evaluation = ev("ok", failed=("a", "b", "c"))
    assert select_target(evaluation, {}) == "a"
    assert select_target(evaluation, {"b": CheckProgress(failures=1)}) == "b"
    progress = {"a": CheckProgress(failures=2), "c": CheckProgress(failures=3)}
    assert select_target(evaluation, progress) == "c"  # 失敗回数の多いほう
    progress["a"] = CheckProgress(failures=3)
    assert select_target(evaluation, progress) == "a"  # 同数なら評価器の出力順
    # 保留になったら、まだ手を付けていない項目へ移る
    progress = {"a": CheckProgress(failures=8, parked=True)}
    assert select_target(evaluation, progress) == "b"


def test_select_target_skips_parked_unless_retry_pending():
    evaluation = ev(failed=("a", "b"))
    progress = {"a": CheckProgress(failures=8, parked=True), "b": CheckProgress(failures=3)}
    assert select_target(evaluation, progress) == "b"
    progress["b"] = CheckProgress(failures=8, parked=True)
    assert select_target(evaluation, progress) is None
    progress["a"] = CheckProgress(failures=8, parked=True, retry_pending=True)
    assert select_target(evaluation, progress) == "a"


def test_select_target_ignores_progress_of_passed_checks():
    assert select_target(ev("a"), {"a": CheckProgress(failures=1)}) is None


# ---- 打開レベル(6 章) --------------------------------------------------------

STOP = EscalationConfig(mode="stop")
CLAUDE = EscalationConfig(mode="claude", max_calls=2)
OFF = EscalationConfig(mode="off")


@pytest.mark.parametrize(
    ("progress", "escalation", "calls", "action"),
    [
        (CheckProgress(failures=0), STOP, 0, "implement"),
        (CheckProgress(failures=1), STOP, 0, "implement"),
        (CheckProgress(failures=2), STOP, 0, "alternative"),
        (CheckProgress(failures=3), STOP, 0, "alternative"),
        (CheckProgress(failures=4), STOP, 0, "decompose"),
        (CheckProgress(failures=4, decomposed=True), STOP, 0, "alternative"),
        (CheckProgress(failures=6, decomposed=True), STOP, 0, "escalate"),
        # 分解を飛ばして閾値を超えた場合(再開時など)は、相談を先に行う
        (CheckProgress(failures=6), STOP, 0, "escalate"),
        (CheckProgress(failures=6, escalated=True), STOP, 0, "decompose"),
        (CheckProgress(failures=7, decomposed=True, escalated=True), STOP, 0, "alternative"),
        # claude は回数の上限まで。off は相談しない
        (CheckProgress(failures=6, decomposed=True), CLAUDE, 1, "escalate"),
        (CheckProgress(failures=6, decomposed=True), CLAUDE, 2, "alternative"),
        (CheckProgress(failures=6, decomposed=True), OFF, 0, "alternative"),
        # 保留中の再挑戦
        (CheckProgress(failures=8, parked=True, retry_pending=True), STOP, 0, "retry_parked"),
    ],
)
def test_next_action(progress, escalation, calls, action):
    assert next_action(progress, PLATEAU, escalation, calls) == Action(action)


def test_failure_sequence_walks_through_levels():
    # 同じ項目で失敗し続けたときの一連の流れ: 0 → 1 → 2(分解)→ 3(相談)→ 4(保留)
    before = ev("ok", failed=("t",))
    rejected = judge(before, before, [])
    progress: dict[str, CheckProgress] = {}
    actions = []
    for _ in range(20):
        item = progress.get("t", CheckProgress())
        if item.parked:
            break
        action = next_action(item, PLATEAU, STOP, 0)
        actions.append(action.value)
        if action == Action.DECOMPOSE:
            progress = mark_decomposed(progress, "t")
        elif action == Action.ESCALATE:
            progress = mark_escalated(progress, "t")
        else:
            progress = record_attempt(progress, "t", rejected, before, before, PLATEAU)
    assert actions == [
        "implement",
        "implement",
        "alternative",
        "alternative",
        "decompose",
        "alternative",
        "alternative",
        "escalate",
        "alternative",
        "alternative",
    ]
    assert progress["t"] == CheckProgress(failures=8, decomposed=True, escalated=True, parked=True)


# ---- 試行結果の反映 ----------------------------------------------------------


def test_record_rejection_counts_and_parks():
    before = ev(failed=("t",))
    rejected = judge(before, before, [])
    progress = {"t": CheckProgress(failures=6, decomposed=True)}
    progress = record_attempt(progress, "t", rejected, before, before, PLATEAU)
    assert progress["t"] == CheckProgress(failures=7, decomposed=True)
    progress = record_attempt(progress, "t", rejected, before, before, PLATEAU)
    assert progress["t"].parked is True


def test_record_timeout_counts_as_multiple_failures():
    before = ev(failed=("t",))
    timeout = Decision(accepted=False, reason=Reason.TIMEOUT)
    progress = record_attempt({}, "t", timeout, before, before, PLATEAU)
    assert progress["t"].failures == 2
    # 既定の 2 / 4 / 6 / 8 では、時間切れ 1 回でレベル 1(別の方法)に上がる
    assert next_action(progress["t"], PLATEAU, EscalationConfig(), 0) == Action.ALTERNATIVE
    single = PlateauConfig(timeout_failures=1)
    assert record_attempt({}, "t", timeout, before, before, single)["t"].failures == 1


def test_record_timeout_on_park_threshold_parks():
    before = ev(failed=("t",))
    timeout = Decision(accepted=False, reason=Reason.TIMEOUT)
    progress = {"t": CheckProgress(failures=7, decomposed=True, escalated=True)}
    progress = record_attempt(progress, "t", timeout, before, before, PLATEAU)
    assert progress["t"].failures == 9
    assert progress["t"].parked is True


def test_record_acceptance_resets_and_gives_parked_retry():
    before = ev("ok", failed=("t", "u", "p"))
    after = ev("ok", "t", "u", failed=("p",))
    accepted = judge(before, after, [])
    progress = {
        "t": CheckProgress(failures=3, decomposed=True),
        "u": CheckProgress(failures=1),  # 対象ではないが、ついでに合格した
        "p": CheckProgress(failures=8, parked=True),
    }
    original = dict(progress)
    every_time = PlateauConfig(retry_parked_every=1)
    progress = record_attempt(progress, "t", accepted, before, after, every_time)
    assert progress == {
        "p": CheckProgress(failures=8, parked=True, retry_pending=True, parked_retries=1)
    }
    assert original["t"].failures == 3  # 引数は変更しない


def test_parked_retry_every_n_accepts_up_to_limit():
    before = ev(failed=("t", "p"))
    after = ev("t", failed=("p",))
    accepted = judge(before, after, [])
    rejected = judge(before, before, [])
    plateau = PlateauConfig(retry_parked_every=2, retry_parked_max=1)
    progress = {"p": CheckProgress(failures=8, parked=True)}
    progress = record_attempt(progress, "t", accepted, before, after, plateau)
    assert progress["p"].retry_pending is False and progress["p"].accepts_since_parked == 1
    progress = record_attempt(progress, "t", accepted, before, after, plateau)
    assert progress["p"].retry_pending is True
    progress = record_attempt(progress, "p", rejected, before, before, plateau)  # 再挑戦は失敗
    for _ in range(4):  # 上限に達したので、何回採用されても再挑戦しない
        progress = record_attempt(progress, "t", accepted, before, after, plateau)
        assert progress["p"].retry_pending is False


def test_record_accepted_target_still_failing_is_reset():
    # 対象項目は通らなかったが、他の項目が通って採用された場合も、対象の進み具合は初期化する
    before = ev(failed=("t", "u"))
    after = ev("u", failed=("t",))
    progress = record_attempt(
        {"t": CheckProgress(failures=5)}, "t", judge(before, after, []), before, after, PLATEAU
    )
    assert "t" not in progress


def test_record_failed_retry_returns_to_parked():
    before = ev(failed=("p",))
    rejected = judge(before, before, [])
    progress = {"p": CheckProgress(failures=8, parked=True, retry_pending=True)}
    progress = record_attempt(progress, "p", rejected, before, before, PLATEAU)
    assert progress["p"] == CheckProgress(failures=9, parked=True, retry_pending=False)
    assert select_target(before, progress) is None


# ---- 停止条件 ----------------------------------------------------------------


def stop(evaluation=None, progress=None, **overrides):
    options = {
        "iterations": 0,
        "iterations_since_commit": 0,
        "elapsed_hours": 0.0,
        "stop_requested": False,
        "budget": BudgetConfig(),
        "plateau": PLATEAU,
    }
    options.update(overrides)
    evaluation = evaluation if evaluation is not None else ev("a", failed=("b",))
    return stop_reason(evaluation, progress or {}, **options)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({}, None),
        ({"evaluation": Evaluation(error="x")}, "eval_error"),
        ({"evaluation": ev("a")}, "complete"),
        # 完了は停止要求より優先(最後の試行で全合格したら完了として報告する)
        ({"evaluation": ev("a"), "stop_requested": True}, "complete"),
        ({"stop_requested": True}, "requested"),
        ({"iterations": 1000}, None),  # 0 = 無制限
        ({"iterations": 10, "budget": BudgetConfig(max_iterations=10)}, "max_iterations"),
        ({"iterations": 9, "budget": BudgetConfig(max_iterations=10)}, None),
        ({"elapsed_hours": 2.0, "budget": BudgetConfig(max_hours=2)}, "max_hours"),
        ({"elapsed_hours": 500.0}, None),
        ({"iterations_since_commit": 30}, "stalled"),
        ({"iterations_since_commit": 29}, None),
        ({"progress": {"b": CheckProgress(failures=8, parked=True)}}, "all_parked"),
        (
            {"progress": {"b": CheckProgress(failures=8, parked=True, retry_pending=True)}},
            None,
        ),
    ],
)
def test_stop_reason(kwargs, reason):
    result = stop(**kwargs)
    assert result == (StopReason(reason) if reason else None)


# ---- 相談の時間あたりの上限と、再挑戦の前の再相談 -------------------------------


@pytest.mark.parametrize(
    ("calls", "hours", "available"),
    [
        (0, 0.0, True),
        (1, 0.5, True),
        (2, 0.5, False),  # 最初の 1 時間は 2 回まで
        (2, 1.0, True),  # 2 時間目に入ると累計 4 回まで
        (3, 1.9, True),
        (4, 1.9, False),
        (4, 5.0, True),  # 使わなかった分は持ち越す(6 時間目は累計 12 回まで)
        (10, 9.0, False),  # 全体の上限 max_calls は別に効く
    ],
)
def test_escalation_per_hour_limit(calls, hours, available):
    from radiant.loop.policy import escalation_available

    escalation = EscalationConfig(mode="claude", max_calls=10, max_calls_per_hour=2)
    assert escalation_available(escalation, calls, hours) is available


def test_escalation_per_hour_zero_means_no_rate_limit():
    from radiant.loop.policy import escalation_available

    escalation = EscalationConfig(mode="claude", max_calls=5)
    assert escalation_available(escalation, 4, 0.0) is True
    assert escalation_available(escalation, 5, 100.0) is False


def test_retry_parked_consults_again_first_in_claude_mode():
    pending = CheckProgress(failures=8, decomposed=True, escalated=False, retry_pending=True)
    assert next_action(pending, PLATEAU, CLAUDE, 0) == Action.ESCALATE
    consulted = CheckProgress(failures=8, decomposed=True, escalated=True, retry_pending=True)
    assert next_action(consulted, PLATEAU, CLAUDE, 0) == Action.RETRY_PARKED
    # 相談の上限に達していれば、そのまま再挑戦する
    assert next_action(pending, PLATEAU, CLAUDE, 2) == Action.RETRY_PARKED
    # stop では利用者を待たせないよう、再挑戦の前には相談しない
    assert next_action(pending, PLATEAU, STOP, 0) == Action.RETRY_PARKED
    assert next_action(pending, PLATEAU, OFF, 0) == Action.RETRY_PARKED


def test_parked_retry_grant_resets_escalated():
    before = ev("ok", failed=("t", "p"))
    after = ev("ok", "t", failed=("p",))
    accepted = judge(before, after, [])
    plateau = PlateauConfig(
        retry_with_history=2,
        decompose_after=4,
        escalate_after=6,
        park_after=8,
        retry_parked_every=1,
    )
    progress = {"p": CheckProgress(failures=8, decomposed=True, escalated=True, parked=True)}
    progress = record_attempt(progress, "t", accepted, before, after, plateau)
    assert progress["p"].retry_pending is True
    assert progress["p"].escalated is False


def test_consult_before_decompose():
    # escalate_after < decompose_after なら、相談が先で、分解はその後(提案 27)
    plateau = PlateauConfig(retry_with_history=1, escalate_after=2, decompose_after=3)
    fresh = CheckProgress(failures=2)
    assert next_action(fresh, plateau, CLAUDE, 0) == Action.ESCALATE
    consulted = CheckProgress(failures=2, escalated=True)
    assert next_action(consulted, plateau, CLAUDE, 0) == Action.ALTERNATIVE
    consulted = CheckProgress(failures=3, escalated=True)
    assert next_action(consulted, plateau, CLAUDE, 0) == Action.DECOMPOSE
    # 相談の上限に達していれば、相談を飛ばして別の方法、次に分解へ進む
    assert next_action(fresh, plateau, CLAUDE, 99) == Action.ALTERNATIVE
    assert next_action(CheckProgress(failures=3), plateau, CLAUDE, 99) == Action.DECOMPOSE
