"""大きな Edit を拒否する Claude Code の PreToolUse フック(L5 提案 36)。

L5 第 11〜14 回では、推論時間の大半が出力の生成で、その多くは関数を丸ごと書き写して
置き換える Edit だった(1 回で 1 万〜1.8 万文字)。指示のルールだけでは守られなかったため、
old_string が上限を超える Edit を拒否し、小さく分けるよう伝える。

拒否した時点で出力は生成済みなので、その 1 回分の時間は戻らない。同じ会話で大きな Edit が
続くのを防ぐことが目的である。

old_string と new_string が同じ Edit の拒否(提案 40)は外した(提案 43)。Claude Code が
フックより前の入力の検査でエラーにしており、第 16・17 回ともフックに届かなかったため。

使い方: python -m radiant.loop.edit_hook <上限の文字数>
標準入力に PreToolUse の JSON を受け取り、拒否するときは理由を標準エラーに出して終了コード 2 を返す
(Claude Code は終了コード 2 をツールの拒否として扱い、標準エラーをモデルに渡す)。
"""

import json
import sys

BLOCK_EXIT_CODE = 2


def _edits(payload: dict) -> list[dict] | None:
    """Edit / MultiEdit の個々の変更。それ以外のツールなら None。"""
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input") or {}
    if tool == "Edit":
        return [tool_input]
    if tool == "MultiEdit":
        return [edit for edit in tool_input.get("edits", []) if isinstance(edit, dict)]
    return None


def oversized_edit(payload: dict, max_chars: int) -> int | None:
    """上限を超える old_string の文字数。超えていなければ None。"""
    edits = _edits(payload)
    if not edits:
        return None
    longest = max(len(str(edit.get("old_string", ""))) for edit in edits)
    return longest if longest > max_chars else None


def message(size: int, max_chars: int) -> str:
    return (
        f"この Edit は拒否されました。old_string が {size} 文字あり、上限の {max_chars} 文字を"
        "超えています。関数やファイルの大部分を書き写すと出力に時間がかかり、制限時間を超えます。"
        "old_string は変更する行とその前後数行だけにし、変更箇所ごとに小さな Edit を複数回"
        "行ってください。"
    )


def block_reason(payload: dict, max_chars: int) -> str | None:
    """拒否する理由。通すなら None。max_chars が 0 なら制限しない。"""
    size = oversized_edit(payload, max_chars) if max_chars else None
    return message(size, max_chars) if size is not None else None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        max_chars = int(args[0])
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except (IndexError, ValueError) as error:
        # フック自体の不具合で試行を止めないよう、判定できないときは通す(理由は標準エラーに残す)
        print(f"radiant edit_hook: 判定できないため通します: {error}", file=sys.stderr)
        return 0
    reason = block_reason(payload, max_chars) if isinstance(payload, dict) else None
    if reason is None:
        return 0
    sys.stderr.buffer.write(reason.encode("utf-8"))
    return BLOCK_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
