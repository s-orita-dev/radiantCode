from pathlib import Path

from radiant.loop.config import LoopConfig
from radiant.loop.evaluate import Check, Evaluation
from radiant.loop.prompts import consult_prompt, decompose_prompt


def _consult(previous: str) -> str:
    config = LoopConfig(root=Path("."))
    target = Check("t", False, 1, "expected <em>")
    evaluation = Evaluation(checks=[target, Check("ok", True, 1)])
    return consult_prompt(config, evaluation, target, [], "", previous)


def test_consult_prompt_includes_previous_hints():
    prompt = _consult("エスケープの後に置換する")
    assert "以前のヒント(これでは通らず" in prompt
    assert "エスケープの後に置換する" in prompt
    assert "前提がまだ正しいか" in prompt


def test_consult_prompt_without_previous_hints():
    prompt = _consult("  ")
    assert "以前のヒント" not in prompt


def test_decompose_prompt_includes_hints_when_consulted_first():
    config = LoopConfig(root=Path("."))
    target = Check("t", False, 1, "expected <em>")
    evaluation = Evaluation(checks=[target])
    prompt = decompose_prompt(config, evaluation, target, [], "強調はエスケープの後に処理する")
    assert "## 助言" in prompt and "強調はエスケープの後に処理する" in prompt
    assert "## 助言" not in decompose_prompt(config, evaluation, target, [])


def test_implement_prompt_allows_related_items_and_small_edits():
    # 提案 33・34: 他の項目を禁じない、Edit は小さく分ける
    from radiant.loop.policy import Action
    from radiant.loop.prompts import implement_prompt

    config = LoopConfig(root=Path("."))
    target = Check("t", False, 1, "expected <em>")
    evaluation = Evaluation(checks=[target, Check("u", False, 1)])
    prompt = implement_prompt(config, Action.IMPLEMENT, evaluation, target, [], "", "")
    assert "他の不合格の項目: u" in prompt
    assert "対象外" not in prompt and "手を出さない" not in prompt
    # 提案 38 で「一緒に通してよい」は戻した
    assert "一緒に通して" not in prompt and "目標: この項目を通すこと。" in prompt
    assert "old_string は、変更する行とその前後数行だけ" in prompt
    # 提案 45・47: 変更のない Edit の送り直しを止め、2 通りの原因を伝える
    assert "No changes to make" in prompt and "送り直さず" in prompt
    assert "すでに当たっているか、new_string に変更を書けていません" in prompt
    assert "Read で該当行を確かめて" in prompt
