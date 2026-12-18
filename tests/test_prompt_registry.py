"""提示词 registry：默认值、覆盖落盘、答案 revision 抬升。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ekbs.prompts.registry import (
    PromptStore,
    get_prompt,
    get_prompt_revision,
    list_prompts,
    set_prompt_store,
)


@pytest.fixture()
def prompt_store(tmp_path: Path):
    store = PromptStore(tmp_path / "prompts" / "overrides.json")
    set_prompt_store(store)
    yield store
    set_prompt_store(None)


def test_list_includes_rewrite_and_answer(prompt_store: PromptStore) -> None:
    items = list_prompts()
    keys = {i["key"] for i in items}
    assert "rewrite.pipeline" in keys
    assert "answer.system" in keys
    assert "meta_judge.system" not in keys
    assert all(not i["overridden"] for i in items)


def test_upsert_and_get_hot_reload(prompt_store: PromptStore, tmp_path: Path) -> None:
    before = get_prompt_revision()
    item = prompt_store.upsert("answer.system", "自定义答案提示词\n{context}", actor="1")
    assert item["overridden"] is True
    assert get_prompt("answer.system").startswith("自定义答案提示词")
    assert get_prompt_revision() != before
    # 新 store 读同一文件也能拿到覆盖
    other = PromptStore(tmp_path / "prompts" / "overrides.json")
    assert other.get("answer.system").startswith("自定义答案提示词")


def test_reset_restores_default(prompt_store: PromptStore) -> None:
    default = get_prompt("rewrite.pipeline")
    prompt_store.upsert("rewrite.pipeline", "临时改写流水线文案 JSON only", actor="1")
    assert get_prompt("rewrite.pipeline") == "临时改写流水线文案 JSON only"
    prompt_store.reset("rewrite.pipeline", actor="1")
    assert get_prompt("rewrite.pipeline") == default


def test_unknown_key_raises(prompt_store: PromptStore) -> None:
    with pytest.raises(KeyError):
        prompt_store.get("no.such.key")
