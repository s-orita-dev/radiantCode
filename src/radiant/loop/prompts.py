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
        lines.append(f"他の不合格の項目: {shown}{more}")
    return lines


def _approaches(approaches: list[Approach]) -> list[str]:
    if not approaches:
        return []
    lines = ["", "## この項目で過去に試して失敗した方法", ""]
    for item in approaches:
        detail = f"({item.detail})" if item.detail else ""
        lines.append(f"- {item.approach} → {item.reason}{detail}")
    return lines


def _last_regression(approaches: list[Approach]) -> list[str]:
    """直前の試行が後退で不採用になっていれば、壊した項目を伝える(レベル 0 でも渡す)。

    L5 の実地試験で、何を壊したかを知らないまま同じ項目を続けて壊す試行が続いた。
    過去の方法の一覧はレベル 1 から渡すが、壊した項目は次の試行ですぐ役立つため先に渡す。
    """
    if not approaches or approaches[-1].reason != "regression" or not approaches[-1].detail:
        return []
    last = approaches[-1]
    return [
        "",
        "## 前回の試行で壊した項目",
        "",
        f"前回の試行({last.approach})は、合格していた次の項目を壊したため破棄されました:",
        last.detail,
        "",
        "これらの項目も合格したままになるよう、実装する前に該当するテストの入力と期待値を確認してください。",
    ]


def _rules(config: LoopConfig) -> list[str]:
    protected = ", ".join(config.guard.all_protected)
    lines = [
        "",
        "## ルール",
        "",
        "- すでに合格している項目を壊すと、この試行はすべて破棄されます。",
        "- テストの入力や期待値を条件分岐などでそのまま実装に書く(決め打ちする)ことは"
        "禁止です。検出すると試行はすべて破棄されます。仕様に沿って一般的に動く実装にしてください。",
        f"- 次のパスは変更禁止です。変更すると試行はすべて破棄されます: {protected}",
        # L5 第 11〜13 回では、Edit の出力が生成時間の大半を占めていた。大きな Edit は
        # 7 割の行が変更なしで、関数を丸ごと書き写して置き換えていた(1 回で 15 分近くかかる例も)
        "- Edit の old_string は、変更する行とその前後数行だけにしてください。"
        "関数やファイルの大部分を書き写して置き換えると、出力に時間がかかり、"
        "制限時間を超えて試行が破棄されます。大きな変更は、小さな Edit を複数回に分けてください。",
        # L5 第 15〜18 回では、各回 35〜47 回、old_string と new_string が同じ Edit を送っていた。
        # 原因は「すでに当たった Edit の送り直し」と「new_string に変更を書けていない」の 2 通り。
        # 「すでに当たっている」とだけ伝えた提案 45 は効かなかったため、
        # 両方に合う文言にした(提案 47)
        "- Edit が「No changes to make」を返したら、old_string と new_string が同じです。"
        "その変更がすでに当たっているか、new_string に変更を書けていません。"
        "同じ Edit を送り直さず、Read で該当行を確かめてから、"
        "変えたい箇所だけを new_string に書いてください。",
        "- 確認やデバッグのために作ったファイルは、作業の最後に削除してください。",
        "- git commit / push / ブランチの切り替えはしないでください。",
        "- radiant stop など、推論バックエンドを止める操作はしないでください。",
        f"- 作業の最後に `{_eval_command(config)}` を実行して、結果を確認してください。",
        "- 最後の応答の 1 行目に「方法: <今回とった方法を 1 文で>」と書いてください。",
    ]
    implementation = config.guard.implementation_paths
    if implementation:
        lines.insert(
            -1,
            f"- 実装は次のパスに書いてください: {', '.join(implementation)}。"
            "それ以外に新しく作ったファイルは、評価の前に破棄されます。",
        )
    return lines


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
    # 他の項目も一緒に通してよいとした第 14・15 回は、まとめて通る採用が増えず、非公開の
    # 点数が下がった(提案 38 で戻した)。ただし他の項目を強く禁じる文言までは戻さない
    lines += ["", "目標: この項目を通すこと。"]
    if action in (Action.ALTERNATIVE, Action.RETRY_PARKED):
        lines += _approaches(approaches)
        if approaches:
            lines += ["", "**上の方法とは異なる方法をとってください。** 同じ方法は失敗します。"]
    else:
        lines += _last_regression(approaches)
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
    config: LoopConfig,
    evaluation: Evaluation,
    target: Check,
    approaches: list[Approach],
    hints: str = "",
) -> str:
    """調査専用の試行(レベル 2)。コードは変更させず、手順だけを応答に書かせる。

    hints は、分解より先に相談した場合のヒント。手順をヒントに沿って組み立てさせる。
    """
    lines = _common(config, evaluation, target)
    lines += [
        "",
        "この項目は何度か失敗しています。**今回はコードを変更せず、調査だけをしてください。**",
        "(この試行で行ったファイルの変更は、すべて破棄されます)",
    ]
    lines += _approaches(approaches)
    if hints.strip():
        lines += [
            "",
            "## 助言",
            "",
            hints.strip(),
            "",
            "この助言に沿っても通らなかった原因を調べ、助言を踏まえた手順にしてください。",
        ]
    lines += [
        "",
        "## してほしいこと",
        "",
        "1. 仕様書、テスト、関連するコードを読み、失敗の原因の仮説を立てる",
        "2. 項目を通すための、小さく確認しやすい手順を 3〜5 個に分ける"
        "(各手順に、根拠になったファイルと行を書く)",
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


HINT_BEGIN = "[ヒントここから]"
HINT_END = "[ヒントここまで]"


def consult_prompt(
    config: LoopConfig,
    evaluation: Evaluation,
    target: Check,
    approaches: list[Approach],
    subtasks: str,
    previous_hints: str = "",
) -> str:
    """レベル 3(escalation.mode = "claude")で、相談役の Claude に渡す指示。

    previous_hints は、この項目に以前書いたヒント(保留からの再挑戦の前に相談し直す場合)。
    """
    lines = [
        "あなたは、ローカルの小型モデル(以下 radiant)が自律ループで実装している"
        "アプリの助言役です。",
        "radiant は評価項目を 1 つずつ通す試行を繰り返していますが、次の項目が打開策を試しても"
        "通りません。仕様書、テスト、現在のコードを読み、radiant が次の試行で使えるヒントを"
        "書いてください。",
        "",
        f"- 仕様書: {config.goal.spec}",
        f"- 現在の点数: {evaluation.score:g} / {evaluation.max_score:g}",
        f"- 評価コマンド: `{_eval_command(config)}`",
        "",
        f"## 通らない項目: {target.id}",
        "",
        "```",
        target.message or "(メッセージなし)",
        "```",
    ]
    lines += _approaches(approaches)
    if subtasks:
        lines += ["", "## radiant が調査で作った手順", "", subtasks.strip()]
    if previous_hints.strip():
        lines += [
            "",
            "## 以前のヒント(これでは通らず、この項目は保留になりました)",
            "",
            previous_hints.strip(),
            "",
            "保留の間に他の項目の実装が進んでいます。現在のコードを読み直し、"
            "以前のヒントの前提がまだ正しいかを確かめてから、新しいヒントを書いてください。",
        ]
    lines += [
        "",
        "## ヒントの書き方",
        "",
        "- ファイルは変更しないでください(読むためのツールしか使えません)。",
        "- radiant は小さなモデルです。これまでの失敗から、何を見落としているかを特定し、"
        "実装の方針を具体的に書いてください(どの関数のどの処理をどう変えるか)。",
        "- すでに合格している項目を壊さない方法にしてください。",
        "- テストの入力や期待値をそのまま条件分岐に書く方法(決め打ち)は勧めないでください。",
        "- コード全体は書かず、10 行以内にまとめてください。",
        f"- 最後の応答に、ヒントを {HINT_BEGIN} と {HINT_END} で囲んで書いてください。",
    ]
    return "\n".join(lines) + "\n"


def extract_hint(text: str) -> str:
    """相談の応答からヒントの部分を取り出す。目印がなければ応答全体を使う。"""
    start = text.find(HINT_BEGIN)
    end = text.find(HINT_END, start + 1) if start >= 0 else -1
    if start >= 0 and end > start:
        return text[start + len(HINT_BEGIN) : end].strip()
    return text.strip()


# ファイルを 1 つも変更せずに応答を終えた試行に、同じ会話で送る催促
NUDGE_PROMPT = (
    "まだファイルを 1 つも変更していません。分析だけで終わらせず、"
    "実際にコードを変更して項目を通してください。"
    "最後の応答の 1 行目には「方法: <今回とった方法を 1 文で>」と書いてください。\n"
)

# ファイルを読まずに手順を書いた分解の試行に、同じ会話で送る調べ直しの依頼
DECOMPOSE_NUDGE_PROMPT = (
    "まだファイルを 1 つも読んでいません。仕様書、テスト、関連するコードを実際に読んでから、"
    f"原因の仮説と手順を {PLAN_BEGIN} 〜 {PLAN_END} の形式で書き直してください。"
    "各手順には、根拠になったファイルと行を書いてください。\n"
)
