"""pytest の JUnit XML を評価項目に変換する(docs/LOOP_PLAN.md 4.3)。

対象プロジェクトの環境で pytest を実行し、XML の解釈は radiant のプロセス内で行う。
対象プロジェクトに radiant をインストールしなくてよいようにするため。
"""

import xml.etree.ElementTree as ElementTree
from pathlib import Path

from radiant.loop.evaluate import MESSAGE_LIMIT, Check


def _message(element: ElementTree.Element) -> str:
    parts = [element.get("message", ""), (element.text or "").strip()]
    return "\n".join(part for part in parts if part)[:MESSAGE_LIMIT]


def parse_junit(path: Path) -> list[Check]:
    """テストケースを 1 項目として返す。

    - id は「classname::name」。classname からファイルパスへの変換はクラスの有無で
      曖昧になるため行わず、pytest が出力した値をそのまま使う。
    - スキップは不合格として扱う。テストは保護されているため、スキップが起きるのは
      importorskip など「実装がまだない」場合が主で、合格に数えると採点が甘くなる。
    - 収集エラー(import 失敗など)も、pytest が出力する testcase 要素として不合格になる。
    """
    root = ElementTree.parse(path).getroot()
    checks: list[Check] = []
    seen: dict[str, int] = {}
    for case in root.iter("testcase"):
        base = f"{case.get('classname', '')}::{case.get('name', '')}"
        # 同じ id が複数ある場合(同名のテストなど)も、項目として区別できるようにする
        seen[base] = seen.get(base, 0) + 1
        check_id = base if seen[base] == 1 else f"{base}#{seen[base]}"
        problem = next(
            (case.find(tag) for tag in ("failure", "error") if case.find(tag) is not None), None
        )
        skipped = case.find("skipped")
        if problem is not None:
            checks.append(Check(check_id, False, message=_message(problem)))
        elif skipped is not None:
            checks.append(Check(check_id, False, message="skipped: " + _message(skipped)))
        else:
            checks.append(Check(check_id, True))
    return checks
