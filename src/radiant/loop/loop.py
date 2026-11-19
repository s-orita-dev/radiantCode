"""メインループ(docs/LOOP_PLAN.md 3 章、5.1)。

判断は policy.py、採点は evaluate.py、git 操作は vcs.py、記録は state.py に任せ、
ここでは順序と例外時の扱いだけを書く。
"""

import contextlib
import logging
import os
import time
from collections.abc import Callable, Iterator

import psutil

from radiant.loop import literals, policy, prompts, vcs
from radiant.loop.config import EscalationConfig, LoopConfig
from radiant.loop.evaluate import Evaluation, run_evaluation, run_holdout
from radiant.loop.policy import Action, Decision, Reason, StopReason
from radiant.loop.runner import ClaudeRunner, RadiantRunner, RunResult
from radiant.loop.state import (
    ESCALATION_FILE,
    HINTS_DIR,
    LOCK_FILE,
    SUBTASKS_DIR,
    Approach,
    LoopState,
    ScorePoint,
    Store,
    check_key,
)

logger = logging.getLogger(__name__)
BACKEND_RETRIES = 3

# 同じ試行の中での再実行の種類と、そのときのログ(記録の follow_ups にも種類を残す)
FOLLOW_UP_MESSAGES = {
    "restart": "作業せずに応答が終わったため、新しい会話でやり直します",
    "nudge": "ファイルの変更がないため、同じ会話で催促します",
    "reinvestigate": "ファイルを読まずに手順を書いたため、同じ会話で調べ直させます",
}


# 採否の判定をしない試行(調査・相談)の、記録上の理由
NO_DECISION_REASONS = {Action.DECOMPOSE: "decomposed", Action.ESCALATE: "consulted"}


def _idle(result: RunResult) -> bool:
    """ツールを 1 つも使わずに(1 ターンで)応答が終わったか。"""
    return not result.timed_out and result.num_turns is not None and result.num_turns <= 1


class LoopError(RuntimeError):
    pass


@contextlib.contextmanager
def project_lock(store: Store) -> Iterator[None]:
    """同じプロジェクトでループを二重に起動しない。前回の異常終了で残ったロックは引き継ぐ。"""
    path = store.path(LOCK_FILE)
    store.dir.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except ValueError:
            pid = -1
        if pid != os.getpid() and pid > 0 and psutil.pid_exists(pid):
            raise LoopError(f"このプロジェクトではループが実行中です(PID {pid})")
    path.write_text(str(os.getpid()), encoding="utf-8")
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


class Loop:
    def __init__(
        self,
        config: LoopConfig,
        runner: RadiantRunner,
        ensure_backend: Callable[[], None],
        log: Callable[[str], None] = print,
        clock: Callable[[], float] = time.monotonic,
        advisor: ClaudeRunner | None = None,
    ):
        self.config = config
        self.root = config.root
        self.runner = runner
        # 相談役の Claude(escalation.mode = "claude")。None なら相談は stop と同じ扱い
        self.advisor = advisor
        self.ensure_backend = ensure_backend
        self.log = log
        self.clock = clock
        self.store = Store(config)
        # 非公開の評価の現在の結果。未設定なら None。採用のたびに更新する
        self.holdout: Evaluation | None = None
        self._last_holdout: Evaluation | None = None  # 直前の試行の非公開評価(記録用)
        # 直前の試行の radiant の出力と、同じ試行の中で行った再実行の種類(記録用)
        self._logs: list[str] = []
        self._follow_ups: list[str] = []
        # 相談が API エラーで失敗した場合、その内容。この run の残りでは相談しない
        self._advisor_failure: str | None = None

    # ---- 開始と再開 ----

    def _prepare(self) -> LoopState:
        if not vcs.is_repository(self.root):
            raise LoopError(f"{self.root} は git リポジトリではありません")
        state = self.store.load()
        if state is None:
            if not vcs.is_clean(self.root):
                raise LoopError(
                    "未コミットの変更があります。"
                    "コミットしてから radiant loop run を実行してください"
                )
            origin = vcs.current_branch(self.root) or vcs.head(self.root)
            branch = f"{vcs.BRANCH_PREFIX}{time.strftime('%Y%m%d-%H%M%S')}"
            vcs.create_branch(self.root, branch)
            state = LoopState(
                branch=branch,
                origin_branch=origin,
                started_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            )
            self.store.save(state)
            self.log(f"ループ用ブランチ {branch} を作成しました(開始元: {origin})")
            return state
        current = vcs.current_branch(self.root)
        if current != state.branch:
            if not vcs.is_clean(self.root):
                raise LoopError(
                    f"再開するにはブランチ {state.branch} に戻る必要がありますが、"
                    f"現在のブランチ {current or 'detached HEAD'} に未コミットの変更があります"
                )
            vcs.git(self.root, "switch", state.branch)
        elif not vcs.is_clean(self.root):
            # 前回の試行が中断された残り。ループ用ブランチ上なので、直前のコミットに戻してよい
            vcs.discard(self.root, vcs.head(self.root))
            self.log("中断された試行の変更を破棄しました")
        self.log(f"ブランチ {state.branch} で再開します(試行 {state.iteration} 回目から)")
        return state

    # ---- 1 回の試行 ----

    def _run_radiant(self, state: LoopState, prompt: str) -> RunResult:
        budget = self.config.budget
        result = self.runner.run(prompt, self.root, budget.iteration_timeout_secs, budget.max_turns)
        self._logs = [result.log]
        self._follow_ups = []
        self.store.write_log(state.iteration, result.log)
        return result

    def _follow_up(
        self,
        state: LoopState,
        first: RunResult,
        started: float,
        prompt: str,
        kind: str,
        fresh: bool = False,
    ) -> RunResult:
        """同じ試行の中で radiant をもう一度実行する(催促・やり直し・調べ直し)。

        fresh なら新しい会話で、そうでなければ first の会話を引き継いで実行する。
        制限時間は最初の実行と合わせて iteration_timeout_secs に収める。
        """
        budget = self.config.budget
        remaining = budget.iteration_timeout_secs - (self.clock() - started)
        if first.timed_out or remaining <= 0 or (not fresh and not first.session_id):
            return first
        self.log(f"  {FOLLOW_UP_MESSAGES[kind]}")
        resume = None if fresh else first.session_id
        second = self.runner.run(prompt, self.root, remaining, budget.max_turns, resume=resume)
        self._logs.append(second.log)
        self._follow_ups.append(kind)
        self.store.write_log(state.iteration, "\n".join(self._logs))
        return second

    def _settle(self, base: str):
        """radiant の実行後の作業ツリーを、判定できる状態にそろえる。"""
        vcs.ensure_loop_branch(self.root)  # radiant がブランチを切り替えたら VcsError で止める
        vcs.uncommit(self.root, base)
        self._remove_scratch(base)

    def _remove_scratch(self, base: str):
        """実装のパスの外に新しく作られたファイル(デバッグ用スクリプトなど)を捨てる。

        L5 第 3 回で、radiant がプロジェクトの直下に作ったデバッグ用スクリプトにテストの値が
        書かれており、決め打ちとして 3 試行が不採用になった。実装と無関係なファイルは
        評価にも採用にも含めない。保護パスのファイルは保護違反として判定するため残す。
        """
        implementation = self.config.guard.implementation_paths
        if not implementation:
            return
        added = vcs.added_paths(self.root, base)
        keep = set(vcs.matching_paths(added, implementation))
        keep |= set(vcs.protected_violations(added, self.config.guard.all_protected))
        scratch = [path for path in added if path not in keep]
        for path in scratch:
            (self.root / path).unlink(missing_ok=True)
        if scratch:
            self.log(f"  実装のパスの外に作られたファイルを破棄しました: {', '.join(scratch)}")

    def _implement(
        self, state: LoopState, before: Evaluation, target: str, action: Action
    ) -> tuple[Evaluation, Decision, RunResult]:
        check = next(c for c in before.checks if c.id == target)
        prompt = prompts.implement_prompt(
            self.config,
            action,
            before,
            check,
            state.approaches.get(target, []),
            self.store.read_note(SUBTASKS_DIR, target),
            self.store.read_note(HINTS_DIR, target),
        )
        base = vcs.head(self.root)
        snapshot = self.store.snapshot()
        started = self.clock()
        result = self._run_radiant(state, prompt)
        self._settle(base)
        if self._unchanged(result, base) and _idle(result):
            # 作業せずに 1 ターンで終わった応答(偽の注記など)は、会話を引き継いでも
            # 立ち直らなかった(L5 第 3 回)。新しい会話で同じ指示からやり直す
            result = self._follow_up(state, result, started, prompt, "restart", fresh=True)
            self._settle(base)
        if self._unchanged(result, base):
            # 分析だけで終わった試行は、分析を引き継いだまま実装させるほうが安い
            result = self._follow_up(state, result, started, prompts.NUDGE_PROMPT, "nudge")
            self._settle(base)

        tampered = self.store.tampered(snapshot)
        if tampered:
            self.store.restore(snapshot)
        changed = vcs.changed_paths(self.root, base)
        protected = self.config.guard.all_protected
        violations = sorted(set(vcs.protected_violations(changed, protected)) | set(tampered))
        self._last_holdout = None
        # 時間切れでも、保護パスの違反・決め打ちがなく変更があれば、止めた時点の作業ツリーを
        # 評価し、採用の条件を満たせば採用する(L5 第 11 回で、新しい項目の最初の試行の
        # 時間切れが 7 回、計約 105 分あった)。書きかけのコードは評価で不採用になる
        if result.timed_out and (violations or not changed or self._hardcoded(base, changed)):
            after, decision = Evaluation(error="timeout"), Decision(False, Reason.TIMEOUT)
        elif violations:
            after = Evaluation(error="skipped")
            decision = policy.judge(before, after, violations)
        elif not changed:
            after, decision = Evaluation(error="no change"), Decision(False, Reason.NO_CHANGE)
        elif hardcoded := self._hardcoded(base, changed):
            after = Evaluation(error="skipped")
            # 不採用の理由として radiant に返すため、どの値が問題かを violations に入れる
            decision = Decision(False, Reason.HARDCODED, violations=tuple(hardcoded))
        else:
            after = run_evaluation(self.config)
            decision = policy.judge(before, after, [])
            if decision.accepted and self.holdout is not None:
                holdout_after = run_holdout(self.config)
                self._last_holdout = holdout_after
                rejected = policy.judge_holdout(self.holdout, holdout_after)
                if rejected:
                    decision = rejected
                else:
                    self.holdout = holdout_after
            if result.timed_out:
                if decision.accepted:
                    self.log("  時間切れでしたが、止めた時点の変更が採用の条件を満たしました")
                else:
                    # 不採用なら時間切れとして数える(打開レベルを早く上げる)。
                    # 壊した項目は、次の試行に伝えるため残す
                    decision = Decision(False, Reason.TIMEOUT, regressions=decision.regressions)

        if decision.accepted:
            message = f"loop: iter {state.iteration} {before.score:g}→{after.score:g} {target}"
            vcs.commit_all(self.root, message)
        else:
            vcs.discard(self.root, base)
        return after, decision, result

    def _unchanged(self, result: RunResult, base: str) -> bool:
        return not result.timed_out and not vcs.changed_paths(self.root, base)

    def _hardcoded(self, base: str, changed: list[str]) -> list[str]:
        guard = self.config.guard
        if not guard.forbid_test_literals:
            return []
        if guard.implementation_paths:
            changed = vcs.matching_paths(changed, guard.implementation_paths)
        found = literals.hardcoded_literals(self.root, base, changed, guard.all_protected)
        # 指示や記録が長くなりすぎないよう、表示は短く切る
        return [value if len(value) <= 80 else value[:77] + "..." for value in found]

    def _decompose(self, state: LoopState, before: Evaluation, target: str) -> RunResult:
        check = next(c for c in before.checks if c.id == target)
        prompt = prompts.decompose_prompt(
            self.config,
            before,
            check,
            state.approaches.get(target, []),
            self.store.read_note(HINTS_DIR, target),
        )
        base = vcs.head(self.root)
        snapshot = self.store.snapshot()
        started = self.clock()
        result = self._run_radiant(state, prompt)
        if _idle(result):
            # L5 第 3 回で、分解の試行が 2 回ともファイルを読まずに 1 ターンで終わり、
            # 指示の文面をなぞっただけの手順になった。同じ会話で 1 回だけ調べ直させる
            result = self._follow_up(
                state, result, started, prompts.DECOMPOSE_NUDGE_PROMPT, "reinvestigate"
            )
        vcs.ensure_loop_branch(self.root)
        # 調査専用の試行なので、ファイルの変更はすべて捨て、応答の手順だけを残す
        self.store.restore(snapshot)
        vcs.discard(self.root, base)
        plan = prompts.extract_plan(result.text)
        if plan:
            self.store.write_note(SUBTASKS_DIR, target, plan)
        return result

    # ---- メインループ ----

    def run(self) -> StopReason:
        with project_lock(self.store):
            self.store.clear_stop()
            state = self._prepare()
            started = self.clock()
            elapsed_before = state.elapsed_secs
            evaluation = run_evaluation(self.config)
            self.holdout = run_holdout(self.config)
            if self.holdout is not None:
                self.log(f"非公開の評価: {self._holdout_score(self.holdout)}")
                if not self.holdout.ok:
                    # 設定の誤りなどで採点できない。公開の評価だけで続け、判定には使わない
                    self.log("非公開の評価が失敗したため、採否の判定には使いません")
            reason = self._loop(state, evaluation, started)
            state.elapsed_secs = elapsed_before + (self.clock() - started)
            state.last_stop = reason.value
            self.store.save(state)
            final = run_evaluation(self.config) if reason != StopReason.EVAL_ERROR else evaluation
            self.store.write_report(state, final, reason.value)
            self.log(f"停止しました: {reason.value}(報告: {self.store.path('report.md')})")
            return reason

    def _loop(self, state: LoopState, evaluation: Evaluation, started: float) -> StopReason:
        # max_iterations / max_hours は「今回の run」に対する上限。再開のたびに数え直す
        # (CLI の --max-iterations 等で、その実行の長さを決められるようにするため)。
        run_iterations = 0
        if evaluation.ok and not state.history:
            state.history.append(
                ScorePoint(iteration=0, score=evaluation.score, max_score=evaluation.max_score)
            )
        while True:
            self.store.write_progress(state, evaluation)
            self.store.save(state)
            reason = policy.stop_reason(
                evaluation,
                state.get_progress(),
                iterations=run_iterations,
                iterations_since_commit=state.iterations_since_commit,
                elapsed_hours=(self.clock() - started) / 3600,
                stop_requested=self.store.stop_requested(),
                budget=self.config.budget,
                plateau=self.config.plateau,
            )
            if reason is not None:
                if reason == StopReason.EVAL_ERROR:
                    self.log(f"採点できません: {evaluation.error}")
                return reason
            if not self._backend_ready():
                return StopReason.BACKEND_ERROR

            progress = state.get_progress()
            target = policy.select_target(evaluation, progress)
            item = progress.get(target, policy.CheckProgress())
            # 相談の回数と同じく、経過時間も過去の run の分を含める
            elapsed_hours = (state.elapsed_secs + self.clock() - started) / 3600
            action = policy.next_action(
                item,
                self.config.plateau,
                self._escalation_config(),
                state.escalation_calls,
                elapsed_hours,
            )
            if action == Action.ESCALATE and self._consults():
                state.iteration += 1
                run_iterations += 1
                self.log(f"試行 {state.iteration}: {target}(相談)")
                result = self._consult(state, evaluation, target)
                if self._advisor_failure is not None:
                    # 相談が成り立たなかったので、回数に数えず、項目も相談済みにしない
                    # (L5 第 9 回では利用枠のエラーを相談 1 回と数え、
                    # 3 項目がヒントなしで保留になった)
                    state.iterations_since_commit += 1
                    self._record(
                        state,
                        target,
                        action,
                        result,
                        None,
                        evaluation,
                        evaluation,
                        reason="consult_failed",
                    )
                    continue
                state.escalation_calls += 1
                state.iterations_since_commit += 1
                state.set_progress(policy.mark_escalated(progress, target))
                self._record(state, target, action, result, None, evaluation, evaluation)
                continue
            if action == Action.ESCALATE:
                self._escalate(state, evaluation, target)
                state.set_progress(policy.mark_escalated(progress, target))
                return StopReason.ESCALATED

            state.iteration += 1
            run_iterations += 1
            self.log(f"試行 {state.iteration}: {target}({action.value})")
            try:
                if action == Action.DECOMPOSE:
                    result = self._decompose(state, evaluation, target)
                    state.set_progress(policy.mark_decomposed(progress, target))
                    state.iterations_since_commit += 1
                    self._record(state, target, action, result, None, evaluation, evaluation)
                    continue
                after, decision, result = self._implement(state, evaluation, target, action)
            except vcs.VcsError as exc:
                self.log(f"git 操作に失敗したため停止します: {exc}")
                return StopReason.VCS_ERROR

            new_progress = policy.record_attempt(
                progress, target, decision, evaluation, after, self.config.plateau
            )
            if decision.accepted:
                # 進み具合を初期化した項目は、古い手順・ヒント・失敗した方法も捨てる
                for check_id in set(progress) - set(new_progress):
                    self.store.clear_notes(check_id)
                    state.approaches.pop(check_id, None)
                state.approaches.pop(target, None)
                self.store.clear_notes(target)
                state.iterations_since_commit = 0
                state.history.append(
                    ScorePoint(
                        iteration=state.iteration, score=after.score, max_score=after.max_score
                    )
                )
            else:
                state.iterations_since_commit += 1
                detail = ", ".join([*decision.violations, *decision.regressions])[:300]
                if decision.reason == Reason.EVAL_ERROR:
                    detail = (after.error or "")[:300]
                elif decision.reason == Reason.HOLDOUT_REGRESSION:
                    # 非公開の項目の名前や内容は radiant に見せない
                    detail = "非公開の評価項目が後退しました。汎化していない可能性があります"
                state.add_approach(
                    target,
                    Approach(
                        iteration=state.iteration,
                        approach=result.approach,
                        reason=decision.reason.value,
                        detail=detail,
                    ),
                )
            state.set_progress(new_progress)
            self._record(state, target, action, result, decision, evaluation, after)
            if decision.accepted:
                evaluation = after

    @staticmethod
    def _holdout_score(evaluation: Evaluation | None) -> str | None:
        if evaluation is None:
            return None
        if not evaluation.ok:
            return f"error: {evaluation.error}"
        return f"{evaluation.score:g} / {evaluation.max_score:g}"

    def _backend_ready(self) -> bool:
        for attempt in range(1, BACKEND_RETRIES + 1):
            try:
                self.ensure_backend()
                return True
            except Exception as exc:  # 起動失敗の種類は問わず再試行し、記録は残す
                self.log(f"バックエンドの起動に失敗しました({attempt}/{BACKEND_RETRIES}): {exc}")
                logger.exception("バックエンドの起動に失敗しました")
        return False

    def _consults(self) -> bool:
        return self.config.escalation.mode == "claude" and self.advisor is not None

    def _escalation_config(self) -> EscalationConfig:
        """打開レベルの判定に使う相談の設定。相談が API エラーで失敗した後は off として扱う。

        mode のままだと、相談できない項目が stop と同じ扱いになり、ループが止まってしまう。
        off にすれば、分解と別の方法で続けて、やがて保留になる。
        """
        if self._advisor_failure is None:
            return self.config.escalation
        return self.config.escalation.model_copy(update={"mode": "off"})

    def _consult(self, state: LoopState, evaluation: Evaluation, target: str) -> RunResult:
        """レベル 3(mode = "claude"): 相談役の Claude にヒントを書かせ、hints/ に保存する。

        Claude には読むためのツールしか渡さないが、念のため状態ファイルと作業ツリーは元に戻す。
        ヒントは以後のこの項目への指示の「助言」に入り、項目が合格すると消える。
        保留からの再挑戦の前に相談し直す場合は、以前のヒントを渡し、新しいヒントで置き換える。
        """
        assert self.advisor is not None
        check = next(c for c in evaluation.checks if c.id == target)
        previous = self.store.read_note(HINTS_DIR, target).strip()
        prompt = prompts.consult_prompt(
            self.config,
            evaluation,
            check,
            state.approaches.get(target, []),
            self.store.read_note(SUBTASKS_DIR, target),
            previous,
        )
        base = vcs.head(self.root)
        snapshot = self.store.snapshot()
        budget = self.config.budget
        result = self.advisor.run(
            prompt, self.root, budget.iteration_timeout_secs, budget.max_turns
        )
        self._logs = [result.log]
        self._follow_ups = []
        self.store.write_log(state.iteration, result.log)
        vcs.ensure_loop_branch(self.root)
        self.store.restore(snapshot)
        vcs.discard(self.root, base)
        if result.is_error and not result.timed_out:
            # 利用枠の不足などで、相談役が応答できなかった。再び呼んでも同じ結果になりやすいので、
            # この run の残りでは相談しない(時間切れは相談が動いた結果なので、ここには含めない)
            detail = result.api_error or result.text.strip()[:200] or "(詳細なし)"
            self._advisor_failure = detail
            self.log(f"  相談が API エラーで失敗しました: {detail}")
            self.log("  この run の残りでは相談しません(回数には数えません)")
            return result
        hint = (
            prompts.extract_hint(result.text) if not (result.is_error or result.timed_out) else ""
        )
        if not hint:
            self.log("  相談からヒントを得られませんでした。そのまま続けます")
            return result
        # 以前のヒントは相談の指示に含めたので、新しいヒントで置き換える
        # (通らなかったヒントを残すと、radiant が古い方針を混ぜてしまう)
        self.store.write_note(HINTS_DIR, target, hint)
        self.log(f"  相談のヒントを保存しました({len(hint)} 文字)")
        return result

    def _escalate(self, state: LoopState, evaluation: Evaluation, target: str):
        check = next(c for c in evaluation.checks if c.id == target)
        hint_path = f".loop/{HINTS_DIR}/{check_key(target)}.md"
        report = prompts.escalation_report(
            self.config,
            evaluation,
            check,
            state.approaches.get(target, []),
            self.store.read_note(SUBTASKS_DIR, target),
            hint_path,
        )
        # 利用者がそのままヒントを書けるよう、書き込み先のディレクトリを用意しておく
        self.store.path(HINTS_DIR).mkdir(parents=True, exist_ok=True)
        path = self.store.path(ESCALATION_FILE)
        path.write_text(report, encoding="utf-8")
        self.log(f"相談が必要です: {path}")

    def _record(
        self,
        state: LoopState,
        target: str,
        action: Action,
        result: RunResult,
        decision: Decision | None,
        before: Evaluation,
        after: Evaluation,
        reason: str | None = None,
    ):
        """reason は、判定のない試行(分解・相談)の理由を既定から変える場合に指定する。"""
        if reason is None:
            reason = decision.reason.value if decision else NO_DECISION_REASONS[action]
        record = {
            "iteration": state.iteration,
            "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "target": target,
            "action": action.value,
            "approach": result.approach,
            "accepted": decision.accepted if decision else None,
            "reason": reason,
            "violations": list(decision.violations) if decision else [],
            "regressions": list(decision.regressions) if decision else [],
            "score_before": before.score,
            "score_after": after.score if after.ok else None,
            "max_score": after.max_score if after.ok else before.max_score,
            "session_id": result.session_id,
            "num_turns": result.num_turns,
            "radiant_error": result.is_error,
            "timed_out": result.timed_out,
            "holdout": self._holdout_score(self._last_holdout),
            "follow_ups": list(self._follow_ups),
        }
        self.store.append_attempt(record)
        verdict = "採用" if decision and decision.accepted else (record["reason"])
        self.log(f"  → {verdict}(点数 {before.score:g} → {record['score_after']})")
