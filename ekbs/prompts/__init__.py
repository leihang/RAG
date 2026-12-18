"""可配置提示词模板（管理台可查可改；默认值仍来自代码常量）。"""

from ekbs.prompts.registry import (
    PromptSpec,
    PromptStore,
    get_prompt,
    get_prompt_revision,
    list_prompts,
    reset_prompt,
    set_prompt_store,
    upsert_prompt,
)

__all__ = [
    "PromptSpec",
    "PromptStore",
    "get_prompt",
    "get_prompt_revision",
    "list_prompts",
    "reset_prompt",
    "set_prompt_store",
    "upsert_prompt",
]
