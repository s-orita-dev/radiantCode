from pathlib import Path

from radiant.loop.config import LoopConfig
from radiant.loop.evaluate import Check, Evaluation
from radiant.loop.prompts import consult_prompt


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
