#!/usr/bin/env bash
# radiant を非対話モード(claude -p)で 1 回実行し、結果の要約を JSON 1 行で標準出力に出す。
#
# 使い方:
#   run.sh PROMPT_FILE [SESSION_ID]
#     PROMPT_FILE : radiant への指示を書いたファイル(UTF-8)
#     SESSION_ID  : 指定すると、その会話の続きとして実行する(レビュー指摘の差し戻し用)
#
# 環境変数:
#   RADIANT_MAX_TURNS : 1 回の実行で許すターン数(既定 80)
#
# 出力: {"session_id": ..., "is_error": ..., "num_turns": ..., "duration_s": ..., "result": ..., "log": ...}
# 全イベントは .state/delegate/<時刻>.jsonl に保存する(.state は git 管理外)。
set -euo pipefail

prompt_file=${1:?PROMPT_FILE を指定してください}
session_id=${2:-}
max_turns=${RADIANT_MAX_TURNS:-80}

if [[ ! -f "$prompt_file" ]]; then
    echo "指示ファイルがありません: $prompt_file" >&2
    exit 2
fi
if [[ -n "$session_id" && ! "$session_id" =~ ^[0-9a-fA-F-]{36}$ ]]; then
    echo "SESSION_ID の形式が不正です: $session_id" >&2
    exit 2
fi

repo_root=$(cd "$(dirname "$0")/../../.." && pwd)
cd "$repo_root"

# 呼び出し元(Claude Code のセッション)から引き継いだ変数を外す。
# - CLAUDE*: 親セッションの通信ソケットや認証情報を子の claude が拾わないようにする
# - radiant の設定用環境変数: 委譲実行では radiant.toml だけを設定の正とし、
#   呼び出し元の環境によって接続先(engine / port)が変わらないようにする
while IFS= read -r name; do
    unset "$name"
done < <(env | grep -oE '^(CLAUDE[A-Z0-9_]*|(SERVER|PROXY|EOCC|GUARD|GUI)_[A-Z0-9_]+|GUARD|RADIANT_CONFIG)=' | cut -d= -f1 || true)
export PYTHONIOENCODING=utf-8

log_dir=.state/delegate
mkdir -p "$log_dir"
log="$log_dir/$(date +%Y%m%d-%H%M%S).jsonl"

args=(-p --output-format stream-json --verbose --max-turns "$max_turns")
if [[ -n "$session_id" ]]; then
    args+=(--resume "$session_id")
fi

start=$(date +%s)
# 指示は標準入力で渡す(引用符や改行を含む日本語をコマンドライン経由で壊さないため)
set +e
uv run radiant "${args[@]}" <"$prompt_file" >"$log" 2>"$log.err"
status=$?
set -e
elapsed=$(($(date +%s) - start))

# stream-json の最後の result イベントから要約を作る
uv run python -I - "$log" "$status" "$elapsed" <<'EOF'
import json
import sys

# -I は PYTHONIOENCODING も無視するため、出力の文字コードはここで UTF-8 に固定する
sys.stdout.reconfigure(encoding="utf-8")
log, status, elapsed = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
result = None
with open(log, encoding="utf-8", errors="replace") as handle:
    for line in handle:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "result":
            result = event
summary = {
    "exit_code": status,
    "session_id": result.get("session_id") if result else None,
    "is_error": result.get("is_error", True) if result else True,
    "subtype": result.get("subtype") if result else "no_result",
    "num_turns": result.get("num_turns") if result else None,
    "duration_s": elapsed,
    "result": (result.get("result") or "")[-4000:] if result else "",
    "log": log,
}
print(json.dumps(summary, ensure_ascii=False))
EOF
