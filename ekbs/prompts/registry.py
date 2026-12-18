"""提示词目录 + 落盘覆盖。

- **默认值**：各模块里的常量（代码即真相源）
- **覆盖**：``{data_dir}/prompts/overrides.json``，管理台可改；改答案 system 会抬
  ``answer_prompt_revision``，避免旧缓存继续服务
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ekbs.logging import get_logger

log = get_logger(component="prompts")

_LOCK = threading.RLock()
_STORE: "PromptStore | None" = None


@dataclass(frozen=True)
class PromptSpec:
    key: str
    group: str
    title: str
    #: 一句话摘要（目录旁注）
    description: str
    #: 管理台「用途说明」：何时调用、输入输出、改动注意
    usage: str = ""
    #: 占位符说明（给管理台展示，不参与渲染）
    placeholders: str = ""
    #: 改此模板是否抬答案缓存 revision
    bumps_answer_cache: bool = False


def _builtin_defaults() -> dict[str, str]:
    """延迟导入，避免循环依赖。"""
    from ekbs.ingest import figure_caption as fig
    from ekbs.ingest import pipeline as ingest_pipe
    from ekbs.retrieval import answer_verify, numeric
    from ekbs.retrieval import pipeline as answer_pipe
    from ekbs import session as sess

    return {
        "rewrite.pipeline": sess._REWRITE_PIPELINE_SYSTEM,
        "answer.system": answer_pipe.SYSTEM_PROMPT,
        "answer.truncation_notice": answer_pipe.TRUNCATION_NOTICE,
        "numeric.system": numeric.NUMERIC_SYSTEM_PROMPT,
        "answer_verify.system": answer_verify.SYSTEM_PROMPT,
        "figure.caption": fig.CAPTION_PROMPT,
        "ingest.context_prefix": ingest_pipe._CONTEXT_PROMPT,
    }


_SPECS: tuple[PromptSpec, ...] = (
    PromptSpec(
        "rewrite.pipeline",
        "查询改写",
        "查询改写（判定 + 改写 + 扩写）",
        "一次调用：寒暄判定、检索串改写、同义扩写变体。",
        usage=(
            "调用时机：retrieval.query_rewrite.strategy=llm 时，每条用户消息只打这一次模型。\n"
            "模型须输出一行 JSON："
            '{"intent":"meta"|"retrieval","query":"...","variants":["..."]}。\n'
            "intent=meta → 不检索；retrieval → query 作主检索串，variants 作多路召回（0~2 条）。\n"
            "对话历史与最新问题由代码固定注入 user 消息（占位 {history}{question}），本模板只改 system。\n"
            "代码侧仍有实体/不变量校验闸；模型胡写会被拒绝并回落规则合并。"
        ),
        placeholders="{history} {question}（仅 user 侧由代码注入，勿写进本正文当可执行占位）",
    ),
    PromptSpec(
        "answer.system",
        "答案生成",
        "业务问答 · system",
        "正式 RAG 作答：只依据检索到的资料回答用户。",
        usage=(
            "调用时机：检索 + 精排完成后，生成给用户看的最终答案。\n"
            "{context} 会被替换成带引用编号的资料拼装正文，不可删掉该占位符。\n"
            "保存后会抬升答案缓存 revision，旧缓存立即失效（避免旧提示词继续答）。"
        ),
        placeholders="{context}",
        bumps_answer_cache=True,
    ),
    PromptSpec(
        "answer.truncation_notice",
        "答案生成",
        "答案截断提示",
        "模型输出撞到长度上限时，追加给用户的说明句。",
        usage=(
            "不是发给模型的 system，而是服务端在截断后拼到答案末尾的固定文案。\n"
            "改短/改友好口吻即可；保存同样会抬答案缓存 revision。"
        ),
        bumps_answer_cache=True,
    ),
    PromptSpec(
        "numeric.system",
        "答案生成",
        "取数模式 · system",
        "「只抄数字」通道：要求模型按 JSON 从资料里摘数。",
        usage=(
            "调用时机：问句被识别为取数/列表数值类，走 numeric 专用生成而非散文问答。\n"
            "正文里用 <<CONTEXT>> 占位（注意不是 {context}），运行时整段替换为资料。\n"
            "输出契约以代码解析为准（JSON 字段）；乱改格式会导致取数失败回退。"
        ),
        placeholders="<<CONTEXT>>",
    ),
    PromptSpec(
        "answer_verify.system",
        "答案生成",
        "答案充分性核验 · system",
        "生成后的 claim 核验判官（配置默认关闭）。",
        usage=(
            "调用时机：答案已生成且开启 verify 时，二次判断是否充分/是否胡编。\n"
            "默认关闭时改此模板不会影响线上路径；开启后需与核验解析逻辑对齐。"
        ),
    ),
    PromptSpec(
        "figure.caption",
        "入库",
        "图片题注 / 可检索文本",
        "入库时让视觉模型给图写可检索文字。",
        usage=(
            "调用时机：解析流水线处理文档插图（figure）时。\n"
            "产出文本会进入检索索引；写太空或太营销会影响召回质量。\n"
            "装饰小图/壳页在入库规则里会被丢掉，与本提示词无关。"
        ),
    ),
    PromptSpec(
        "ingest.context_prefix",
        "入库",
        "分块上下文前缀（Contextual Retrieval）",
        "给每个分块补一句「这段在文档里讲什么」。",
        usage=(
            "调用时机：分块后、向量化前（Contextual Retrieval）。\n"
            "{title} 文档名、{heading} 章节、{body} 段正文；生成短句会拼在 chunk 前改善检索。\n"
            "改口径后通常需重解析/重嵌入才对存量文档生效。"
        ),
        placeholders="{title} {heading} {body}",
    ),
)


class PromptStore:
    """进程内单例：读盘缓存 + 写盘覆盖。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._mtime: float | None = None
        self._overrides: dict[str, str] = {}
        self._answer_revision: str | None = None
        self.reload(force=True)

    def reload(self, *, force: bool = False) -> None:
        with _LOCK:
            if not self.path.exists():
                self._overrides = {}
                self._answer_revision = None
                self._mtime = None
                return
            mtime = self.path.stat().st_mtime
            if not force and self._mtime is not None and mtime == self._mtime:
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            prompts = raw.get("prompts") if isinstance(raw, dict) else {}
            self._overrides = {
                str(k): str(v)
                for k, v in dict(prompts or {}).items()
                if isinstance(v, str) and v.strip()
            }
            rev = raw.get("answer_prompt_revision") if isinstance(raw, dict) else None
            self._answer_revision = str(rev).strip() if rev else None
            self._mtime = mtime

    def get(self, key: str) -> str:
        self.reload()
        defaults = _builtin_defaults()
        if key not in defaults:
            raise KeyError(f"unknown prompt key: {key}")
        return self._overrides.get(key) or defaults[key]

    def answer_revision(self) -> str:
        self.reload()
        if self._answer_revision:
            return self._answer_revision
        from ekbs.retrieval.pipeline import PROMPT_REVISION

        return str(PROMPT_REVISION)

    def list_items(self) -> list[dict[str, Any]]:
        self.reload()
        defaults = _builtin_defaults()
        out: list[dict[str, Any]] = []
        for spec in _SPECS:
            body = self._overrides.get(spec.key) or defaults[spec.key]
            out.append(
                {
                    "key": spec.key,
                    "group": spec.group,
                    "title": spec.title,
                    "description": spec.description,
                    "usage": spec.usage,
                    "placeholders": spec.placeholders,
                    "bumps_answer_cache": spec.bumps_answer_cache,
                    "body": body,
                    "default_body": defaults[spec.key],
                    "overridden": spec.key in self._overrides,
                    "updated": spec.key in self._overrides,
                }
            )
        return out

    def upsert(self, key: str, body: str, *, actor: str = "") -> dict[str, Any]:
        body = str(body or "")
        if not body.strip():
            raise ValueError("提示词正文不能为空")
        defaults = _builtin_defaults()
        if key not in defaults:
            raise KeyError(f"unknown prompt key: {key}")
        spec = next(s for s in _SPECS if s.key == key)
        with _LOCK:
            self.reload(force=True)
            if body == defaults[key]:
                self._overrides.pop(key, None)
            else:
                self._overrides[key] = body
            if spec.bumps_answer_cache:
                # 勿调 answer_revision()：它会 reload 把尚未落盘的覆盖冲掉
                current = self._answer_revision
                if not current:
                    from ekbs.retrieval.pipeline import PROMPT_REVISION

                    current = str(PROMPT_REVISION)
                self._answer_revision = _next_revision(current)
            self._persist(actor=actor)
        log.info(
            "prompt_upserted",
            key=key,
            overridden=key in self._overrides,
            actor=actor[:64],
            answer_revision=self._answer_revision,
        )
        return next(item for item in self.list_items() if item["key"] == key)

    def reset(self, key: str, *, actor: str = "") -> dict[str, Any]:
        defaults = _builtin_defaults()
        if key not in defaults:
            raise KeyError(f"unknown prompt key: {key}")
        spec = next(s for s in _SPECS if s.key == key)
        with _LOCK:
            self.reload(force=True)
            existed = key in self._overrides
            self._overrides.pop(key, None)
            if existed and spec.bumps_answer_cache:
                current = self._answer_revision
                if not current:
                    from ekbs.retrieval.pipeline import PROMPT_REVISION

                    current = str(PROMPT_REVISION)
                self._answer_revision = _next_revision(current)
            self._persist(actor=actor)
        log.info("prompt_reset", key=key, actor=actor[:64])
        return next(item for item in self.list_items() if item["key"] == key)

    def _persist(self, *, actor: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "updated_by": actor,
            "answer_prompt_revision": self._answer_revision,
            "prompts": dict(self._overrides),
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)
        self._mtime = self.path.stat().st_mtime


def _next_revision(current: str) -> str:
    text = (current or "v0").strip()
    if text.startswith("v") and text[1:].isdigit():
        return f"v{int(text[1:]) + 1}"
    # 自定义 revision：追加 .editN
    import re

    m = re.search(r"\.edit(\d+)$", text)
    if m:
        n = int(m.group(1)) + 1
        return re.sub(r"\.edit\d+$", f".edit{n}", text)
    return f"{text}.edit1"


def set_prompt_store(store: PromptStore | None) -> None:
    global _STORE
    with _LOCK:
        _STORE = store


def _store() -> PromptStore | None:
    return _STORE


def get_prompt(key: str) -> str:
    store = _store()
    if store is None:
        return _builtin_defaults()[key]
    return store.get(key)


def get_prompt_revision() -> str:
    store = _store()
    if store is None:
        from ekbs.retrieval.pipeline import PROMPT_REVISION

        return str(PROMPT_REVISION)
    return store.answer_revision()


def list_prompts() -> list[dict[str, Any]]:
    store = _store()
    if store is not None:
        return store.list_items()
    defaults = _builtin_defaults()
    return [
        {
            "key": spec.key,
            "group": spec.group,
            "title": spec.title,
            "description": spec.description,
            "usage": spec.usage,
            "placeholders": spec.placeholders,
            "bumps_answer_cache": spec.bumps_answer_cache,
            "body": defaults[spec.key],
            "default_body": defaults[spec.key],
            "overridden": False,
            "updated": False,
        }
        for spec in _SPECS
    ]


def upsert_prompt(key: str, body: str, *, actor: str = "") -> dict[str, Any]:
    store = _store()
    if store is None:
        raise RuntimeError("prompt store not initialized")
    return store.upsert(key, body, actor=actor)


def reset_prompt(key: str, *, actor: str = "") -> dict[str, Any]:
    store = _store()
    if store is None:
        raise RuntimeError("prompt store not initialized")
    return store.reset(key, actor=actor)
