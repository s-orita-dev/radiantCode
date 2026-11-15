"""ループの状態と記録(docs/LOOP_PLAN.md 5.5)。

.loop/ は対象プロジェクトの git 管理外のため、radiant による書き換えを git の差分では
検出できない。試行の前後で .loop/ の内容を比較し(logs/ を除く)、変化があれば
保護パス違反として扱い、試行前の内容に戻す。
"""

import hashlib
import json
import os
import re
import time
from dataclasses import asdict
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from radiant.loop.config import LoopConfig
from radiant.loop.evaluate import Evaluation
from radiant.loop.policy import CheckProgress

STATE_FILE = "state.json"
ATTEMPTS_FILE = "attempts.jsonl"
PROGRESS_FILE = "PROGRESS.md"
REPORT_FILE = "report.md"
ESCALATION_FILE = "escalation.md"
STOP_FILE = "stop"
LOCK_FILE = "lock"
LOGS_DIR = "logs"
SUBTASKS_DIR = "subtasks"
HINTS_DIR = "hints"
# 1 項目あたりに保持する「失敗した方法」の件数。指示が長くなりすぎないようにする
MAX_APPROACHES = 10


class Approach(BaseModel):
    iteration: int
    approach: str
    reason: str
    detail: str = ""


class ScorePoint(BaseModel):
    iteration: int
    score: float
    max_score: float


class LoopState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    branch: str
    origin_branch: str  # ループ開始時に利用者がいたブランチ(報告用)
    started_at: str
    iteration: int = 0
    iterations_since_commit: int = 0
    escalation_calls: int = 0
    elapsed_secs: float = 0  # 過去の run で使った時間の合計(max_hours の判定用)
    progress: dict[str, dict] = Field(default_factory=dict)
    approaches: dict[str, list[Approach]] = Field(default_factory=dict)
    history: list[ScorePoint] = Field(default_factory=list)
    last_stop: str | None = None

    def get_progress(self) -> dict[str, CheckProgress]:
        return {key: CheckProgress(**value) for key, value in self.progress.items()}

    def set_progress(self, progress: dict[str, CheckProgress]):
        self.progress = {key: asdict(value) for key, value in progress.items()}

    def add_approach(self, check_id: str, item: Approach):
        items = [*self.approaches.get(check_id, []), item]
        self.approaches[check_id] = items[-MAX_APPROACHES:]


def check_key(check_id: str) -> str:
    """項目 id をファイル名に使える文字列にする(衝突しないようハッシュを付ける)。"""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", check_id)[:80]
    digest = hashlib.sha256(check_id.encode("utf-8")).hexdigest()[:10]
    return f"{safe}-{digest}"


def _write_atomic(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


class Store:
    def __init__(self, config: LoopConfig):
        self.config = config
        self.dir = config.state_dir

    def path(self, *parts: str) -> Path:
        return self.dir.joinpath(*parts)

    # ---- 状態 ----

    def load(self) -> LoopState | None:
        path = self.path(STATE_FILE)
        if not path.exists():
            return None
        return LoopState.model_validate_json(path.read_text(encoding="utf-8"))

    def save(self, state: LoopState):
        _write_atomic(self.path(STATE_FILE), state.model_dump_json(indent=2))

    def append_attempt(self, record: dict):
        self.dir.mkdir(parents=True, exist_ok=True)
        with self.path(ATTEMPTS_FILE).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def read_attempts(self, limit: int | None = None) -> list[dict]:
        path = self.path(ATTEMPTS_FILE)
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        if limit is not None:
            lines = lines[-limit:]
        return [json.loads(line) for line in lines if line.strip()]

    def write_log(self, iteration: int, text: str) -> Path:
        path = self.path(LOGS_DIR, f"{iteration}.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    # ---- 項目ごとのメモ(分解した手順、Claude のヒント) ----

    def read_note(self, kind: str, check_id: str) -> str:
        path = self.path(kind, check_key(check_id) + ".md")
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def write_note(self, kind: str, check_id: str, text: str):
        _write_atomic(self.path(kind, check_key(check_id) + ".md"), text)

    def clear_notes(self, check_id: str):
        for kind in (SUBTASKS_DIR, HINTS_DIR):
            self.path(kind, check_key(check_id) + ".md").unlink(missing_ok=True)

    # ---- 停止要求とロック ----

    def stop_requested(self) -> bool:
        return self.path(STOP_FILE).exists()

    def request_stop(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path(STOP_FILE).write_text(time.strftime("%Y-%m-%dT%H:%M:%S"), encoding="utf-8")

    def clear_stop(self):
        self.path(STOP_FILE).unlink(missing_ok=True)

    # ---- 改ざん検出 ----

    def snapshot(self) -> dict[str, bytes]:
        """.loop/ の内容。試行の前に取り、後で比較・復元する。

        logs/ はループ自身が試行後に書く。stop は試行中に利用者が radiant loop stop で
        作ることがあり、lock は実行中のループが持つ。いずれも比較の対象外とする。
        """
        result = {}
        if not self.dir.exists():
            return result
        for path in self.dir.rglob("*"):
            relative = path.relative_to(self.dir).as_posix()
            if relative in {STOP_FILE, LOCK_FILE} or relative.startswith(LOGS_DIR + "/"):
                continue
            if path.is_file():
                result[relative] = path.read_bytes()
        return result

    def tampered(self, before: dict[str, bytes]) -> list[str]:
        after = self.snapshot()
        names = set(before) | set(after)
        return sorted(f".loop/{name}" for name in names if before.get(name) != after.get(name))

    def restore(self, before: dict[str, bytes]):
        for name in set(self.snapshot()) - set(before):
            self.path(name).unlink(missing_ok=True)
        for name, data in before.items():
            path = self.path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    # ---- 人と radiant が読む文書 ----

    def write_progress(self, state: LoopState, evaluation: Evaluation):
        _write_atomic(self.path(PROGRESS_FILE), render_progress(self.config, state, evaluation))

    def write_report(self, state: LoopState, evaluation: Evaluation, reason: str):
        text = render_progress(self.config, state, evaluation, title="radiant loop 終了報告")
        text += f"\n## 停止理由\n\n{reason}\n"
        _write_atomic(self.path(REPORT_FILE), text)


def _score(evaluation: Evaluation) -> str:
    if not evaluation.ok:
        return f"採点できません({evaluation.error})"
    return f"{evaluation.score:g} / {evaluation.max_score:g}"


def render_progress(
    config: LoopConfig, state: LoopState, evaluation: Evaluation, title: str = "PROGRESS"
) -> str:
    progress = state.get_progress()
    lines = [
        f"# {title}",
        "",
        "このファイルは radiant loop が生成します。編集しないでください。",
        "",
        f"- 仕様書: {config.goal.spec}",
        f"- ブランチ: {state.branch}(開始元: {state.origin_branch})",
        f"- 試行回数: {state.iteration}(最後のコミットから {state.iterations_since_commit} 回)",
        f"- 現在の点数: {_score(evaluation)}",
        "",
        "## 点数の推移",
        "",
    ]
    lines += [f"- 試行 {p.iteration}: {p.score:g} / {p.max_score:g}" for p in state.history[-20:]]
    lines += ["", "## 不合格の項目", ""]
    for check in evaluation.failed:
        item = progress.get(check.id, CheckProgress())
        status = "保留" if item.parked else f"失敗 {item.failures} 回"
        lines.append(f"- `{check.id}`({status})")
    if not evaluation.failed:
        lines.append("- なし")
    return "\n".join(lines) + "\n"
