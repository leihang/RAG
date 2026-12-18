"""多轮会话上下文与查询改写（`00` §2.1、`04` §5.5、`01` §5.5 的 ``ekbs_session_ctx``）。

两件事放在一起，因为它们共用同一份历史：

1. **会话上下文**：落 ``ekbs_session_ctx``（**替代 Redis Hash**），主键是
   ``(conversation_id, dingtalk_userid)`` —— 群聊的 ``conversation_id`` 是**共享**的，
   因此必须带用户维度，否则群里的 A 会读到 B 的上下文（`01` §5.5 的注释、
   ``session.group_share_context`` 默认 false）。TTL 由 ``context_ttl_seconds`` 控制，
   保留轮数由 ``context_max_turns`` 控制。
2. **查询改写**：`00` §2.1 把「查询改写」列为链路第一步，触发条件是**多轮对话**。
   策略可配（管理台的 Prompt 模板对应 ``llm`` 策略）：

   * ``off``：不改写；
   * ``heuristic``：规则指代/追问合并（测试与显式覆盖）；寒暄用正则闸；
   * ``llm``（默认）：判官判定寒暄/求助 → 单轮润色 / 多轮改写 → 扩写角度
     （mock 下改写跳过为 ``llm_skipped``，扩写仍看 expand_llm）。

**为什么要改写而不是直接把历史塞给检索**：FAISS/FTS5 是对「一个查询串」召回的，
把历史对话整段拼进去会稀释查询向量（相似度被无关轮次拉平），实测通常反而降召回。
"""

from __future__ import annotations

import contextvars
import time
import json
import re
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any, Sequence

from ekbs.config import Settings
from ekbs.db import Database
from ekbs.logging import get_logger

log = get_logger(component="session")

#: 同一次提问里，模型扩写出的问法。检索在改写之后才读变体，用任务内变量传过去，
#: 避免并发请求共用一个改写器字段。
_angle_cache: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "ekbs_query_angles", default=None
)
_ANGLE_MAX_CHARS = 80
_ANGLE_LINE = re.compile(r"^(?:\d+\s*[\.、\)]\s*|[-*•]\s*)")

#: 嵌入「查询改写」唯一模板的铁律段落（代码侧校验闸仍独立执行）。
_QUERY_INVARIANT_RULES = (
    "【不变量】"
    "保留原问年份/月份/季度与店名/部门/表名/指标名，禁止偷换删除；"
    "聚合口径：原问含合计/总计/总额/汇总/累计时，输出须仍含其一（合计↔总额可同义，禁止改成「分月明细」或去掉合计/总额）；"
    "禁止改写成相加/汇总计算；禁止臆造人名/制度号/商户；"
    "已自包含则原样输出；口语/因果追问只补主体或指代，禁止改成「…的原因/位置」等名词短语；"
    "寒暄求助 → intent=meta、query 原样、variants=[]。\n"
)

#: 查询改写唯一可运营模板：一次调用完成 判定 + 改写 + 扩写变体。
#: user 侧固定注入 history/question（见 ``_REWRITE_PIPELINE_USER``），不单独暴露。
_REWRITE_PIPELINE_SYSTEM = (
    "企业知识库查询改写：据历史与最新问题判定，并改写成一条可检索问句。\n"
    "只输出一行 JSON："
    '{"intent":"chat"|"retrieval","reply":"...","query":"...","variants":[]}\n'
    "intent 由你判断：chat=不是在查资料、是在跟人说话，reply 写给用户的话，query 留空；"
    "retrieval=要查制度、数据、人物、位置或追问，reply 留空（拿不准用 retrieval）。\n"
    f"{_QUERY_INVARIANT_RULES}"
    "query：retrieval 须自包含，多轮只补指代/主体/期间。"
    "variants 必须为 []，不要另给同义问法。\n"
    "例：史「青禾店2024年12月用水量」+「2025年啦」→ "
    "{\"intent\":\"retrieval\",\"query\":\"青禾店2025年用水量\",\"variants\":[]}；"
    "史「年假有多少天」+「那它需要提前几天申请」→ "
    "{\"intent\":\"retrieval\",\"query\":\"年假申请需要提前几天\",\"variants\":[]}。\n"
)

_REWRITE_PIPELINE_USER = (
    "对话历史（最近一轮，可为空）：\n{history}\n\n"
    "最新问题：{question}"
)

_WEEKDAY_CN = "一二三四五六日"


def format_entry_caller(
    *,
    now: datetime | None = None,
    nick: str = "",
    dept: str = "",
    title: str = "",
) -> str:
    """入口模型每轮附上的时间与用户。没有姓名时只给日期。"""
    from ekbs.clock import now_naive

    moment = now_naive(now)
    lines = [
        f"【当前时间】{moment.year}年{moment.month}月{moment.day}日，星期{_WEEKDAY_CN[moment.weekday()]}"
    ]
    who: list[str] = []
    if (nick or "").strip():
        who.append(nick.strip())
    if (dept or "").strip():
        who.append(f"部门：{dept.strip()}")
    if (title or "").strip():
        who.append(f"岗位：{title.strip()}")
    if who:
        lines.append("【当前用户】" + "，".join(who))
    return "\n".join(lines)


_CHAT_MONTH_DAY_RE = re.compile(r"(?:(20\d{2})年)?(\d{1,2})月(\d{1,2})[日号]")


def chat_reply_states_other_date(reply: str, *, now: datetime | None = None) -> bool:
    """闲聊回复里出现了不是今天的公历日期。入口模型不该凭记忆报春节这类日子。"""
    from ekbs.clock import now_naive

    moment = now_naive(now)
    for match in _CHAT_MONTH_DAY_RE.finditer(reply or ""):
        year = int(match.group(1) or moment.year)
        month = int(match.group(2))
        day = int(match.group(3))
        if (year, month, day) != (moment.year, moment.month, moment.day):
            return True
    return False

def _rewrite_template_has_output_contract(template: str) -> bool:
    """只有明确要求 JSON intent 时才算已有输出契约。

    「仅输出一句话 / 改写结果」不能当契约：那会把闲聊话术当成检索句，
    还会挡住下面的 chat|retrieval 路由说明。
    """
    text = template or ""
    return '"intent"' in text or "'intent'" in text


#: 运营模板常见的「只吐一句话」收尾；与 JSON 路由冲突时要抹掉再附契约。
_REWRITE_ONELINER_TAIL_RE = re.compile(
    r"(?:改写结果)?[（(]?仅输出一句话[^）)\n]*[）)]?[：:]\s*$"
)


def _ensure_rewrite_json_contract(system: str, *, template: str) -> str:
    """保证系统提示词带 chat|retrieval JSON 契约；抹掉冲突的「仅输出一句话」。"""
    text = (system or "").rstrip()
    if _rewrite_template_has_output_contract(template):
        return text
    text = _REWRITE_ONELINER_TAIL_RE.sub("", text).rstrip()
    return text + _ENTRY_ROUTE_SUFFIX


_ENTRY_ROUTE_SUFFIX = (
    "\n\n先判断这句话是在跟人说话，还是在查知识库，由你决定，不要靠固定说法。"
    "跟人说话就只输出"
    '{"intent":"chat","reply":"你对用户说的一两句话","query":"","variants":[]}。'
    "闲聊只能使用【当前时间】里的公历日期，不要编造节日、农历、假期是哪一天，也不要编造制度、数字或文件名。"
    "问今天是不是某节日、某节日是哪天，一律查知识库，不要在闲聊里回答。"
    "查知识库就按上文改写，只输出"
    '{"intent":"retrieval","query":"检索句","reply":"","variants":[]}；'
    "不要输出闲聊口吻的一整句话。"
)

_AGG_SURFACE_TOKENS = ("总额", "合计", "总计", "汇总", "累计")
_AGG_SYNONYM_PAIRS = (
    ("预算总额", "预算合计"),
    ("总额", "合计"),
    ("合计", "总计"),
    ("总计", "汇总"),
)

#: 改写结果里允许出现、不必强制来自历史的计量/时间类词
_REWRITE_METRIC_OK = frozenset({
    "用电量", "用水量", "用气量", "电费", "水费", "气费", "热费", "用量", "金额",
    "合计", "总计", "总额", "汇总", "预算", "多少", "几天", "申请", "提前", "需要", "保管", "由谁",
    "是多少", "是什么", "如何", "怎么",
})
_REWRITE_ENTITY_FLAGS = frozenset({"n", "nr", "ns", "nt", "nz", "nw", "eng", "nrt"})

#: 需要上下文的指代词。必须是分词后的整词，不能用子串
#: （「其他」里的「他」、「应该」里的「该」都不是指代）。
_ANAPHORA = frozenset({
    "它", "他", "她", "这个", "那个", "这些", "那些", "上述", "该", "此", "这项", "那条",
})
#: 整词以指代字开头、后面只跟这些尾巴，仍算指代（他们 / 此项 / 该条）。
_ANAPHORA_TAIL = frozenset({"们", "的", "项", "条"})
_ANAPHORA_HEAD = frozenset("它他她该此")
#: 短句已经自带问法时，人名不必再靠上一轮补主题。
_NAME_QUESTION_RE = re.compile(r"是谁|是什么|做什么|叫什么|哪个部门|负责什么")
#: 纯编号：字母数字、点斜杠、空格。没有汉字。
_CODE_RE = re.compile(r"^(?=.*[0-9A-Za-z])[0-9A-Za-z][0-9A-Za-z._/\- ]*$")
#: 文号：可选几个汉字 + 〔2024〕15号。
_DOCNO_RE = re.compile(r"^[\u4e00-\u9fff]{0,8}[〔\[（(]\d{4}[〕\]）)]\s*\d+\s*号?$")

#: 追问/展开类用语：语义上依赖上一轮主题，但未必带指代词
#: （用户实测：「崔超是谁」→「能介绍详细点吗？」启发式原先漏改写）
_FOLLOWUP = (
    "详细", "具体点", "具体一些", "具体说说", "展开", "补充", "继续",
    "再说", "再讲", "再介绍", "更多",
    "介绍一下", "介绍下", "介绍详细",
    "说说看", "讲讲", "还有呢", "然后呢",
    # 「再确认一下」本身无主体，必须继承上一轮，否则不变量闸看不到「总额」等约束
    "再确认", "确认一下", "再看一下", "再查一下",
)

DEFAULT_MAX_TURNS = 6
DEFAULT_TTL_SECONDS = 7200


#: 意图标签（②「理解意图」的第一步；当前是启发式，`mode` 仍允许调用方覆盖）
INTENT_FACTUAL = "factual"
INTENT_NUMERIC = "numeric"
INTENT_FIGURE = "figure"
INTENT_PROCEDURE = "procedure"
INTENT_COMPARE = "compare"

_NUMERIC_HINTS = (
    "多少", "多少钱", "是多少", "金额", "总价", "单价", "合计", "总计", "总额", "汇总",
    "费用", "报价", "预算", "电价", "用量", "多少度", "多少吨", "多少元",
)
_FIGURE_HINTS = (
    "图片", "照片", "截图", "图纸", "图样", "现场图",
    "发图", "发图片", "把图", "看看图", "图呢", "有没有图",
    "二维码", "二维碼", "发码", "扫码下载",
)
_PROCEDURE_HINTS = ("怎么办", "怎么处理", "如何", "流程", "步骤", "哪些规定", "怎么交接")


@dataclass
class RewriteResult:
    """改写结果。**两类改写分开存放**（这是 2026-10-03 的设计调整）：

    * ① **上下文改写** → :attr:`rewritten`（把"它/这个/详细说说"补成自包含查询）
    * ② **意图理解** → :attr:`intent`
    * 变体**分两侧**：BM25 要**词面变体**（别名/编号/关键词），稠密要**语义变体**（自然语言改写）。
      把同一种变体塞给两侧是错的 —— 关键词碎片喂给嵌入通常更差（实测过）
      。:attr:`variants` 是历史字段，等价于 :attr:`sparse_variants`，保留以免破坏调用方。
    """

    original: str
    rewritten: str
    strategy: str
    used_history: bool = False
    #: 兼容字段：等价于 `sparse_variants`（旧调用方仍在用）
    variants: list[str] = field(default_factory=list)
    #: ② 意图（factual / numeric / figure / procedure）
    intent: str = INTENT_FACTUAL
    #: 词面变体（BM25 用）：含 rewritten，长度由 `retrieval.multi_query` 控制
    sparse_variants: list[str] = field(default_factory=list)
    #: 语义变体（稠密用）：自然语言改写，长度由 `retrieval.dense_multi_query` 控制
    dense_variants: list[str] = field(default_factory=list)
    #: 改写链路的模型调用分段耗时（ms），供管理台全链路监控
    timings_ms: dict[str, float] = field(default_factory=dict)
    #: 调试台：改写决策与模型调用轨迹（``collect_debug=True``）
    debug_trace: list[dict[str, Any]] = field(default_factory=list)
    #: 入口模型判定为对话时，直接给用户的回复（同一次改写调用带出）
    direct_reply: str = ""
    #: 这次实际发给改写模型的 messages。正式问答也保留，供问答日志回看。
    sent_messages: list[dict[str, str]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.rewritten.strip() != self.original.strip()


def rewrite_debug_payload(
    result: RewriteResult,
    rewriter: QueryRewriter | None = None,
) -> dict[str, Any]:
    """管理台展示：查询改写输入/输出 + 规则与模型轨迹（与检索 MultiQuery 分开）。"""
    from ekbs.prompts import get_prompt

    prompts = {
        "rewrite_pipeline_system": get_prompt("rewrite.pipeline"),
        "rewrite_pipeline_user_template": _REWRITE_PIPELINE_USER,
    }
    if rewriter is not None:
        prompts["configured_strategy"] = rewriter.strategy
    return {
        "original": result.original,
        "rewritten": result.rewritten,
        "strategy": result.strategy,
        "used_history": result.used_history,
        "intent": result.intent,
        "sparse_variants": list(result.sparse_variants or []),
        "dense_variants": list(result.dense_variants or []),
        "variants": list(result.variants or []),
        "timings_ms": dict(result.timings_ms or {}),
        "trace": list(result.debug_trace or []),
        "prompts": prompts,
    }


class SessionStore:
    """``ekbs_session_ctx`` 的读写（键含用户维度，防群聊越权）。"""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    @property
    def max_turns(self) -> int:
        return int(self.settings.session.get("context_max_turns", DEFAULT_MAX_TURNS) or 0)

    @property
    def ttl_seconds(self) -> int:
        return int(self.settings.session.get("context_ttl_seconds", DEFAULT_TTL_SECONDS) or 0)

    # ------------------------------------------------------------------

    def load(self, conversation_id: str, dingtalk_userid: str) -> list[dict[str, str]]:
        """取该用户在该会话里的历史消息（已按 TTL 与轮数裁剪）。"""
        if not conversation_id or not dingtalk_userid:
            return []
        with self.db.sync_connect() as conn:
            row = conn.execute(
                "SELECT payload, updated_at, "
                "       (strftime('%s','now','+8 hours') - strftime('%s', updated_at)) AS age "
                "FROM ekbs_session_ctx WHERE conversation_id = ? AND dingtalk_userid = ?",
                (conversation_id, dingtalk_userid),
            ).fetchone()
        if row is None:
            return []
        if self.ttl_seconds and int(row["age"] or 0) > self.ttl_seconds:
            log.info(
                "session_context_expired",
                conversation_id=conversation_id, age_s=int(row["age"] or 0),
            )
            return []
        try:
            payload = json.loads(row["payload"] or "[]")
        except ValueError:
            return []
        messages = [
            {"role": str(item.get("role", "")), "content": str(item.get("content", ""))}
            for item in payload
            if isinstance(item, dict)
        ]
        # 只保留最近 N 轮（一轮 = 用户 + 助手两条）
        limit = self.max_turns * 2 if self.max_turns else len(messages)
        return messages[-limit:] if limit else messages

    def append(
        self,
        conversation_id: str,
        dingtalk_userid: str,
        messages: Sequence[dict[str, str]],
    ) -> int:
        """把本轮问答追加进上下文并返回当前消息数（超限自动裁剪）。"""
        if not conversation_id or not dingtalk_userid or not messages:
            return 0
        history = self.load(conversation_id, dingtalk_userid)
        history.extend(dict(m) for m in messages)
        limit = self.max_turns * 2 if self.max_turns else len(history)
        if limit:
            history = history[-limit:]
        payload = json.dumps(history, ensure_ascii=False)
        turn = len(history)
        with self.db.sync_connect() as conn:
            conn.execute(
                "INSERT INTO ekbs_session_ctx(conversation_id, dingtalk_userid, turn, payload, "
                "updated_at) VALUES (?, ?, ?, ?, datetime('now', '+8 hours')) "
                "ON CONFLICT(conversation_id, dingtalk_userid) DO UPDATE SET "
                "turn = excluded.turn, payload = excluded.payload, updated_at = excluded.updated_at",
                (conversation_id, dingtalk_userid, turn, payload),
            )
            conn.commit()
        return turn

    def clear(self, conversation_id: str, dingtalk_userid: str) -> int:
        with self.db.sync_connect() as conn:
            cursor = conn.execute(
                "DELETE FROM ekbs_session_ctx WHERE conversation_id = ? AND dingtalk_userid = ?",
                (conversation_id, dingtalk_userid),
            )
            conn.commit()
            return int(cursor.rowcount or 0)

    def cleanup_expired(self) -> int:
        """由 ``com.ekbs.scheduler`` 调用（`01` §5.5 的会话清理）。"""
        cutoff = self.ttl_seconds or DEFAULT_TTL_SECONDS
        with self.db.sync_connect() as conn:
            cursor = conn.execute(
                "DELETE FROM ekbs_session_ctx "
                "WHERE strftime('%s','now','+8 hours') - strftime('%s', updated_at) > ?",
                (cutoff,),
            )
            conn.commit()
            return int(cursor.rowcount or 0)


@dataclass
class QueryRewriter:
    """查询改写（策略可配，默认启发式）。"""

    settings: Settings
    llm: Any | None = None
    #: 快速模型，只负责把一条问法扩成两个角度。不参与回答，也不读对话历史。
    expand_llm: Any | None = None
    #: 调试可见：唯一改写模板 + 固定 user 占位。
    prompt_template: str = _REWRITE_PIPELINE_SYSTEM + "\n\n" + _REWRITE_PIPELINE_USER
    system_prompt: str = _REWRITE_PIPELINE_SYSTEM
    user_template: str = _REWRITE_PIPELINE_USER
    enabled: bool = True
    strategy_override: str | None = None
    _last: RewriteResult | None = field(default=None, init=False, repr=False)
    _rewrite_timings: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _collect_debug: bool = field(default=False, init=False, repr=False)
    _rewrite_trace: list[dict[str, Any]] = field(default_factory=list, init=False, repr=False)
    _sent_messages: list[dict[str, str]] = field(default_factory=list, init=False, repr=False)
    _caller: str = field(default="", init=False, repr=False)

    def _dbg(self, step: str, **fields: Any) -> None:
        if not self._collect_debug:
            return
        self._rewrite_trace.append({"step": step, **fields})

    @property
    def strategy(self) -> str:
        if self.strategy_override:
            return self.strategy_override
        cfg = self.settings.retrieval.query_rewrite.model_dump()
        return str(cfg.get("strategy", "llm"))

    async def rewrite(
        self,
        question: str,
        history: Sequence[dict[str, str]] = (),
        *,
        collect_debug: bool = False,
        caller: str = "",
    ) -> RewriteResult:
        _angle_cache.set(None)
        self._rewrite_timings = {}
        self._collect_debug = collect_debug
        self._rewrite_trace = []
        self._sent_messages = []
        self._caller = caller or ""
        started = time.perf_counter()
        try:
            self._dbg(
                "config",
                strategy=self.strategy,
                enabled=self.enabled,
                history_turns=len(history),
            )
            result = await self._rewrite_context(question, history)
            await self._maybe_replace_with_model_angles(result)
            result.timings_ms = dict(self._rewrite_timings)
            result.timings_ms.setdefault("total", (time.perf_counter() - started) * 1000.0)
            result.sent_messages = list(self._sent_messages)
            result.debug_trace = list(self._rewrite_trace)
            self._dbg(
                "finalize",
                strategy=result.strategy,
                original=result.original,
                rewritten=result.rewritten,
                used_history=result.used_history,
                intent=result.intent,
                sparse_variants=list(result.sparse_variants or []),
                dense_variants=list(result.dense_variants or []),
            )
            result.debug_trace = list(self._rewrite_trace)
            return result
        finally:
            self._rewrite_timings = {}
            self._collect_debug = False
            self._rewrite_trace = []
            self._sent_messages = []
            self._caller = ""

    async def reply_to_user(
        self,
        question: str,
        history: Sequence[dict[str, str]] = (),
        *,
        caller: str = "",
    ) -> str:
        """寒暄直答。用入口模型跟用户说话，不改写成检索串。"""
        fallback = "在的。直接说你要查的制度、数据或位置就行。"
        if self.llm is None or _is_mock(self.llm):
            return fallback
        rendered = (
            "\n".join(f"{m.get('role')}: {m.get('content')}" for m in list(history)[-6:])
            or "（无）"
        )
        chat_system = _ENTRY_CHAT_SYSTEM
        if (caller or "").strip():
            chat_system = chat_system.rstrip() + "\n\n" + caller.strip()
        messages = [
            {"role": "system", "content": chat_system},
            {
                "role": "user",
                "content": _REWRITE_PIPELINE_USER.format(
                    history=rendered, question=question
                ),
            },
        ]
        try:
            result = await self.llm.generate(messages)
        except Exception as exc:
            log.warning("entry_chat_failed", error=str(exc)[:200])
            return fallback
        text = str(getattr(result, "text", "") or "").strip()
        return text or fallback

    async def _rewrite_context(  # noqa: C901 — 多轮改写与兜底同路径，历史债
        self, question: str, history: Sequence[dict[str, str]] = ()
    ) -> RewriteResult:
        """改写主路径：默认 llm（判官 → 润色/多轮改写）；heuristic/off 保留兼容。"""
        if not self.enabled:
            result = RewriteResult(question, question, "off", used_history=False)
            return self._fill_variants(result)

        strategy = self.strategy
        if strategy == "off":
            result = RewriteResult(question, question, "off", used_history=False)
            return self._fill_variants(result)

        # —— llm：判官 →（单轮润色 | 多轮改写）；mock/无模型 → 规则改写（不调 mock）——
        if strategy == "llm":
            return await self._rewrite_context_llm(question, history)

        return await self._rewrite_context_heuristic(question, history)

    async def _rewrite_context_heuristic(
        self, question: str, history: Sequence[dict[str, str]]
    ) -> RewriteResult:
        """规则改写：寒暄闸 + 槽位合并（显式 heuristic，或 llm 在 mock/无模型时回落）。"""
        if not history:
            result = RewriteResult(question, question, "off", used_history=False)
            return self._fill_variants(result)

        previous_question = self._last_user_question(history)
        if not previous_question:
            result = RewriteResult(question, question, "heuristic", used_history=False)
            return self._fill_variants(result)
        if _is_non_retrieval_utterance(question):
            result = RewriteResult(question, question, "meta_passthrough", used_history=False)
            return self._fill_variants(result)

        merged = _merge_followup(previous_question, question, _history_year(history))
        if merged != question:
            self._dbg(
                "heuristic_merge",
                previous_question=previous_question,
                merged=merged,
            )
            result = RewriteResult(question, merged, "heuristic", used_history=True)
            return self._fill_variants(result)
        self._dbg("heuristic_passthrough", rule="no_merge")
        result = RewriteResult(question, question, "heuristic", used_history=False)
        return self._fill_variants(result)

    def _greeting_override(self, question: str, rewritten: str) -> RewriteResult:
        """寒暄被误判成检索时，只保留像闲聊的模型回复。"""
        reply = ""
        candidate = rewritten.strip()
        if candidate and candidate != question.strip() and _looks_like_chat_reply(candidate):
            reply = candidate
        self._dbg("llm_meta", rule="greeting_override", model_output=rewritten[:120])
        result = RewriteResult(question, question, "llm_meta", used_history=False)
        result.direct_reply = reply
        return self._fill_variants(result)

    async def _rewrite_context_llm(
        self, question: str, history: Sequence[dict[str, str]]
    ) -> RewriteResult:
        """llm 策略：一次调用完成判定 + 改写 + 扩写；失败回落规则路径。"""
        if self.llm is None or _is_mock(self.llm):
            self._dbg("llm_skipped", rule="mock_or_missing_fallback_heuristic")
            return await self._rewrite_context_heuristic(question, history)

        parsed = await self._run_rewrite_pipeline(question, history)
        if parsed is None:
            if _is_non_retrieval_utterance(question):
                self._dbg("llm_pipeline_fallback", rule="meta_utterance")
                result = RewriteResult(question, question, "llm_meta", used_history=False)
                return self._fill_variants(result)
            self._dbg("llm_pipeline_fallback", rule="heuristic")
            return await self._rewrite_context_heuristic(question, history)
        if parsed.get("intent") == "_error":
            result = RewriteResult(question, question, "llm_failed", used_history=False)
            self._dbg("llm_pipeline_failed", rule="provider_exception")
            return self._fill_variants(result)

        intent = str(parsed.get("intent") or "retrieval")
        rewritten = str(parsed.get("query") or question).strip() or question
        variants_raw = parsed.get("variants") or []
        if not isinstance(variants_raw, list):
            variants_raw = []

        if intent == "meta":
            reply = str(parsed.get("reply") or "").strip()
            if reply and chat_reply_states_other_date(reply):
                log.warning(
                    "entry_chat_date_rejected",
                    question=(question or "")[:80],
                    reply=reply[:120],
                )
                self._dbg("llm_meta_date_rejected", reply=reply[:120])
                intent = "retrieval"
                rewritten = question
            else:
                self._dbg("llm_meta", rule="pipeline_meta")
                result = RewriteResult(question, question, "llm_meta", used_history=False)
                result.direct_reply = reply
                return self._fill_variants(result)

        # 寒暄被模型/解析器误判成 retrieval：改走闲聊，绝不粘上一轮检索句。
        if _is_non_retrieval_utterance(question):
            return self._greeting_override(question, rewritten)

        previous_question = self._last_user_question(history)
        self._dbg("llm_pipeline_candidate", model_output=rewritten, variants=variants_raw)
        # 没写主体的追问允许补上一轮主体。「报警电话」这类新问题若被整句粘上上一轮，仍拒绝。
        needs_context = _needs_context(question)
        pasted_previous = _rewrite_pastes_previous(previous_question, rewritten)
        allowed = (
            question or ""
            if (not needs_context and pasted_previous)
            else _rewrite_allowed_text(question, history)
        )
        invariant_ok = _rewrite_passes_invariants(
            question,
            rewritten,
            previous_question=previous_question if needs_context else "",
        )
        discourse_ok = not _rewrite_nounified_retrieval_phrase(question, rewritten)
        if previous_question and discourse_ok:
            discourse_ok = not _rewrite_nounified_retrieval_phrase(
                previous_question, rewritten
            )
        entity_ok = not _rewrite_has_unknown_entity(rewritten, allowed)
        skeleton_ok = (
            not _rewrite_collapsed_to_label(question, rewritten)
            and not _rewrite_title_colon_prefix(question, rewritten)
            and _rewrite_preserves_core_terms(question, rewritten)
        )
        if not entity_ok or not invariant_ok or not discourse_ok or not skeleton_ok:
            return self._reject_rewrite(
                question,
                rewritten,
                history,
                previous_question=previous_question,
                allowed=allowed,
                invariant_ok=invariant_ok,
                discourse_ok=discourse_ok,
                entity_ok=entity_ok,
                skeleton_ok=skeleton_ok,
            )

        used_history = bool(history) and rewritten.strip() != question.strip()
        result = RewriteResult(question, rewritten, "llm", used_history=used_history)
        self._dbg("llm_pipeline_accept", rewritten=rewritten)
        filled = self._fill_variants(result)
        self._apply_pipeline_variants(filled, variants_raw)
        return filled

    def _reject_rewrite(
        self,
        question: str,
        rewritten: str,
        history: Sequence[dict[str, str]],
        *,
        previous_question: str,
        allowed: str,
        invariant_ok: bool,
        discourse_ok: bool,
        entity_ok: bool,
        skeleton_ok: bool,
    ) -> RewriteResult:
        """改写未过校验时：追问可回退到受控拼接，否则保留原句。"""
        self._dbg(
            "llm_pipeline_reject",
            invariant_ok=invariant_ok,
            discourse_ok=discourse_ok,
            entity_ok=entity_ok,
            skeleton_ok=skeleton_ok,
            model_output=rewritten,
        )
        if not discourse_ok:
            log.warning(
                "query_rewrite_discourse_reject",
                rewritten=rewritten[:80],
                question=question[:80],
            )
        elif not invariant_ok:
            log.warning(
                "query_rewrite_invariant_reject",
                rewritten=rewritten[:80],
                question=question[:80],
            )
        elif not entity_ok:
            log.warning(
                "query_rewrite_guard_reject",
                rewritten=rewritten[:80],
                question=question[:80],
            )
        # 寒暄/非检索句校验失败时回退原句，禁止 heuristic 粘历史。
        if previous_question and not _is_non_retrieval_utterance(question):
            guarded = _merge_followup(previous_question, question, _history_year(history))
            if (
                guarded != question
                and not _rewrite_has_unknown_entity(guarded, allowed)
                and _rewrite_passes_invariants(
                    question, guarded, previous_question=previous_question
                )
            ):
                result = RewriteResult(question, guarded, "llm_guarded", used_history=True)
                self._dbg(
                    "llm_pipeline_fallback",
                    rule="heuristic_guarded",
                    rewritten=guarded,
                )
                return self._fill_variants(result)
        result = RewriteResult(question, question, "llm_rejected", used_history=False)
        self._dbg("llm_pipeline_reject", rule="passthrough_original")
        return self._fill_variants(result)

    async def _run_rewrite_pipeline(
        self, question: str, history: Sequence[dict[str, str]]
    ) -> dict[str, Any] | None:
        """一次 LLM 调用：intent + query + variants。"""
        from ekbs.prompts import get_prompt

        rendered = _format_rewrite_history(history)
        template = get_prompt("rewrite.pipeline")
        # 运营提示词里的占位符按原样写着，这里填上；没有占位符则不变。
        system = template.replace("{history}", rendered).replace("{question}", question)
        if (self._caller or "").strip():
            system = system.rstrip() + "\n\n" + self._caller.strip()
        # 必须带 JSON intent 契约。「仅输出一句话」会盖掉闲聊路由，不能当已有契约。
        system = _ensure_rewrite_json_contract(system, template=template)
        if "{history}" in template and "{question}" in template:
            # 历史和问题已经写进系统提示词，用户消息不要再贴一遍。
            user_content = f"最新问题：{question}"
        else:
            user_content = _REWRITE_PIPELINE_USER.format(
                history=rendered, question=question
            )
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ]
        self._sent_messages = [{"role": str(m["role"]), "content": str(m["content"])} for m in messages]
        self._dbg("llm_pipeline_prompt", messages=[dict(m) for m in self._sent_messages])
        try:
            started = time.perf_counter()
            result = await self.llm.generate(messages)
            self._rewrite_timings["rewrite_pipeline"] = (
                self._rewrite_timings.get("rewrite_pipeline", 0.0)
                + (time.perf_counter() - started) * 1000.0
            )
            raw = str(getattr(result, "text", "") or "").strip()
        except Exception as exc:
            log.warning("query_rewrite_pipeline_failed", error=str(exc)[:200])
            self._dbg("llm_pipeline_error", error=str(exc))
            return {"intent": "_error", "query": "", "variants": []}

        parsed = _parse_rewrite_pipeline_output(raw)
        self._dbg(
            "llm_pipeline_response",
            model_output=raw[:800],
            parsed=parsed,
        )
        return parsed

    def _apply_pipeline_variants(
        self, result: RewriteResult, variants_raw: Sequence[Any]
    ) -> None:
        """把模型给出的 variants 滤过闸后盖到规则变体上；不合格则保留规则变体。"""
        if result.strategy in {"llm_meta", "meta_passthrough"}:
            return
        cap = self._variant_limit("multi_query", None)
        if cap <= 1:
            return
        primary = (result.rewritten or result.original).strip()
        if not primary:
            return
        # 复用扩写行过滤器：把 list 拼成多行
        joined = "\n".join(str(v).strip() for v in variants_raw if str(v).strip())
        angles = _accept_angles(joined, primary, limit=max(0, cap - 1))
        if not angles:
            self._dbg("llm_pipeline_variants_empty", rule="filter_rejected")
            return
        shared = [primary, *angles][:cap]
        result.sparse_variants = shared
        result.dense_variants = list(shared)
        result.variants = list(shared)
        _angle_cache.set({"query": primary, "shared": shared})
        self._dbg("llm_pipeline_variants", count=len(shared), variants=shared)

    async def _maybe_replace_with_model_angles(self, result: RewriteResult) -> None:
        """兼容入口：llm 策略已在 pipeline 一次调用里带 variants，此处不再二次扩写。"""
        if result.strategy in {"llm", "llm_meta", "llm_guarded", "llm_rejected", "llm_failed"}:
            self._dbg("llm_expand_skip", rule="pipeline_includes_variants")
            return
        if result.strategy in {"meta_passthrough"}:
            self._dbg("llm_expand_skip", rule="meta_no_expand")
            return
        # heuristic / off：无单独扩写模型调用（旧 expand 提示词已并入 pipeline）
        self._dbg("llm_expand_skip", rule="non_llm_strategy")

    # ------------------------------------------------------------------
    # 多轮改写用的助手
    #
    # ⚠️ 必须留在**类体内**。曾误缩进到模块级导致多轮 AttributeError。
    # ------------------------------------------------------------------

    @staticmethod
    def _last_user_question(history: Sequence[dict[str, str]]) -> str:
        for message in reversed(list(history)):
            if str(message.get("role")) == "user" and str(message.get("content", "")).strip():
                return str(message["content"]).strip()
        return ""

    def _variant_limit(self, key: str, explicit: int | None) -> int:
        """变体条数：**显式 limit 优先**，否则读配置。

        为什么必须支持显式 limit：检索调试台用 `RetrievalOverrides` 按请求调参，
        若这里再按**进程级配置**截断一次，override 就被悄悄吞掉（实测：台面上调成 3，
        实际只出 1 条变体）。
        """
        value = explicit if explicit is not None else getattr(self.settings.retrieval, key, 1)
        return max(1, min(int(value or 1), 5))

    def expand_dense_variants(
        self, primary: str, *, original: str | None = None, limit: int | None = None
    ) -> list[str]:
        """**语义变体**（稠密召回用）：自然语言改写，不是关键词碎片。

        为什么不复用 `expand_variants`（那是给 BM25 的）：`_keyword_focus` 之类的产物
        被嵌入模型编码后语义会被拉偏（实测过"关键词碎片喂嵌入更差"）。这里只做
        **语义等价的自然语言改写**（去口语外壳 / 补成完整问句 / 保留用户原始措辞）。
        """
        cap = self._variant_limit("dense_multi_query", limit)
        cached = _cached_angles(primary)
        if cached is not None:
            return cached[:cap] or [(primary or "").strip() or ""]
        variants: list[str] = []
        for candidate in (
            *_retrieval_surface_variants(primary),
            (primary or "").strip(),          # 改写后的自包含查询（首选）
            (original or "").strip(),         # 用户原始措辞（可能更贴文档用词）
            _strip_particles(primary),        # 去掉"请问/帮我查一下"这类外壳
            _as_question(primary),            # 补成完整问句
        ):
            if not candidate or candidate in variants:
                continue
            variants.append(candidate)
            if len(variants) >= cap:
                break
        return variants or [(primary or "").strip() or ""]

    @staticmethod
    def detect_intent(question: str) -> str:
        """启发式意图识别（② 的第一步；调用方仍可用 `mode` 覆盖）。

        只做**保守**判断：命中明确的取数/找图/流程词才给标签，否则一律 `factual` ——
        误判比不判更糟（取数路径有独立提示词与更严的校验）。

        比较/排名（「谁更高」「最高」）优先于 numeric：否则「9月用电量谁更高」会因
        「用量」命中取数路径，而取数铁律禁止计算，全局排序永远做不成。
        """
        from ekbs.retrieval.table_rank import is_compare_rank_intent

        text = (question or "").strip()
        if any(hint in text for hint in _FIGURE_HINTS):
            return INTENT_FIGURE
        if is_compare_rank_intent(text):
            return INTENT_COMPARE
        if any(hint in text for hint in _NUMERIC_HINTS):
            return INTENT_NUMERIC
        if any(hint in text for hint in _PROCEDURE_HINTS):
            return INTENT_PROCEDURE
        return INTENT_FACTUAL

    def _fill_variants(self, result: RewriteResult) -> RewriteResult:
        """把三类字段一次填好（保持 `variants` 与 `sparse_variants` 同步）。"""
        result.intent = self.detect_intent(result.rewritten or result.original)
        result.sparse_variants = self.expand_variants(
            result.rewritten, original=result.original
        )
        result.variants = list(result.sparse_variants)  # 兼容
        result.dense_variants = self.expand_dense_variants(
            result.rewritten, original=result.original
        )
        return result

    def expand_variants(
        self, primary: str, *, original: str | None = None, limit: int | None = None
    ) -> list[str]:
        """MultiQuery：在主查询外再扩若干语义近邻问句（稀疏召回用）。

        不调 LLM：用「去语气词 / 补问句尾 / 保留原问」等确定性变体，
        数量由 ``retrieval.multi_query`` 控制（1 = 只用主查询）。
        """
        cap = self._variant_limit("multi_query", limit)
        cached = _cached_angles(primary)
        if cached is not None:
            return cached[:cap] or [(primary or "").strip() or ""]
        variants: list[str] = []
        for candidate in (
            *_retrieval_surface_variants(primary),
            (primary or "").strip(),
            (original or "").strip(),
            _strip_particles(primary),
            _as_question(primary),
            _keyword_focus(primary),
        ):
            if not candidate or candidate in variants:
                continue
            variants.append(candidate)
            if len(variants) >= cap:
                break
        return variants or [(primary or "").strip() or ""]


def _cached_angles(primary: str) -> list[str] | None:
    cached = _angle_cache.get()
    if not cached:
        return None
    if str(cached.get("query") or "") != (primary or "").strip():
        return None
    shared = [str(item).strip() for item in cached.get("shared") or [] if str(item).strip()]
    return shared or None


def _accept_angles(raw: str, primary: str, *, limit: int) -> list[str]:
    """留下合格的扩写行：去编号、去空行、丢掉和原问相同或过长的行。"""
    primary_key = _norm_query(primary)
    accepted: list[str] = []
    for line in (raw or "").splitlines():
        cleaned = _ANGLE_LINE.sub("", line.strip()).strip("「」\"' ")
        if not cleaned or len(cleaned) > _ANGLE_MAX_CHARS:
            continue
        if _norm_query(cleaned) == primary_key or cleaned in accepted:
            continue
        if not _rewrite_preserves_invariants(primary, cleaned):
            continue
        if _rewrite_nounified_retrieval_phrase(primary, cleaned):
            continue
        accepted.append(cleaned)
        if len(accepted) >= limit:
            break
    return accepted


def _rewrite_invariant_bases(question: str, previous_question: str = "") -> list[str]:
    """追问类最新问句常不含年份/总额，须把上一轮带口径的原问一并纳入校验。"""
    bases: list[str] = []
    for candidate in ((question or "").strip(), (previous_question or "").strip()):
        if candidate and candidate not in bases:
            bases.append(candidate)
    return bases


def _rewrite_passes_invariants(
    question: str, rewritten: str, *, previous_question: str = ""
) -> bool:
    # 「2025年啦」显式换年时，上一轮的 2024 年不应再强制出现在改写结果里
    # （与 pipeline 换年示例一致）。
    year_override = ""
    current_years = list(_YEAR_RE.finditer((question or "").strip()))
    if current_years:
        year_override = current_years[-1].group(0)
    for base in _rewrite_invariant_bases(question, previous_question):
        if not _rewrite_preserves_invariants(
            base, rewritten, year_override=year_override if base != (question or "").strip() else ""
        ):
            return False
    return True


_DISCOURSE_MARKERS = re.compile(
    r"(为什么|为何|为啥|怎么回事|怎么|如何|吗|呢|[?？]|在哪|在那|哪儿|哪里|能不能|是不是)"
)
#: 非检索意图（寒暄/求助）：禁止借用上一轮主题改成 factual 检索问句（钉钉审计 turn 142）。
#: 「你好啊 / 您好呀」这类语气词尾巴也要认，否则会落到 needs_context 短句粘贴。
_META_UTTERANCE_RE = re.compile(
    r"^(我需要帮助|要帮助|帮帮我|帮忙|帮助一下|在吗|在不在|"
    r"你好[啊呀哈哇喔哦嘛么吗]?|您好[啊呀吗]?|"
    r"谢谢[了啦啊你您]?|好的|嗯|哦|嗨|哈喽|hello|hi|"
    r"继续|人呢|有人吗)[\s!！。.?？…~～]*$"
    r"|^帮(我|一下)",
    re.IGNORECASE,
)
_ENTRY_CHAT_SYSTEM = (
    "你是企业知识库的钉钉助手。用户这句不是在查资料。"
    "用一两句口语直接回复，不要编造制度、数字或文件名，也不要声称已经查过知识库。"
    "日期只能重复【当前时间】里的公历今天，不要说节日、农历或假期是哪一天。"
    "打招呼或道谢时自然接话，并告诉对方可以直接问制度、数据或位置。"
)
_ENTRY_CHAT_DISCLAIMER = "以上为闲聊，未查询企业知识库，不作为制度或数据依据。"


def with_entry_chat_disclaimer(text: str) -> str:
    """没走检索的闲聊回复末尾加免责。模型自己写过同一句就不再加。"""
    body = (text or "").strip()
    if _ENTRY_CHAT_DISCLAIMER in body:
        return body
    if not body:
        return _ENTRY_CHAT_DISCLAIMER
    return f"{body}\n\n{_ENTRY_CHAT_DISCLAIMER}"


def entry_should_talk(strategy: str) -> bool:
    """入口模型已判定为对话时直接回复。不按词表拦截。"""
    return strategy in {"llm_meta", "meta_passthrough"}


def _is_non_retrieval_utterance(text: str) -> bool:
    """规则寒暄闸：heuristic 路径与 pipeline 解析失败回落共用。"""
    t = (text or "").strip()
    if not t:
        return True
    if len(t) <= 2:
        return True
    return bool(_META_UTTERANCE_RE.match(t))


#: 闲聊口吻（模型在「仅输出一句话」约束下常把回复写进 query）
_CHAT_REPLY_HINT_RE = re.compile(
    r"(小鸮|今天想聊|有什么可以|我是.+助手|很高兴|哈哈|😄|😊|～|~)"
)


def _looks_like_chat_reply(text: str) -> bool:
    """一行输出更像闲聊回复，而不是可检索问句。"""
    t = (text or "").strip()
    if not t:
        return False
    if _is_non_retrieval_utterance(t):
        return True
    if _CHAT_REPLY_HINT_RE.search(t):
        return True
    # 带第二人称招呼、又几乎没有检索实体时，当闲聊
    return bool(re.search(r"(你|您).{0,8}(好|找我|问我|聊)", t) and len(t) <= 80)


_REWRITE_HISTORY_ASSISTANT_CHARS = 80


def _format_rewrite_history(history: Sequence[dict[str, str]]) -> str:
    """改写只用最近一轮，助手侧截断，避免把长答案灌进系统提示词。"""
    lines: list[str] = []
    for message in list(history)[-2:]:
        role = str(message.get("role") or "").strip() or "user"
        content = " ".join(str(message.get("content") or "").split()).strip()
        if not content:
            continue
        if role == "assistant" and len(content) > _REWRITE_HISTORY_ASSISTANT_CHARS:
            content = content[:_REWRITE_HISTORY_ASSISTANT_CHARS].rstrip() + "…"
        lines.append(f"{role}: {content}")
    return "\n".join(lines) or "（无）"


def _parse_rewrite_pipeline_output(raw: str) -> dict[str, Any] | None:
    """解析 pipeline JSON；兼容极简 ``meta`` / ``retrieval`` 单行。"""
    text = (raw or "").strip()
    if not text:
        return None
    # 去掉 ```json 围栏
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    # 截取第一个 {...}
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        blob = text[start : end + 1]
        try:
            data = json.loads(blob)
        except ValueError:
            data = None
        if isinstance(data, dict):
            intent = str(data.get("intent") or "").strip().lower()
            if intent == "chat":
                intent = "meta"
            if intent not in {"meta", "retrieval"}:
                # 兼容旧判官嵌套
                nested = _parse_meta_judge_verdict(str(data.get("intent") or blob))
                intent = nested or ""
            if intent not in {"meta", "retrieval"}:
                return None
            query = str(data.get("query") or data.get("rewritten") or "").strip()
            variants = data.get("variants") or data.get("angles") or []
            if not isinstance(variants, list):
                variants = []
            parsed_out: dict[str, Any] = {
                "intent": intent,
                "query": query,
                "variants": [str(v).strip() for v in variants if str(v).strip()],
            }
            reply = str(data.get("reply") or "").strip()
            if reply:
                parsed_out["reply"] = reply
            return parsed_out
    # 兼容旧判官单标签
    verdict = _parse_meta_judge_verdict(text)
    if verdict == "meta":
        return {"intent": "meta", "query": "", "variants": []}
    if verdict == "retrieval":
        return {"intent": "retrieval", "query": "", "variants": []}
    # 兼容旧「只输出一行检索串」：当作 retrieval + query。
    # 若这一行明显是闲聊口吻，改判 meta，避免把助手开场白当检索句。
    first_line = text.splitlines()[0].strip().strip("`\"' ")
    if (
        first_line
        and len(first_line) <= _ANGLE_MAX_CHARS * 2
        and not first_line.startswith("{")
        and first_line.lower() not in {"meta", "retrieval"}
    ):
        if _looks_like_chat_reply(first_line):
            return {
                "intent": "meta",
                "query": "",
                "variants": [],
                "reply": first_line,
            }
        return {"intent": "retrieval", "query": first_line, "variants": []}
    return None


def _parse_meta_judge_verdict(raw: str) -> str | None:
    """解析判官输出为 ``meta`` / ``retrieval``；无法识别返回 None。"""
    text = (raw or "").strip()
    if not text:
        return None
    first = text.splitlines()[0].strip().strip("`\"' ").lower()
    # 优先整词标签
    token = re.split(r"[\s,，:：{}]+", first)[0]
    if token in {"meta", "retrieval"}:
        return token
    if re.search(r"\bmeta\b", first) and not re.search(r"\bretrieval\b", first):
        return "meta"
    if re.search(r"\bretrieval\b", first):
        return "retrieval"
    if any(k in text for k in ("寒暄", "求助", "非检索", "无检索")):
        return "meta"
    if "检索" in text:
        return "retrieval"
    return None


_LOCATION_ASK_RE = re.compile(r"(什么位置|在哪里|在哪[里儿]?|哪儿|什么地方)")


def _is_self_contained_retrieval_query(question: str) -> bool:
    """已能独立检索的问句：多轮里也不应被 LLM 改成只剩上轮实体（钉钉 turn494）。"""
    text = (question or "").strip()
    if not text or _is_non_retrieval_utterance(text):
        return False
    if _has_anaphora(text) or any(marker in text for marker in _FOLLOWUP):
        return False
    cjk = re.findall(r"[\u4e00-\u9fff]", text)
    if _LOCATION_ASK_RE.search(text) and len(cjk) >= 6:
        return True
    return len(cjk) >= 8 and not _needs_context(text)


def _rewrite_title_colon_prefix(original: str, rewritten: str) -> bool:
    """「一期开闭所：局放安装在什么位置」—— 给自包含问句套地点前缀。"""
    orig = (original or "").strip()
    new = (rewritten or "").strip()
    m = re.match(r"^([^：:\n]{1,32})[：:]\s*(.+)$", new)
    if not m or not orig:
        return False
    head, body = m.group(1).strip(), m.group(2).strip()
    if body == orig or orig in body:
        return head not in orig
    return False


def _rewrite_collapsed_to_label(original: str, rewritten: str) -> bool:
    """改写坍缩成短实体标签，丢掉原问骨架（局放安装在什么位置 → 一期开闭所）。"""
    orig, new = (original or "").strip(), (rewritten or "").strip()
    if not orig or not new or orig == new:
        return False
    if not _LOCATION_ASK_RE.search(orig):
        return False
    if len(new) >= len(orig):
        return False
    if _LOCATION_ASK_RE.search(new) or _DISCOURSE_MARKERS.search(new):
        return False
    if _rewrite_core_terms(orig) and not any(t in new for t in _rewrite_core_terms(orig)):
        return True
    return len(new) <= 8


def _rewrite_core_terms(text: str) -> list[str]:
    terms: list[str] = []
    skip = _REWRITE_METRIC_OK | frozenset({"什么", "位置", "哪里", "哪儿", "如何", "怎么", "为什么"})
    for word, flag in _pos_tokens(text):
        token = (word or "").strip()
        if len(token) < 2 or token in skip:
            continue
        if flag.startswith("n") or flag.startswith("v"):
            terms.append(token)
    return terms


def _rewrite_preserves_core_terms(original: str, rewritten: str) -> bool:
    """位置类问句：主题词（如「局放」）不得被改写抹掉。"""
    if not _LOCATION_ASK_RE.search(original or ""):
        return True
    required = _rewrite_core_terms(original)
    if not required:
        return True
    new = (rewritten or "").strip()
    return all(term in new for term in required)


def _rewrite_nounified_retrieval_phrase(original: str, rewritten: str) -> bool:
    """原问带话语/因果标记，却被改成名词化检索短语（钉钉实测：为什么…呢→…的原因）。"""
    orig = (original or "").strip()
    new = (rewritten or "").strip()
    if not orig or not new or orig == new:
        return False
    if not _DISCOURSE_MARKERS.search(orig):
        return False
    if _DISCOURSE_MARKERS.search(new):
        return False
    if re.search(r"(的原因|的情况|的位置|的说明|的规定|怎么回事)$", new):
        return True
    return bool(re.search(r"(在那|在哪|哪儿|哪里)", orig) and new.endswith("位置"))


def _rewrite_preserves_invariants(
    original: str, rewritten: str, *, year_override: str = ""
) -> bool:
    """改写/扩写是否守住年份与聚合口径（通用校验，非个案补丁）。"""
    orig = (original or "").strip()
    new = (rewritten or "").strip()
    if not new:
        return False
    for match in _YEAR_RE.finditer(orig):
        year = match.group(0)
        if year in new:
            continue
        # 当前问句已给出新年份时，允许改写丢掉上一轮旧年
        if year_override and year != year_override and year_override in new:
            continue
        return False
    return not (any(token in orig for token in _AGG_SURFACE_TOKENS) and not any(token in new for token in _AGG_SURFACE_TOKENS))


def _retrieval_surface_variants(primary: str) -> list[str]:
    """确定性口径变体：不依赖 LLM，保证预算总额类问句有多路 BM25/稠密入口。"""
    text = (primary or "").strip()
    if not text:
        return []
    variants: list[str] = []
    if "预算" in text and any(token in text for token in _AGG_SURFACE_TOKENS):
        for src, dst in _AGG_SYNONYM_PAIRS:
            if src in text:
                alt = text.replace(src, dst, 1)
                if alt != text and alt not in variants:
                    variants.append(alt)
        year = _YEAR_RE.search(text)
        if year and "年度" not in text:
            with_year = text.replace(year.group(0), f"{year.group(0)}度", 1)
            if with_year != text and with_year not in variants:
                variants.append(with_year)
    return variants[:4]


def _norm_query(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").strip().lower())


def _strip_particles(text: str) -> str:
    cleaned = re.sub(
        r"(请问|麻烦问一下|想问一下|帮我查一下|帮我看看|能不能告诉我|是否可以)",
        "",
        text or "",
    )
    return cleaned.strip(" ，,。？?！!")


def _as_question(text: str) -> str:
    base = (text or "").strip().rstrip("？?。！!")
    if not base:
        return ""
    if base.endswith(("吗", "呢", "吧")):
        return base + "？"
    return base + "是什么？"


def _keyword_focus(text: str) -> str:
    """去掉常见口语外壳，留下可能更贴 chunk 陈述的关键词串。"""
    cleaned = _strip_particles(text)
    cleaned = re.sub(r"(是多少|有多少|怎么办|怎么处理|如何规定|的规定)", "", cleaned)
    return cleaned.strip(" ，,。？?！!")


def _rewrite_pastes_previous(previous: str, rewritten: str) -> bool:
    """改写是否把上一轮用户原句整段粘进来。"""
    prev = (previous or "").strip()
    new = (rewritten or "").strip()
    if not prev or not new or prev == new:
        return False
    return prev in new


def _rewrite_allowed_text(question: str, history: Sequence[dict[str, str]]) -> str:
    """改写校验语料：最近一轮历史 ∪ 当前原话。"""
    parts = [str(m.get("content", "") or "") for m in list(history)[-2:]]
    parts.append(question or "")
    return "\n".join(parts)


def _rewrite_has_unknown_entity(rewritten: str, allowed: str) -> bool:
    """改写结果是否引入了历史∪原话里没有的主体词（防 few-shot 抄实体）。"""
    text = (rewritten or "").strip()
    if not text:
        return True
    haystack = allowed or ""
    for word, flag in _pos_tokens(text):
        token = (word or "").strip()
        if len(token) < 2:
            continue
        if token.isdigit() or re.fullmatch(r"20\d{2}年?", token):
            continue
        if token in _REWRITE_METRIC_OK:
            continue
        if _token_is_anaphora(token):
            continue
        if _PERIOD_FOLLOW_RE.fullmatch(token) or _YEAR_RE.fullmatch(token):
            continue
        is_entity = flag in _REWRITE_ENTITY_FLAGS or (
            flag.startswith("n") and len(token) >= 2
        )
        if not is_entity:
            continue
        if token not in haystack:
            return True
    return False


def _pos_tokens(text: str) -> list[tuple[str, str]]:
    """jieba 词和词性。先加载用户词典，和检索分词用同一套词。"""
    import jieba.posseg as pseg

    from ekbs.index.fts import ensure_userdict

    ensure_userdict()
    return [(pair.word, pair.flag) for pair in pseg.cut(text or "") if pair.word.strip()]


def _token_is_anaphora(word: str) -> bool:
    if word in _ANAPHORA:
        return True
    return (
        len(word) >= 2
        and word[0] in _ANAPHORA_HEAD
        and word[1:] in _ANAPHORA_TAIL
    )


def _has_anaphora(text: str) -> bool:
    return any(_token_is_anaphora(word) for word, _flag in _pos_tokens(text))


def _is_standalone_lookup(text: str) -> bool:
    """人名或编号本身就能检索，不必把上一轮主题拼进来。"""
    stripped = (text or "").strip().strip("？?。！!，,、 ")
    if not stripped:
        return False
    if _CODE_RE.fullmatch(stripped) or _DOCNO_RE.fullmatch(stripped.replace(" ", "")):
        return True
    content = [
        (word, flag)
        for word, flag in _pos_tokens(stripped)
        if flag not in {"x", "w", "y"}
    ]
    if content and all(flag == "nr" for _word, flag in content):
        return True
    return any(flag == "nr" for _word, flag in content) and bool(
        _NAME_QUESTION_RE.search(stripped)
    )


_PERIOD_FOLLOW_RE = re.compile(
    r"(?:20\d{2}\s*年\s*)?(?:\d{1,2}\s*[-—–~～至到]\s*\d{1,2}\s*月|\d{1,2}\s*月|"
    r"Q[1-4]|第?[一二三四]季度|上半年|下半年|YTD|年初至今|全年)"
)
_QUESTION_TAIL_RE = re.compile(r"(是多少|多少|几|合计|总计|总共|多大|呢|啦|吗|？|\?)+$")
_YEAR_RE = re.compile(r"20\d{2}\s*年")
_METRIC_TAIL_RE = re.compile(
    r"(用电量|用水量|用气量|电费|水费|气费|热费|用量|金额)$"
)
_SOLICIT_HEAD_RE = re.compile(r"^(提供|给我|查一下|看看|发一下|再给|换成|换成)")


def _period_of(text: str) -> str:
    match = _PERIOD_FOLLOW_RE.search(text or "")
    return match.group(0).strip() if match else ""


def _history_year(history: Sequence[dict[str, str]]) -> str:
    for message in reversed(list(history)):
        match = _YEAR_RE.search(str(message.get("content", "") or ""))
        if match:
            return match.group(0)
    return ""


def _split_entity_metric(previous: str) -> tuple[str, str]:
    """上一问去掉年/期间/尾问后，拆成（主体, 指标）。"""
    base = _QUESTION_TAIL_RE.sub("", previous or "").strip()
    base = _YEAR_RE.sub("", base)
    base = _PERIOD_FOLLOW_RE.sub("", base)
    base = re.sub(r"\s+", "", base).strip(" ，,的")
    match = _METRIC_TAIL_RE.search(base)
    if match:
        return base[: match.start()].strip(), match.group(1)
    return base, ""


def _is_incomplete_period_ask(question: str) -> bool:
    """「提供一下2026年1-3月的」：有期间，但缺可检索主体/指标。"""
    text = (question or "").strip()
    if not text or not _period_of(text):
        return False
    if _SOLICIT_HEAD_RE.match(text):
        return True
    return bool(text.endswith(("的", "呢", "吧")) and not _METRIC_TAIL_RE.search(_QUESTION_TAIL_RE.sub("", text)))


def _compose_topic_period(
    entity: str, metric: str, year: str, period: str
) -> str:
    period_body = _YEAR_RE.sub("", period or "").strip()
    parts = [entity, year, period_body, metric]
    return "".join(p for p in parts if p) + "是多少"


def _merge_followup(previous: str, question: str, fallback_year: str = "") -> str:
    """把「那 1-5 月啦」这类期间追问合并成可独立检索的一句话。

    旧逻辑直接把上一问和追问用空格拼起来，产出
    ``2026年公司承担电费是多少 那1-5月啦``；检索/计划都不可用。
    """
    if not previous:
        return question
    current_period = _period_of(question)
    previous_year_match = _YEAR_RE.search(previous)
    previous_year_text = previous_year_match.group(0) if previous_year_match else fallback_year
    current_has_year = bool(_YEAR_RE.search(question))
    # 「提供一下2026年1-3月的」：带走上一问的主体+指标，换上当前年/期间
    if _is_incomplete_period_ask(question):
        entity, metric = _split_entity_metric(previous)
        year_m = _YEAR_RE.search(question)
        year_t = year_m.group(0) if year_m else previous_year_text
        if entity or metric:
            return _compose_topic_period(entity, metric, year_t, current_period)
    # 只补期间、没有主题：用上一问的主体 + 当前期间。
    if _needs_context(question) and current_period and not current_has_year:
        base = _QUESTION_TAIL_RE.sub("", previous).strip()
        if base:
            return f"{base}{current_period}是多少"
    # 自包含但漏了年份：只对带期间的追问补上一轮年份。
    if current_period and not current_has_year and previous_year_text:
        return f"{previous_year_text}{question}"
    # 「新东方的」：短主体追问，继承上一问的年/期间/指标
    if _needs_context(question) and not current_period:
        entity_now = _QUESTION_TAIL_RE.sub("", question).strip().rstrip("的")
        cjk_n = len(re.findall(r"[\u4e00-\u9fff]", entity_now))
        if 1 <= cjk_n <= 6:
            _prev_entity, metric = _split_entity_metric(previous)
            year_t = previous_year_text
            period = _period_of(previous)
            if metric or period:
                return _compose_topic_period(entity_now, metric, year_t, period)
    if _needs_context(question):
        return f"{previous} {question}"
    return question


_ELLIPSIS_TAIL_RE = re.compile(r"(的|呢|啦|吧)+[？?！!。…]*$")


def _needs_context(question: str) -> bool:
    """问题是否依赖上下文。

    触发条件（任一即可）：

    * 分词后的整词是指代（它/他/这个/上述…），「其他」「应该」不算；
    * 含追问展开用语（详细/继续/再说…）—— 「能介绍详细点吗？」这类不带指代；
    * 短省略尾（的/呢/啦/吧，主干不超过 4 个汉字）：「新东方的」「2025年啦」「V5版本呢」。
      「疏通是如何收费的」这种完整问句不算；
    * 极短（CJK < 4）又不是人名或编号：「年假」。

    四个字及以上、本身是完整名词的新问题不继承上一轮。「报警电话」不是追问。
    """
    text = (question or "").strip()
    if not text:
        return False
    if _has_anaphora(text):
        return True
    if any(marker in text for marker in _FOLLOWUP):
        return True
    if _is_incomplete_period_ask(text):
        return True
    # 「新东方的」「V5版本呢」才是省略尾。完整问句碰巧以「的」收尾
    # （「疏通是如何收费的」）不是追问，不能把上一轮整句粘上来。
    if _ELLIPSIS_TAIL_RE.search(text):
        stem = _ELLIPSIS_TAIL_RE.sub("", text)
        if len(re.findall(r"[\u4e00-\u9fff]", stem)) <= 4:
            return True
    cjk = re.findall(r"[\u4e00-\u9fff]", text)
    if len(cjk) >= 4:
        return False
    return not _is_standalone_lookup(text)


def _is_mock(provider: Any) -> bool:
    ref = getattr(provider, "ref", None)
    return bool(ref is not None and str(getattr(ref, "provider", "")).startswith("mock"))
