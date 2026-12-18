"""多轮会话上下文与查询改写（`00` §2.1、`04` §5.5、`01` §5.5）。

最要紧的两条：

* **群聊上下文按用户隔离** —— ``conversation_id`` 是共享的，没有用户维度就会串台；
* **答案缓存必须按历史分区** —— 同一个问题在不同上下文下答案不同，否则多轮里会复用上一轮的答案。
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from ekbs.api.app import create_app
from ekbs.provider.mock import MockLLMProvider
from ekbs.session import QueryRewriter, SessionStore, _needs_context
from tests.conftest import TEST_INTERNAL_TOKEN, user_id_of


@pytest.fixture
def sessions(runtime) -> SessionStore:
    return SessionStore(runtime.db, runtime.settings)


def test_append_and_load_round_trip(sessions: SessionStore) -> None:
    sessions.append("c1", "u1", [{"role": "user", "content": "年假多少天"}])
    sessions.append("c1", "u1", [{"role": "assistant", "content": "5 天 [1]"}])
    history = sessions.load("c1", "u1")
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[0]["content"] == "年假多少天"


def test_group_context_is_isolated_per_user(sessions: SessionStore) -> None:
    """群聊里 A 的上下文不能出现在 B 的历史里（04 §5.5）。"""
    sessions.append("group-1", "alice", [{"role": "user", "content": "A 的问题"}])
    sessions.append("group-1", "bob", [{"role": "user", "content": "B 的问题"}])
    assert [m["content"] for m in sessions.load("group-1", "alice")] == ["A 的问题"]
    assert [m["content"] for m in sessions.load("group-1", "bob")] == ["B 的问题"]
    assert sessions.load("group-1", "carol") == []


def test_max_turns_truncates_history(runtime, sessions: SessionStore) -> None:
    runtime.settings.session["context_max_turns"] = 1
    for index in range(4):
        sessions.append("c1", "u1", [{"role": "user", "content": f"问题{index}"}])
    history = sessions.load("c1", "u1")
    assert len(history) <= 2, history
    assert history[-1]["content"] == "问题3"


def test_ttl_expiry_returns_empty(runtime, sessions: SessionStore) -> None:
    runtime.settings.session["context_ttl_seconds"] = 60
    sessions.append("c1", "u1", [{"role": "user", "content": "旧问题"}])
    with runtime.db.sync_connect() as conn:
        conn.execute(
            "UPDATE ekbs_session_ctx SET updated_at = datetime('now', '+8 hours', '-2 hours')"
        )
        conn.commit()
    assert sessions.load("c1", "u1") == []
    assert sessions.cleanup_expired() == 1


def test_clear_removes_only_that_user(runtime, sessions: SessionStore) -> None:
    sessions.append("c1", "u1", [{"role": "user", "content": "x"}])
    sessions.append("c1", "u2", [{"role": "user", "content": "y"}])
    assert sessions.clear("c1", "u1") == 1
    assert sessions.load("c1", "u1") == []
    assert sessions.load("c1", "u2") != []


# ---------------------------------------------------------------------------
# 查询改写
# ---------------------------------------------------------------------------


def test_entry_caller_line_has_date_and_user() -> None:
    from datetime import datetime

    from ekbs.session import format_entry_caller

    text = format_entry_caller(
        now=datetime(2026, 12, 10, 22, 15),
        nick="雷航",
        dept="工程部",
        title="高级工程经理",
    )
    assert "2026年12月10日" in text
    assert "星期四" in text
    assert "雷航" in text
    assert "工程部" in text
    assert "高级工程经理" in text
    assert "【当前用户】" not in format_entry_caller(now=datetime(2026, 12, 10))


def test_chat_reply_rejects_invented_festival_date() -> None:
    from datetime import datetime

    from ekbs.session import chat_reply_states_other_date

    now = datetime(2026, 12, 10, 22, 17)
    assert chat_reply_states_other_date("今年春节是2月10号", now=now)
    assert not chat_reply_states_other_date("今天是12月10号", now=now)


def test_entry_chat_disclaimer_appended_once() -> None:
    from ekbs.session import with_entry_chat_disclaimer

    out = with_entry_chat_disclaimer("在的，直接问就行。")
    assert out.startswith("在的，直接问就行。")
    assert "未查询企业知识库" in out
    assert with_entry_chat_disclaimer(out) == out


def test_entry_chat_follows_model_decision() -> None:
    from ekbs.session import entry_should_talk

    assert entry_should_talk("llm_meta")
    assert entry_should_talk("meta_passthrough")
    assert not entry_should_talk("llm")
    assert not entry_should_talk("llm_rejected")


def test_anaphora_detection() -> None:
    assert _needs_context("那它需要提前几天申请")
    assert _needs_context("这个怎么算")
    assert _needs_context("他们需要提前申请")
    assert _needs_context("年假")  # 极短，又不是人名或编号
    assert not _needs_context("报警电话")  # 四个字的完整新问题，不继承上一轮
    assert _needs_context("新东方的")  # 省略尾，要继承上一问的指标
    assert not _needs_context("疏通是如何收费的")  # 完整问句以「的」收尾，不继承上一轮
    assert _needs_context("能介绍详细点吗？")  # 追问展开，无指代也要改写
    assert _needs_context("再说详细一点")
    assert not _needs_context("员工年假天数如何计算")
    assert not _needs_context("财务专用章由谁保管")
    # 整词：「其他」不是「他」，「应该」不是「该」
    assert not _needs_context("其他城市不超过400元")
    assert not _needs_context("应该提前几天")
    assert not _needs_context("其它部门怎么办")
    # 人名、编号本身完整，不因过短去补上一轮
    assert not _needs_context("张三")
    assert not _needs_context("何刚")
    assert not _needs_context("张三是谁")
    assert not _needs_context("118")
    assert not _needs_context("V4")
    assert not _needs_context("GB/T 50300")
    assert not _needs_context("制度〔2024〕15号")


async def test_rewriter_keeps_name_and_does_not_merge_false_anaphora(runtime) -> None:
    rewriter = QueryRewriter(settings=runtime.settings, strategy_override="heuristic")
    history = [
        {"role": "user", "content": "示例物联使用教程V4"},
        {"role": "assistant", "content": "见教程第 1 页 [1]"},
    ]
    name = await rewriter.rewrite("张三", history)
    assert name.rewritten == "张三"
    assert name.used_history is False
    plain = await rewriter.rewrite("其他城市不超过400元", history)
    assert plain.rewritten == "其他城市不超过400元"
    assert plain.used_history is False


async def test_rewriter_without_history_is_noop(runtime) -> None:
    rewriter = QueryRewriter(settings=runtime.settings)
    result = await rewriter.rewrite("年假有多少天", [])
    assert result.rewritten == "年假有多少天"
    assert result.used_history is False


async def test_rewriter_merges_previous_question_on_anaphora(runtime) -> None:
    rewriter = QueryRewriter(settings=runtime.settings, strategy_override="heuristic")
    history = [
        {"role": "user", "content": "年假有多少天"},
        {"role": "assistant", "content": "5 天 [1]"},
    ]
    result = await rewriter.rewrite("那它需要提前几天申请", history)
    assert result.strategy == "heuristic"
    assert result.used_history is True
    assert result.rewritten.startswith("年假有多少天")
    assert "提前几天申请" in result.rewritten


async def test_rewriter_merges_elaboration_followup(runtime) -> None:
    """「能介绍详细点吗？」无指代词，但必须并入上一轮主题（用户实测）。"""
    rewriter = QueryRewriter(settings=runtime.settings, strategy_override="heuristic")
    history = [
        {"role": "user", "content": "崔超是谁"},
        {"role": "assistant", "content": "崔超是…… [1]"},
    ]
    result = await rewriter.rewrite("能介绍详细点吗？", history)
    assert result.used_history is True
    assert result.rewritten.startswith("崔超是谁")
    assert "详细" in result.rewritten


async def test_rewriter_keeps_self_contained_question(runtime) -> None:
    """语义已经明确的问题不去污染它（并入历史会稀释查询向量）。"""
    rewriter = QueryRewriter(settings=runtime.settings, strategy_override="heuristic")
    history = [{"role": "user", "content": "年假有多少天"}]
    result = await rewriter.rewrite("财务专用章由谁保管", history)
    assert result.rewritten == "财务专用章由谁保管"
    assert result.used_history is False


async def test_rewriter_strategy_off(runtime) -> None:
    rewriter = QueryRewriter(settings=runtime.settings, strategy_override="off")
    history = [{"role": "user", "content": "年假有多少天"}]
    result = await rewriter.rewrite("那它呢", history)
    assert result.strategy == "off" and result.rewritten == "那它呢"


async def test_rewriter_llm_strategy_skips_mock_provider(runtime) -> None:
    """mock 不可用时不调 mock 模型；改写回落规则合并（避免固定串污染检索）。"""
    mock = MockLLMProvider()
    rewriter = QueryRewriter(settings=runtime.settings, llm=mock, strategy_override="llm")
    history = [{"role": "user", "content": "年假有多少天"}]
    result = await rewriter.rewrite("那它需要提前几天申请", history)
    assert result.strategy == "heuristic"
    assert result.used_history is True
    assert result.rewritten.startswith("年假有多少天")
    assert mock.calls == [], "不应把 mock 模型当改写器调用"


async def test_rewriter_llm_failed_keeps_original(runtime) -> None:
    """模型改写失败 → 原文进检索，不拼上一轮。"""

    class BoomLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-max"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            raise RuntimeError("boom")

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=BoomLLM(), strategy_override="llm"
    )
    history = [{"role": "user", "content": "新东方1-3月用电量"}]
    result = await rewriter.rewrite("提供一下2026年1-3月的", history)
    assert result.strategy == "llm_failed"
    assert result.rewritten == "提供一下2026年1-3月的"
    assert result.used_history is False


async def test_rewriter_llm_strategy_uses_real_provider(runtime) -> None:
    class FakeLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-max"

        ref = _Ref()

        def __init__(self) -> None:
            self.messages: list[list[dict[str, str]]] = []

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            self.messages.append([dict(m) for m in messages])
            return LLMResult(
                text='{"intent":"retrieval","query":"年假申请需要提前几天","variants":[]}',
                model="qwen-max",
            )

    llm = FakeLLM()
    rewriter = QueryRewriter(settings=runtime.settings, llm=llm, strategy_override="llm")
    history = [{"role": "user", "content": "年假有多少天"}]
    result = await rewriter.rewrite("那它需要提前几天申请", history)
    assert result.strategy == "llm"
    assert result.rewritten == "年假申请需要提前几天"
    assert result.sent_messages == llm.messages[0]
    assert len(llm.messages) == 1
    rewrite_call = llm.messages[0]
    assert len(rewrite_call) == 2
    assert rewrite_call[0]["role"] == "system"
    assert rewrite_call[1]["role"] == "user"
    system = rewrite_call[0]["content"]
    user = rewrite_call[1]["content"]
    assert "查询改写" in system
    assert "intent" in system and "variants" in system
    assert "先判断这句话" not in system
    assert "青禾店2025年用水量" in system
    assert "新东方" not in system
    assert "桔子酒店" not in system
    assert "对话历史（最近一轮" in user
    assert "最新问题：那它需要提前几天申请" in user


async def test_rewriter_llm_history_window_is_last_round_only(runtime) -> None:
    """改写 user 消息只拼最近 1 轮（最多 2 条）；更早轮次不得进入。"""

    class FakeLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-max"

        ref = _Ref()

        def __init__(self) -> None:
            self.messages: list[list[dict[str, str]]] = []

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            self.messages.append([dict(m) for m in messages])
            return LLMResult(
                text='{"intent":"retrieval","query":"示例物联V5使用教程","variants":[]}',
                model="qwen-max",
            )

    llm = FakeLLM()
    rewriter = QueryRewriter(settings=runtime.settings, llm=llm, strategy_override="llm")
    # 用不会出现在示例里的独特内容，避免与 prompt 模板示例撞车
    history = [
        {"role": "user", "content": "崔超是谁"},
        {"role": "assistant", "content": "崔超简介 [1]"},
        {"role": "user", "content": "张三负责什么"},
        {"role": "assistant", "content": "产品侧 [1]"},
        {"role": "user", "content": "示例物联使用教程V4"},
        {"role": "assistant", "content": "见教程第 1 页 [1]"},
    ]
    result = await rewriter.rewrite("V5版本呢", history)
    assert result.strategy == "llm"
    assert result.rewritten == "示例物联V5使用教程"
    user = llm.messages[0][1]["content"]
    after_history = user.split("对话历史（最近一轮，可为空）：", 1)[1]
    history_section = after_history.split("最新问题：", 1)[0]
    assert "示例物联使用教程V4" in history_section
    assert "见教程第 1 页" in history_section
    assert "崔超是谁" not in history_section
    assert "张三负责什么" not in history_section
    assert "最新问题：V5版本呢" in user


async def test_rewriter_llm_guard_rejects_foreign_entity(runtime) -> None:
    """改写若抄进历史∪原话没有的主体，拒绝并回退（防 few-shot 污染）。"""

    class FakeLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-max"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            return LLMResult(text="新东方2025年1-3月用电量", model="qwen-max")

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=FakeLLM(), strategy_override="llm"
    )
    history = [
        {"role": "user", "content": "桔子酒店2024年12月用水量"},
        {"role": "assistant", "content": "桔子酒店2024年12月用水量为108 m³[2]。"},
    ]
    result = await rewriter.rewrite("2025年啦", history)
    assert result.strategy in {"llm_rejected", "llm_guarded"}
    assert "新东方" not in result.rewritten


async def test_rewriter_llm_does_not_glue_previous_topic_onto_new_lookup(runtime) -> None:
    """「报警电话」是完整新问题，模型把上一问配电房拼进来时拒绝并回原问。"""

    class FakeLLM:
        class _Ref:
            provider = "deepseek"
            model = "deepseek-flash"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            return LLMResult(
                text='{"intent":"retrieval","query":"2026年配电房运行负载 报警电话","variants":[]}',
                model="deepseek-flash",
            )

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=FakeLLM(), strategy_override="llm"
    )
    history = [
        {"role": "user", "content": "2026年配电房运行负载"},
        {"role": "assistant", "content": "842 A [19]"},
    ]
    result = await rewriter.rewrite("报警电话", history)
    assert result.strategy == "llm_rejected"
    assert result.rewritten == "报警电话"


async def test_rewriter_llm_fills_subject_left_out_of_followup(runtime) -> None:
    """「有多少台变压器」没写主体，允许补上一轮的配电室，不必带上年份。"""

    class FakeLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            blob = "\n".join(str(m.get("content") or "") for m in messages)
            assert "4-1配电室2026年最大电流" in blob
            assert "【当前用户】雷航" in blob
            return LLMResult(
                text='{"intent":"retrieval","query":"4-1配电室有多少台变压器","variants":[]}',
                model="qwen-flash",
            )

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=FakeLLM(), strategy_override="llm"
    )
    history = [
        {"role": "user", "content": "4-1配电室2026年最大电流"},
        {"role": "assistant", "content": "4-1配电室2026年最大电流为 1821 A。"},
    ]
    result = await rewriter.rewrite(
        "有多少台变压器",
        history,
        caller="【当前时间】2026年12月10日，星期四\n【当前用户】雷航，部门：工程部，岗位：高级工程经理",
    )
    assert result.strategy == "llm"
    assert result.rewritten == "4-1配电室有多少台变压器"


async def test_rewriter_llm_guard_accepts_history_entity(runtime) -> None:
    class FakeLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-max"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            return LLMResult(text="桔子酒店2025年用水量", model="qwen-max")

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=FakeLLM(), strategy_override="llm"
    )
    history = [
        {"role": "user", "content": "桔子酒店2024年12月用水量"},
        {"role": "assistant", "content": "108"},
    ]
    result = await rewriter.rewrite("2025年啦", history)
    assert result.strategy == "llm"
    assert result.rewritten == "桔子酒店2025年用水量"


async def test_rewriter_llm_rejects_dropped_budget_total_invariant(runtime) -> None:
    """多轮 llm 改写须过不变量闸：原问「总额」不能被改成「各月明细」类问法。"""

    class FakeLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-max"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            return LLMResult(text="2027年物业工程部各月预算明细", model="qwen-max")

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=FakeLLM(), strategy_override="llm"
    )
    history = [
        {"role": "user", "content": "2027年物业工程部预算总额"},
        {"role": "assistant", "content": "2049450 [1]"},
    ]
    result = await rewriter.rewrite("再确认一下", history)
    assert result.strategy in {"llm_rejected", "llm_guarded"}
    assert "各月" not in result.rewritten
    assert result.rewritten != "2027年物业工程部各月预算明细"


class _AngleRef:
    provider = "dashscope"
    model = "qwen-turbo"


class _AngleLLM:
    def __init__(self, text: str = "", boom: bool = False) -> None:
        self.text = text
        self.boom = boom
        self.prompts: list[str] = []
        self.ref = _AngleRef()

    async def generate(self, messages, **kwargs):
        from ekbs.provider.base import LLMResult

        self.prompts.append(str(messages[-1]["content"]))
        if self.boom:
            raise RuntimeError("timeout")
        return LLMResult(text=self.text, model="qwen-turbo")


async def test_fast_model_angles_are_shared_and_keep_original(runtime) -> None:
    """pipeline 一次返回的 variants 同时给关键词和向量；第 1 条必须是主 query。"""
    runtime.settings.retrieval.multi_query = 3
    runtime.settings.retrieval.dense_multi_query = 3

    class PipelineLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            return LLMResult(
                text=(
                    '{"intent":"retrieval","query":"请问年假有多少天",'
                    '"variants":["员工年假一共有几天","年假天数是如何规定的",'
                    '"这是一段用来解释为什么要这样问的很长很长很长很长很长很长很长很长很长很长的说明文字不应该进入检索"]}'
                ),
                model="qwen-flash",
            )

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=PipelineLLM(), strategy_override="llm"
    )
    result = await rewriter.rewrite("请问年假有多少天", [])
    assert result.rewritten == "请问年假有多少天"
    assert result.sparse_variants == [
        "请问年假有多少天",
        "员工年假一共有几天",
        "年假天数是如何规定的",
    ]
    assert result.dense_variants == result.sparse_variants
    assert rewriter.expand_variants("请问年假有多少天") == result.sparse_variants
    assert rewriter.expand_dense_variants("请问年假有多少天") == result.dense_variants


async def test_multi_query_one_drops_extra_rewrite_angles(runtime) -> None:
    """multi_query=1：模型另给的同义问法不进检索，只留改写后的主查询。"""
    runtime.settings.retrieval.multi_query = 1
    runtime.settings.retrieval.dense_multi_query = 1

    class PipelineLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()

        async def generate(self, messages, **kwargs):  # noqa: ANN001, ANN202
            from ekbs.provider.base import LLMResult

            return LLMResult(
                text=(
                    '{"intent":"retrieval","query":"24号楼配电室的变压器信息",'
                    '"variants":["24号楼配电室变压器有几台","24号楼配电室变压器容量"]}'
                ),
                model="qwen-flash",
            )

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=PipelineLLM(), strategy_override="llm"
    )
    result = await rewriter.rewrite("24号楼配电室，变压器信息", [])
    assert result.rewritten == "24号楼配电室的变压器信息"
    assert result.sparse_variants == ["24号楼配电室的变压器信息"]
    assert result.dense_variants == ["24号楼配电室的变压器信息"]


async def test_model_angles_expand_the_context_query_not_the_history(runtime) -> None:
    runtime.settings.retrieval.multi_query = 3

    class PipelineLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()
        last_user = ""

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            type(self).last_user = str((messages[-1] or {}).get("content") or "")
            return LLMResult(
                text=(
                    '{"intent":"retrieval","query":"年假申请需要提前几天",'
                    '"variants":["年假申请的提前天数是多少","请假需要提前多久"]}'
                ),
                model="qwen-flash",
            )

    PipelineLLM.last_user = ""
    rewriter = QueryRewriter(
        settings=runtime.settings, llm=PipelineLLM(), strategy_override="llm"
    )
    history = [
        {"role": "user", "content": "年假有多少天"},
        {"role": "assistant", "content": "5 天 [1]"},
    ]
    result = await rewriter.rewrite("那它需要提前几天申请", history)
    assert result.rewritten == "年假申请需要提前几天"
    assert result.sparse_variants[0] == result.rewritten
    assert "5 天" in PipelineLLM.last_user  # 历史可进 user；variants 不另调模型
    assert "最新问题：那它需要提前几天申请" in PipelineLLM.last_user


async def test_model_angle_failure_keeps_rule_variants(runtime) -> None:
    runtime.settings.retrieval.multi_query = 3
    runtime.settings.retrieval.dense_multi_query = 3
    rewriter = QueryRewriter(
        settings=runtime.settings, expand_llm=_AngleLLM(boom=True),
    )
    result = await rewriter.rewrite("请问年假有多少天", [])
    plain = QueryRewriter(settings=runtime.settings)
    assert result.sparse_variants == plain.expand_variants("请问年假有多少天")
    assert result.dense_variants == plain.expand_dense_variants("请问年假有多少天")
    assert "员工年假一共有几天" not in result.sparse_variants


# ---------------------------------------------------------------------------
# 链路与接口
# ---------------------------------------------------------------------------


async def test_pipeline_multi_turn_records_rewrite_and_context(seeded) -> None:
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))
    first = await runtime.pipeline.answer(
        "年假有多少天", alice, conversation_id="conv-1", use_cache=False
    )
    assert first.refused is False and first.rewritten_query == "年假有多少天"

    second = await runtime.pipeline.answer(
        "那它需要提前几天申请", alice, conversation_id="conv-1", use_cache=False
    )
    assert second.history_used is True
    assert second.rewritten_query.startswith("年假有多少天")

    # 上下文已落库，且键含用户维度
    with runtime.db.sync_connect() as conn:
        row = conn.execute(
            "SELECT dingtalk_userid, turn, payload FROM ekbs_session_ctx "
            "WHERE conversation_id = 'conv-1'"
        ).fetchone()
        assert row["dingtalk_userid"] == "demo_alice"
        assert int(row["turn"]) >= 2
        # 说明：审计由 API 层写（ekbs/api/qa.py），这里直接调 pipeline 不会落审计 —— 见下一个用例


async def test_followup_history_never_enters_generation_prompt(seeded) -> None:
    """会话历史只用于查询改写，绝不进生成 prompt。

    追问轮：改写把上一轮主题并进自包含问句；生成端吃「系统提示 + 改写后问句」
    （与检索同一口径，避免原句丢年份/主体），仍不得带历史 user/assistant 消息。
    """
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))
    await runtime.pipeline.answer("年假有多少天", alice, conversation_id="conv-g")
    second = await runtime.pipeline.answer(
        "那它需要提前几天申请", alice, conversation_id="conv-g"
    )
    # 第二轮确实是追问：改写用到了历史，但历史只能进改写，不能进生成
    assert second.history_used is True
    assert second.rewritten_query.startswith("年假有多少天")

    last_messages = runtime.pipeline.providers.llm.calls[-1]
    roles = [m["role"] for m in last_messages]
    assert roles[0] == "system"
    assert "assistant" not in roles, "生成 prompt 不得带历史 assistant 消息"
    user_contents = [m["content"] for m in last_messages if m["role"] == "user"]
    assert user_contents == [second.rewritten_query], (
        "生成 prompt 应用改写后问句（与检索一致），且不得带历史"
    )


async def test_answer_cache_is_partitioned_by_history(seeded) -> None:
    """只有追问（rewrite 用到历史）才分缓存键；自包含问题不带历史、可共享。

    自包含问题重复问时，UI/钉钉应产出同一份 prompt、同一答案，
    所以历史指纹不进键；真正的上下文差异来自“追问/指代”。
    """
    runtime, _ = seeded
    alice = await runtime.perm_context(user_id_of(runtime.db, "demo_alice"))
    first = await runtime.pipeline.answer("年假有多少天", alice, conversation_id="c-a")
    second = await runtime.pipeline.answer("那它需要提前几天申请", alice, conversation_id="c-a")
    assert first.history_used is False
    assert second.history_used is True
    with runtime.db.sync_connect() as conn:
        keys = [
            str(r["cache_key"])
            for r in conn.execute(
                "SELECT cache_key FROM ekbs_cache WHERE cache_key LIKE 'ekbs:cache:answer:%'"
            ).fetchall()
        ]
    assert len(keys) == 2, f"追问必须与首轮分缓存键：{keys}"
    assert all(alice.fingerprint in key for key in keys)


async def test_api_multi_turn_and_session_clear(seeded) -> None:
    runtime, _ = seeded
    app = create_app(runtime.settings)
    alice_id = user_id_of(runtime.db, "demo_alice")
    headers = {
        "X-Internal-Token": TEST_INTERNAL_TOKEN,
        "X-Internal-User-Id": str(alice_id),
    }
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        first = await client.post(
            "/api/v1/qa/chat",
            json={"question": "年假有多少天", "conversation_id": "conv-api"},
            headers=headers,
        )
        assert first.status_code == 200
        assert first.json()["rewritten_query"] == "年假有多少天"

        second = await client.post(
            "/api/v1/qa/chat",
            json={"question": "那它需要提前几天申请", "conversation_id": "conv-api"},
            headers=headers,
        )
        body = second.json()
        assert body["history_used"] is True
        assert body["rewritten_query"].startswith("年假有多少天")

        # 审计里同时留下原问题与改写后的查询（01 §5.4 的 rewritten_query）
        with runtime.db.sync_connect() as conn:
            audit = conn.execute(
                "SELECT question, rewritten_query FROM ekbs_qa_message "
                "WHERE rewritten_query != '' ORDER BY message_id DESC LIMIT 1"
            ).fetchone()
        assert audit is not None, "审计必须记录改写后的查询"
        assert audit["question"] == "那它需要提前几天申请"
        assert audit["rewritten_query"].startswith("年假有多少天")

        cleared = await client.post(
            "/api/v1/qa/session/clear", params={"conversation_id": "conv-api"},
            headers=headers,
        )
        assert cleared.status_code == 200
        assert cleared.json()["removed"] >= 1


async def test_same_conversation_reuses_one_audit_session(seeded) -> None:
    """同一 conversation_id 的两轮问答必须落在**同一个** qa_session 里，turn 递增。

    回归测试：早先把 conversation_id 当 session_id 查，导致每轮新建会话、turn 恒为 1，
    「按会话完整回溯」失效（00 §4 要求审计完备率 100%）。
    """
    runtime, _ = seeded
    app = create_app(runtime.settings)
    alice_id = user_id_of(runtime.db, "demo_alice")
    headers = {"X-Internal-Token": TEST_INTERNAL_TOKEN, "X-Internal-User-Id": str(alice_id)}
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        first = await client.post(
            "/api/v1/qa/chat",
            json={"question": "年假有多少天", "conversation_id": "conv-session"},
            headers=headers,
        )
        second = await client.post(
            "/api/v1/qa/chat",
            json={"question": "那它需要提前几天申请", "conversation_id": "conv-session"},
            headers=headers,
        )
        assert first.json()["session_id"] == second.json()["session_id"]
        assert (first.json()["turn"], second.json()["turn"]) == (1, 2)

    with runtime.db.sync_connect() as conn:
        sessions = conn.execute(
            "SELECT session_id, message_count, conversation_id FROM ekbs_qa_session "
            "WHERE conversation_id = 'conv-session'"
        ).fetchall()
        turns = [
            int(r["turn"])
            for r in conn.execute(
                "SELECT turn FROM ekbs_qa_message WHERE session_id = ? ORDER BY message_id",
                (sessions[0]["session_id"],),
            ).fetchall()
        ]
    assert len(sessions) == 1, "同一会话只能有一个 qa_session"
    assert int(sessions[0]["message_count"]) == 4  # 两轮 × (user+assistant)
    assert turns == [1, 2]


async def test_rewriter_merges_period_followup_without_previous_question_noise(runtime) -> None:
    rewriter = QueryRewriter(settings=runtime.settings, strategy_override="heuristic")
    history = [
        {"role": "user", "content": "2026年公司承担电费是多少"},
        {"role": "assistant", "content": "1,921,171.03 元 [1]"},
    ]
    result = await rewriter.rewrite("那1-5月啦", history)
    assert result.used_history is True
    assert result.rewritten == "2026年公司承担电费1-5月是多少"


async def test_rewriter_merges_solicit_year_period_keep_entity_metric(runtime) -> None:
    """「提供一下2026年1-3月的」须继承上一问主体，不能丢掉新东方/用电量。"""
    from ekbs.session import _merge_followup

    assert (
        _merge_followup("新东方1-3月用电量", "提供一下2026年1-3月的")
        == "新东方2026年1-3月用电量是多少"
    )
    rewriter = QueryRewriter(settings=runtime.settings, strategy_override="heuristic")
    history = [
        {"role": "user", "content": "新东方1-3月用电量"},
        {"role": "assistant", "content": "2025年…[1]"},
    ]
    result = await rewriter.rewrite("提供一下2026年1-3月的", history)
    assert result.used_history is True
    assert result.rewritten == "新东方2026年1-3月用电量是多少"


async def test_rewriter_merges_short_entity_followup(runtime) -> None:
    """「新东方的」继承上一问已钉死的年/期间/指标。"""
    from ekbs.session import _merge_followup

    assert (
        _merge_followup("新东方2026年1-3月用电量是多少", "新东方的")
        == "新东方2026年1-3月用电量是多少"
    )


def test_complete_fee_question_does_not_inherit_previous_sentence() -> None:
    """完整问句以「的」结尾时，回落合并不得把上一轮整句粘在后面。"""
    from ekbs.session import _merge_followup

    assert (
        _merge_followup("4号楼配电房变压器容量，", "疏通是如何收费的")
        == "疏通是如何收费的"
    )


async def test_operator_rewrite_prompt_is_not_sent_twice(runtime, tmp_path) -> None:
    """运营模板已含 JSON intent 和历史占位符时，不再追加第二段系统说明，也不把历史再贴进用户消息。"""
    from ekbs.prompts import PromptStore, set_prompt_store
    from ekbs.provider.base import LLMResult

    store = PromptStore(tmp_path / "overrides.json")
    set_prompt_store(store)
    store.upsert(
        "rewrite.pipeline",
        "改写规则。只输出一行 JSON："
        '{"intent":"chat"|"retrieval","reply":"...","query":"...","variants":[]}\n'
        "【历史对话】 {history}\n【当前问题】 {question}",
        actor="test",
    )

    class FakeLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()

        def __init__(self) -> None:
            self.messages: list[list[dict[str, str]]] = []

        async def generate(self, messages, **kwargs):
            self.messages.append([dict(m) for m in messages])
            return LLMResult(
                text='{"intent":"retrieval","query":"疏通是如何收费的","variants":[]}',
                model="qwen-flash",
            )

    llm = FakeLLM()
    try:
        rewriter = QueryRewriter(settings=runtime.settings, llm=llm, strategy_override="llm")
        await rewriter.rewrite(
            "疏通是如何收费的",
            [{"role": "user", "content": "4号楼配电房变压器容量"}],
        )
    finally:
        set_prompt_store(None)

    system = llm.messages[0][0]["content"]
    user = llm.messages[0][1]["content"]
    assert system.count("改写规则") == 1
    assert "先判断这句话" not in system
    assert system.count("4号楼配电房变压器容量") == 1
    assert user == "最新问题：疏通是如何收费的"


async def test_operator_oneliner_contract_gets_json_route(runtime, tmp_path) -> None:
    """运营写「仅输出一句话」时仍须附上 JSON 路由，并抹掉冲突收尾。"""
    from ekbs.prompts import PromptStore, set_prompt_store
    from ekbs.provider.base import LLMResult

    store = PromptStore(tmp_path / "overrides.json")
    set_prompt_store(store)
    store.upsert(
        "rewrite.pipeline",
        "改写规则。\n【历史对话】 {history}\n【当前问题】 {question}\n"
        "改写结果（仅输出一句话，不要解释）：",
        actor="test",
    )

    class FakeLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()

        def __init__(self) -> None:
            self.messages: list[list[dict[str, str]]] = []

        async def generate(self, messages, **kwargs):
            self.messages.append([dict(m) for m in messages])
            return LLMResult(
                text='{"intent":"retrieval","query":"疏通是如何收费的","variants":[]}',
                model="qwen-flash",
            )

    llm = FakeLLM()
    try:
        rewriter = QueryRewriter(settings=runtime.settings, llm=llm, strategy_override="llm")
        await rewriter.rewrite(
            "疏通是如何收费的",
            [
                {"role": "user", "content": "工作手册里面对公区作业的要求"},
                {
                    "role": "assistant",
                    "content": "根据手册，公区作业要求如下：" + ("很长答案。" * 40),
                },
            ],
        )
    finally:
        set_prompt_store(None)

    system = llm.messages[0][0]["content"]
    assert "先判断这句话" in system
    assert '"intent":"chat"' in system or '"intent":"retrieval"' in system
    assert "仅输出一句话" not in system
    # 助手长答被截到约 80 字，不应整段灌进 system
    assert system.count("很长答案。") < 20
    assert "…" in system
    assert "工作手册里面对公区作业的要求" in system


async def test_greeting_nihao_a_does_not_paste_previous(runtime) -> None:
    """「你好啊」不得粘上一轮检索主题。"""
    from ekbs.session import _is_non_retrieval_utterance

    assert _is_non_retrieval_utterance("你好啊")
    assert _is_non_retrieval_utterance("你好")

    class ChattyLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            # 模拟旧运营模板下模型把闲聊话术当「一句话」吐出
            return LLMResult(
                text="你好呀，我是小鸮，熙街企业内部知识助手～今天想聊点啥？",
                model="qwen-flash",
            )

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=ChattyLLM(), strategy_override="llm"
    )
    history = [
        {"role": "user", "content": "工作手册里面对公区作业的要求"},
        {"role": "assistant", "content": "公区作业五条…"},
    ]
    result = await rewriter.rewrite("你好啊", history)
    assert result.strategy == "llm_meta"
    assert result.rewritten == "你好啊"
    assert result.used_history is False
    assert "公区作业" not in result.rewritten
    assert "小鸮" in (result.direct_reply or "")


async def test_rewriter_carries_year_for_period_question(runtime) -> None:
    rewriter = QueryRewriter(settings=runtime.settings, strategy_override="heuristic")
    history = [{"role": "user", "content": "2026年公司承担电费是多少"}]
    result = await rewriter.rewrite("公司承担电费1-5月是多少", history)
    assert result.rewritten == "2026年公司承担电费1-5月是多少"


async def test_rewriter_carries_year_from_older_turn(runtime) -> None:
    rewriter = QueryRewriter(settings=runtime.settings, strategy_override="heuristic")
    history = [
        {"role": "user", "content": "2026年公司承担电费是多少"},
        {"role": "assistant", "content": "1,921,171.03 元 [1]"},
        {"role": "user", "content": "那1-5月啦"},
        {"role": "assistant", "content": "789,663.63 元 [1]"},
    ]
    result = await rewriter.rewrite("公司承担电费1-5月是多少", history)
    assert result.rewritten == "2026年公司承担电费1-5月是多少"


async def test_rewriter_llm_meta_judge_skips_rewrite_and_expand(runtime) -> None:
    """寒暄由 pipeline 判定为 meta：原文直通且不二次扩写。"""

    class PipelineLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()
        calls = 0

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            type(self).calls += 1
            system = str((messages[0] or {}).get("content") or "")
            assert "查询改写" in system
            return LLMResult(
                text='{"intent":"meta","query":"在吗","variants":[]}',
                model="qwen-flash",
            )

    class ExpandLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()
        called = False

        async def generate(self, messages, **kwargs):
            type(self).called = True
            from ekbs.provider.base import LLMResult

            return LLMResult(text="不应扩写\n也不该到这", model="qwen-flash")

    runtime.settings.retrieval.multi_query = 3
    PipelineLLM.calls = 0
    ExpandLLM.called = False
    rewriter = QueryRewriter(
        settings=runtime.settings,
        llm=PipelineLLM(),
        expand_llm=ExpandLLM(),
        strategy_override="llm",
    )
    history = [
        {"role": "user", "content": "年假有多少天"},
        {"role": "assistant", "content": "5 天"},
    ]
    result = await rewriter.rewrite("在吗", history, collect_debug=True)
    assert result.strategy == "llm_meta"
    assert result.rewritten == "在吗"
    assert result.used_history is False
    assert PipelineLLM.calls == 1
    assert ExpandLLM.called is False
    assert any(step.get("step") == "llm_pipeline_prompt" for step in result.debug_trace)


async def test_model_chat_intent_is_direct_reply(runtime) -> None:
    """模型判定为对话时带上回复，不按词表、也不改写成检索句。"""

    class ChatLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            system = str((messages[0] or {}).get("content") or "")
            assert "跟人说话" in system
            return LLMResult(
                text='{"intent":"chat","reply":"在的，直接说你要查的内容。","query":"","variants":[]}',
                model="qwen-flash",
            )

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=ChatLLM(), strategy_override="llm"
    )
    result = await rewriter.rewrite("今天心情怎么样", [])
    assert result.strategy == "llm_meta"
    assert result.direct_reply == "在的，直接说你要查的内容。"
    assert result.rewritten == "今天心情怎么样"


async def test_invented_festival_date_is_not_entry_chat(runtime) -> None:
    """闲聊里报了不是今天的日期，就不当成闲聊，改走检索。"""

    class ChatLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            return LLMResult(
                text=(
                    '{"intent":"chat","reply":"今天不是春节，今年是2月10号。",'
                    '"query":"","variants":[]}'
                ),
                model="qwen-flash",
            )

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=ChatLLM(), strategy_override="llm"
    )
    result = await rewriter.rewrite("今天是春节吗", [])
    assert result.strategy == "llm"
    assert result.direct_reply == ""
    assert result.rewritten == "今天是春节吗"


async def test_entry_model_replies_to_greeting(runtime) -> None:
    class ChatLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-flash"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            system = str((messages[0] or {}).get("content") or "")
            assert "钉钉助手" in system
            return LLMResult(text="在的，直接问制度或数据就行。", model="qwen-flash")

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=ChatLLM(), strategy_override="llm"
    )
    reply = await rewriter.reply_to_user("在吗", [])
    assert reply.startswith("在的")


async def test_rewriter_llm_keeps_self_contained_location_ask(runtime) -> None:
    """钉钉 turn494：局放位置问句不得坍缩成「一期开闭所」（现一律走 LLM，靠校验闸拦）。"""

    class BadLLM:
        class _Ref:
            provider = "dashscope"
            model = "qwen-max"

        ref = _Ref()

        async def generate(self, messages, **kwargs):
            from ekbs.provider.base import LLMResult

            return LLMResult(
                text='{"intent":"retrieval","query":"一期开闭所","variants":[]}',
                model="qwen-max",
            )

    rewriter = QueryRewriter(
        settings=runtime.settings, llm=BadLLM(), strategy_override="llm"
    )
    history = [
        {"role": "user", "content": "开闭所局放信息"},
        {"role": "assistant", "content": "一期开闭所配置局放监测…[1]"},
        {"role": "user", "content": "有多少个局放"},
        {"role": "assistant", "content": "资料中没有可核对的文字依据…"},
    ]
    result = await rewriter.rewrite("局放安装在什么位置", history)
    assert result.strategy in {"llm_rejected", "llm_guarded"}
    assert result.rewritten == "局放安装在什么位置"
    assert result.rewritten != "一期开闭所" or result.rewritten == "局放安装在什么位置"
