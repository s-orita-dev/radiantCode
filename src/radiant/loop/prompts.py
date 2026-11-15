"""radiant への指示の生成(docs/LOOP_PLAN.md 5.2、6 章)。

毎回新しい会話で実行するため、必要な情報(目標、点数、失敗した方法、分解した手順、
ヒント)はすべて指示に含める。前回の会話には頼らない。
"""

import shlex

from radiant.loop.config import LoopConfig
from radiant.loop.evaluate import Check, Evaluation
from radiant.loop.policy import Action
from radiant.loop.state import Approach

PLAN_BEGIN = "[手順ここから]"
PLAN_END = "[手順ここまで]"
# 失敗内容は 1 項目 2,000 文字までだが、他の項目の一覧は短くする
OTHER_FAILURES_LIMIT = 10


def _eval_command(config: LoopConfig) -> str:
    command = config.eval.pytest_command if config.eval.builtin else config.eval.command
    return shlex.join(command)


def _common(config: LoopConfig, evaluation: Evaluation, target: Check) -> list[str]:
    others = [check.id for check in evaluation.failed if check.id != target.id]
    lines = [
        f"あなたは {config.goal.spec} の仕様に沿ってアプリを実装しています。",
        "進捗の概要は .loop/PROGRESS.md にあります(読むだけにしてください)。",
        "",
        f"## 今回の対象項目: {target.id}",
        "",
        "失敗内容:",
        "```",
        target.message or "(メッセージなし)",
        "```",
        "",
        f"現在の点数: {evaluation.score:g} / {evaluation.max_score:g}",
    ]
    if others:
        shown = ", ".join(others[:OTHER_FAILURES_LIMIT])
        more = (
            f" ほか {len(others) - OTHER_FAILURES_LIMIT} 件"
            if len(others) > OTHER_FAILURES_LIMIT
            else ""
        )
        lines.append(f"他の不合格の項目(今回は対象外): {shown}{more}")
    return lines


def _approaches(approaches: list[Approach]) -> list[str]:
    if not approaches:
        return []
    lines = ["", "## この項目で過去に試して失敗した方法", ""]
    for item in approaches:
        detail = f"({item.detail})" if item.detail else ""
        lines.append(f"- {item.approach} → {item.reason}{detail}")
    return lines


def _rules(config: LoopConfig) -> list[str]:
    protected = ", ".join(config.guard.all_protected)
    return [
        "",
        "## ルール",
        "",
        "- すでに合格している項目を壊すと、この試行はすべて破棄されます。",
        f"- 次のパスは変更禁止です。変更すると試行はすべて破棄されます: {protected}",
        "- git commit / push / ブランチの切り替えはしないでください。",
        "- radiant stop など、推論バックエンドを止める操作はしないでください。",
        f"- 作業の最後に `{_eval_command(config)}` を実行して、結果を確認してください。",
        "- 最後の応答の 1 行目に「方法: <今回とった方法を 1 文で>」と書いてください。",
    ]


def implement_prompt(
    config: LoopConfig,
    action: Action,
    evaluation: Evaluation,
    target: Check,
    approaches: list[Approach],
    subtasks: str,
    hints: str,
) -> str:
    lines = _common(config, evaluation, target)
    lines += ["", "目標: この項目を 1 つだけ通すこと。他の項目には手を出さないでください。"]
    if action in (Action.ALTERNATIVE, Action.RETRY_PARKED):
        lines += _approaches(approaches)
        if approaches:
            lines += ["", "**上の方法とは異なる方法をとってください。** 同じ方法は失敗します。"]
    if action == Action.RETRY_PARKED:
        lines += [
            "",
            "この項目は一度保留になりましたが、他の実装が進んだため再挑戦します。",
            "まず現在のコードを読み直し、以前と前提が変わっていないか確認してください。",
        ]
    if subtasks:
        lines += [
            "",
            "## 調査で作った手順",
            "",
            subtasks.strip(),
            "",
            "まだ終わっていない最初の手順から進めてください。",
        ]
    if hints:
        lines += ["", "## 助言", "", hints.strip()]
    lines += _rules(config)
    return "\n".join(lines) + "\n"


def decompose_prompt(
    config: LoopConfig, evaluation: Evaluation, target: Check, approaches: list[Approach]
) -> str:
    """調査専用の試行(レベル 2)。コードは変更させず、手順だけを応答に書かせる。"""
    lines = _common(config, evaluation, target)
    lines += [
        "",
        "この項目は何度か失敗しています。**今回はコードを変更せず、調査だけをしてください。**",
        "(この試行で行ったファイルの変更は、すべて破棄されます)",
    ]
    lines += _approaches(approaches)
    lines += [
        "",
        "## してほしいこと",
        "",
        "1. 仕様書、テスト、関連するコードを読み、失敗の原因の仮説を立てる",
        "2. 項目を通すための、小さく確認しやすい手順を 3〜5 個に分ける",
        "3. 最後の応答に、次の形式で書く",
        "",
        PLAN_BEGIN,
        "原因の仮説: ...",
        "1. ...",
        "2. ...",
        PLAN_END,
    ]
    return "\n".join(lines) + "\n"


def extract_plan(text: str) -> str:
    """調査結果から手順の部分を取り出す。目印がなければ応答全体を使う。"""
    start = text.find(PLAN_BEGIN)
    end = text.find(PLAN_END, start + 1) if start >= 0 else -1
    if start >= 0 and end > start:
        return text[start + len(PLAN_BEGIN) : end].strip()
    return text.strip()


def escalation_report(
    config: LoopConfig,
    evaluation: Evaluation,
    target: Check,
    approaches: list[Approach],
    subtasks: str,
    hint_path: str,
) -> str:
    """レベル 3(escalation.mode = "stop")で利用者に渡す相談メモ。"""
    lines = [
        "# radiant loop からの相談",
        "",
        f"項目 `{target.id}` が、打開策を試しても通りませんでした。",
        f"方針やヒントを `{hint_path}` に書いてから、radiant loop run で再開してください。",
        "ヒントは次回以降の指示に含まれます(書かずに再開しても続行します)。",
        "",
        f"- 仕様書: {config.goal.spec}",
        f"- 現在の点数: {evaluation.score:g} / {evaluation.max_score:g}",
        "",
        "## 失敗内容",
        "",
        "```",
        target.message or "(メッセージなし)",
        "```",
    ]
    lines += _approaches(approaches)
    if subtasks:
        lines += ["", "## 調査で作った手順", "", subtasks.strip()]
    return "\n".join(lines) + "\n"
