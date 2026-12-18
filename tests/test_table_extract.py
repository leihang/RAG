"""精排块确定性提取 + 数字计算意图门闸。"""

from __future__ import annotations

from types import SimpleNamespace

from ekbs.retrieval.structured_query import (
    is_document_stated_value_intent,
    is_numeric_calc_intent,
    is_structured_query_intent,
    resolve_structured_op,
    wants_document_prose,
)
from ekbs.retrieval.table_extract import (
    extract_from_table_chunks,
    format_table_list_all_answer,
    module_diff,
    module_sum,
    parse_table_list_all_intent,
)


def test_is_numeric_calc_intent_covers_detail_and_period_metric() -> None:
    assert is_numeric_calc_intent("2026年9月公共用电量明细")
    assert is_numeric_calc_intent("示例花园2026年2月差异电费")
    assert is_numeric_calc_intent("2025年1-3月锅炉燃气单价平均值")
    assert not is_numeric_calc_intent("年假怎么请")
    assert not is_numeric_calc_intent("交接班要注意什么")


def test_ppt_prose_basis_allows_numeric_prose_fallback() -> None:
    """PPT 分析页正文已写明同比结论时，旁路失败应回退散文，不能硬拒。"""
    from ekbs.retrieval.pipeline import RetrievalPipeline, RetrievalResult, RetrievedChunk

    prose = RetrievedChunk(
        chunk_id=1,
        doc_id=238,
        shard_id="kb_all_L1",
        content=(
            "第7页\n1. 能耗管理1-9月电费（工程部）\n"
            "总用电费累计:2026比2025+0.08%差异小（原因为商户住宅 +1.93%，公司承担 -19.47%）"
        ),
        chunk_type="parent",
        doc_title="工程部/2026年10月工作汇报-工程",
        page_from=7,
        page_to=7,
        source_path="/data/汇报.pptx",
    )
    placeholder = RetrievedChunk(
        chunk_id=2,
        doc_id=238,
        shard_id="kb_all_L1",
        content="第6页\n1. 能耗管理1-9月电费\n\n[表格 3]\n\n[表格 4]\n\n（备注）三年数据对比",
        chunk_type="parent",
        doc_title="工程部/2026年10月工作汇报-工程",
        page_from=6,
        page_to=6,
        source_path="/data/汇报.pptx",
    )
    table = RetrievedChunk(
        chunk_id=3,
        doc_id=238,
        shard_id="kb_all_L1",
        content="类别=公司承担用电/费; 2025年=287340; 2026年=244532",
        chunk_type="table",
        doc_title="工程部/2026年10月工作汇报-工程",
        page_from=6,
        page_to=6,
        source_path="/data/汇报.pptx",
    )
    assert RetrievalPipeline._chunk_has_substantive_prose(prose)
    assert not RetrievalPipeline._chunk_has_substantive_prose(placeholder)
    assert not RetrievalPipeline._chunk_has_substantive_prose(table)
    with_prose = RetrievalResult(query="q", chunks=[placeholder, prose, table])
    tables_only = RetrievalResult(query="q", chunks=[placeholder, table])
    assert RetrievalPipeline._retrieval_has_prose_basis(with_prose)
    assert not RetrievalPipeline._retrieval_has_prose_basis(tables_only)


def test_structured_bypass_only_for_spreadsheet_sources() -> None:
    """旁路唯一规则：命中电子表格才尝试；PPT 内嵌表不算。"""
    from ekbs.retrieval.numeric import MODE_AUTO, MODE_NUMERIC, MODE_PROSE
    from ekbs.retrieval.pipeline import RetrievalPipeline, RetrievalResult, RetrievedChunk

    q = "2026年1-9月公司承担电费与2025年同期相比变化如何？"
    assert is_numeric_calc_intent(q)

    ppt = RetrievedChunk(
        chunk_id=1,
        doc_id=238,
        shard_id="s",
        content="公司承担 -19.47%",
        chunk_type="parent",
        source_path="/raw/工程汇报.pptx",
    )
    xlsx = RetrievedChunk(
        chunk_id=2,
        doc_id=235,
        shard_id="s",
        content="类别=公司承担用电/费; 2026年=244532",
        chunk_type="table",
        source_path="/raw/能耗分析.xlsx",
    )
    pipe = RetrievalPipeline.__new__(RetrievalPipeline)
    ppt_ret = RetrievalResult(query=q, chunks=[ppt])
    xlsx_ret = RetrievalResult(query=q, chunks=[xlsx])
    assert not RetrievalPipeline._retrieval_has_spreadsheet(ppt_ret)
    assert RetrievalPipeline._retrieval_has_spreadsheet(xlsx_ret)
    assert not pipe._should_try_structured_plan(q, ppt_ret, MODE_AUTO)
    assert not pipe._should_try_structured_plan(q, ppt_ret, MODE_NUMERIC)
    assert pipe._should_try_structured_plan(q, xlsx_ret, MODE_PROSE)
    assert pipe._should_try_structured_plan(q, xlsx_ret, MODE_NUMERIC)


def test_entity_from_how_many_transformers() -> None:
    """「一共有多少台变压器」必须抽出设备名，否则会 COUNT(*) 全库行。"""
    from ekbs.retrieval.structured_query import _entity_from_question

    assert _entity_from_question("一共有多少台变压器") == "变压器"
    assert _entity_from_question("变压器一共有多少台") == "变压器"
    assert _entity_from_question("有几台变压器？") == "变压器"
    assert _entity_from_question("一共有多少台") is None


def test_location_entity_variants_match_switchroom_aliases() -> None:
    from ekbs.retrieval.structured_query import (
        _entity_from_question,
        entity_match_variants,
    )

    variants = entity_match_variants("1期4号配电房")
    assert "一期4#专配室" in variants
    assert "1期4号配电房" in variants
    assert _entity_from_question("二期15#专配室2026年9月变压器损耗合计") == "二期15#专配室"
    assert _entity_from_question("1期4号配电房2026年9月变压器损耗是多少") == "1期4号配电房"


def test_extract_switchroom_transformer_loss_ignores_daily_loss_column() -> None:
    """问损耗时不得把理论表「日损耗」当成实测「损耗」。"""
    chunk = SimpleNamespace(
        chunk_id=1,
        doc_id=10,
        content=(
            "相关表头: 序号 | 安装地点 | 日损耗 | 每月损耗 | 损耗\n"
            "序号=1; 安装地点=一期4#专配室; 日损耗=193.8; 每月损耗=5814; 损耗=-2569"
        ),
    )
    hit = extract_from_table_chunks(
        [chunk],
        entity="1期4号配电房",
        period="2026-09",
        metric="变压器损耗",
        columns=["安装地点", "损耗"],
        prefer_doc_ids=[10],
    )
    assert not hit.is_na
    assert float(hit.value) == -2569.0


def test_extract_strips_trailing_value_suffix_on_entity() -> None:
    """问「变压器损耗值」应对上表内「项目=变压器损耗」。"""
    from ekbs.retrieval.structured_query import _entity_from_question

    chunk = SimpleNamespace(
        chunk_id=1,
        doc_id=10,
        content=(
            "相关表头: 类别 | 项目 | 9用量（kw.h)\n"
            "类别=公共; 项目=变压器损耗; 9用量（kw.h)=91064.80"
        ),
    )
    assert _entity_from_question("变压器损耗值2026年9月是多少") == "变压器损耗"
    hit = extract_from_table_chunks(
        [chunk],
        entity="变压器损耗值",
        period="2026-09",
        columns=["项目", "用量"],
        prefer_doc_ids=[10],
    )
    assert not hit.is_na
    assert float(hit.value) == 91064.8


def test_extract_fallback_ignores_wrong_plan_metric_column() -> None:
    """规划把「每月损耗」当 metric 时，仍应回退抽到用电分析 9用量。"""
    from ekbs.retrieval.structured_query import _extract_fallback_from_chunks

    chunk = SimpleNamespace(
        chunk_id=1,
        doc_id=10,
        content=(
            "相关表头: 类别 | 项目 | 9用量（kw.h)\n"
            "类别=公共; 项目=变压器损耗; 9用量（kw.h)=91064.80"
        ),
    )
    hit = _extract_fallback_from_chunks(
        [chunk],
        entity="变压器损耗",
        period=None,
        metric="每月损耗",
        attrs_contains="变压器损耗",
        columns=["安装地点", "每月损耗"],
        prefer_doc_ids=[10],
        question="变压器损耗值2026年9月是多少",
    )
    assert not hit.is_na
    assert float(hit.value) == 91064.8


def test_renovation_plan_stated_values_use_prose_not_sum() -> None:
    """Word/方案类：散文 LLM（父块+表叶齐全）；禁止当抄表 SUM；不进旁路 structured。"""
    from ekbs.retrieval.structured_query import stated_value_extract_columns

    prose_qs = [
        "2026年中央空调节能改造，改造方案、成本、节约费用",
        "2026年中央空调节能改造的改造方案、成本和节约费用是多少",
        "示例物业中央空调IOT节能改造的预算、预计年节约电费和投资回收期分别是多少？",
        "中央空调IOT节能改造方案改造成本是多少",
    ]
    for q in prose_qs:
        assert is_document_stated_value_intent(q), q
        assert not is_numeric_calc_intent(q), q
        assert not is_structured_query_intent(q), q
    assert wants_document_prose(prose_qs[0])
    assert stated_value_extract_columns(prose_qs[2]) == [
        "改造预算",
        "预计年节约电费",
        "投资回收期",
    ]
    # 主机节约金额：不靠意图旁路，靠父块补表叶后由散文 LLM 读表
    assert not is_numeric_calc_intent("空调主机改造后预计节约多少钱")
    assert not is_structured_query_intent("空调主机改造后预计节约多少钱")
    # 年度预算分月单元格：散文读表，禁止当观测 SUM 后拒答
    budget_q = "2026年预算工程费用2月预算额度为多少"
    assert is_document_stated_value_intent(budget_q)
    assert not is_numeric_calc_intent(budget_q)
    assert not is_structured_query_intent(budget_q)
    # 真正的用量合计仍走计算
    assert is_numeric_calc_intent("2026年9月公共用电量合计")
    assert is_structured_query_intent("2026年9月公共用电量合计")
    from ekbs.retrieval.structured_query import (
        _account_subject_from_question,
        _budget_line_lookup_intent,
        _resolve_budget_line_entity,
    )

    dept_total = "2027年物业工程部预算总额"
    assert not is_document_stated_value_intent(dept_total)
    assert is_structured_query_intent(dept_total)
    assert resolve_structured_op(dept_total) == "printed_total"

    assert _account_subject_from_question(dept_total) == "工程费用"
    assert _account_subject_from_question("2027年物业工程费用 预算总额") == "工程费用"
    assert is_numeric_calc_intent("电梯总费用金额预算")
    assert is_structured_query_intent("电梯总费用金额预算")
    assert is_numeric_calc_intent("2027年电梯总预算")
    assert is_structured_query_intent("2027年电梯总预算")

    elev_q = "2027预算，工程电梯费用是多少"
    assert _resolve_budget_line_entity(elev_q) == "电梯费用"
    assert _budget_line_lookup_intent(elev_q)
    assert resolve_structured_op(elev_q) == "lookup"
    assert _account_subject_from_question("2027年电梯总预算") == "电梯费用"


def test_extract_scheme_kv_with_yuan_units() -> None:
    """序列化方案表：``改造预算=22,000 元`` 必须被计算模块抽出，不能因单位丢弃。"""
    content = (
        "表名: 表 1\n"
        "相关表头: 改造预算 | 预计年节约电费 | 投资回收期 | 计划工期\n"
        "改造预算=22,000 元; 预计年节约电费=约 40,848 元; "
        "投资回收期=约 7 个月; 计划工期=30 天\n"
    )
    chunk = SimpleNamespace(chunk_id=1, doc_id=236, content=content, chunk_type="table")
    hit = extract_from_table_chunks(
        [chunk],
        columns=["改造预算", "预计年节约电费", "投资回收期", "计划工期"],
        prefer_doc_ids=[236],
    )
    assert not hit.is_na
    assert hit.detail
    row = hit.detail[0]
    assert row.get("改造预算") == 22000
    assert row.get("预计年节约电费") == 40848
    assert row.get("投资回收期") == 7
    assert row.get("计划工期") == 30
    assert "改造预算=22000" in str(hit.surface)
    assert "预计年节约电费=40848" in str(hit.surface)


def test_extract_scheme_kv_ignores_unrelated_project_rows() -> None:
    content = (
        "改造预算=22,000 元; 预计年节约电费=约 40,848 元; 投资回收期=约 7 个月\n"
        "项目=2025 年用电量（度）; 公共风柜=464,500; 合计=1,283,960\n"
    )
    chunk = SimpleNamespace(chunk_id=1, doc_id=236, content=content, chunk_type="table")
    hit = extract_from_table_chunks(
        [chunk],
        columns=["改造预算", "预计年节约电费", "投资回收期"],
        prefer_doc_ids=[236],
    )
    assert len(hit.detail) == 1
    assert hit.detail[0].get("改造预算") == 22000
    assert "用电量" not in str(hit.surface)


def test_extract_rejects_short_column_substring_false_positive() -> None:
    """「冷却塔节约比例」不得命中宽表列「冷却塔=47,940」（用电量）。"""
    content = (
        "项目=2025 年用电量（度）; 公共风柜=464,500; 空调主机=771,520; "
        "冷却塔=47,940; 合计=1,283,960\n"
        "改造预算=22,000 元; 预计年节约电费=约 40,848 元\n"
    )
    chunk = SimpleNamespace(chunk_id=1, doc_id=236, content=content, chunk_type="table")
    bad = extract_from_table_chunks(
        [chunk], columns=["冷却塔节约比例"], prefer_doc_ids=[236]
    )
    assert bad.is_na
    ok = extract_from_table_chunks(
        [chunk], columns=["改造预算"], prefer_doc_ids=[236]
    )
    assert ok.detail[0].get("改造预算") == 22000


def test_extract_from_kv_rows_filters_public_category() -> None:
    content = (
        "表名: 用电分析\n"
        "列1=成本; 类别=公共; 项目=活动用电; 9用量（kw.h)=1343.00; 金额=1030.51; "
        "用量同比=229.17%\n"
        "列1=成本; 类别=公共; 项目=光彩照明; 9用量（kw.h)=17357.00; 金额=13318.43\n"
        "列1=成本; 类别=经营; 项目=商铺A; 9用量（kw.h)=999.00; 金额=1\n"
    )
    chunk = SimpleNamespace(chunk_id=1, doc_id=235, content=content, chunk_type="table")
    hit = extract_from_table_chunks(
        [chunk],
        entity="公共",
        period="2026-09",
        metric="用电量",
        attrs_contains="公共",
        columns=["项目", "用量"],
        prefer_doc_ids=[235],
    )
    assert not hit.is_na
    assert hit.rows_touched >= 2
    names = {str(r.get("项目")) for r in hit.detail}
    assert "活动用电" in names
    assert "光彩照明" in names
    assert "商铺A" not in names
    by_name = {str(r.get("项目")): r for r in hit.detail}
    assert by_name["活动用电"]["用量"] == 1343 or by_name["活动用电"]["用量"] == 1343.0
    # 未请求同比列
    assert all("同比" not in r for r in hit.detail)


def test_extract_respects_doc_scope() -> None:
    chunk = SimpleNamespace(
        chunk_id=2,
        doc_id=99,
        content="类别=公共; 项目=活动用电; 9用量=1",
        chunk_type="table",
    )
    hit = extract_from_table_chunks(
        [chunk],
        attrs_contains="公共",
        columns=["项目", "用量"],
        prefer_doc_ids=[235],
    )
    assert hit.is_na
    assert hit.reason == "not_found"


def test_parse_table_list_all_intent_requires_complete_list_wording() -> None:
    intent = parse_table_list_all_intent(
        "电表位置是4号楼扩容2的资产编号全部列出，不要遗漏"
    )
    assert intent is not None
    assert intent.filter_field == "电表位置"
    assert intent.filter_value == "4号楼扩容2"
    assert intent.column == "资产编号"
    assert parse_table_list_all_intent("4号楼扩容2的资产编号是多少") is None
    assert parse_table_list_all_intent("年假怎么请") is None


def test_table_list_all_exact_scope_preserves_every_matching_row() -> None:
    chunks = [
        SimpleNamespace(
            chunk_id=11,
            doc_id=7,
            content=(
                "序号=1; 电表位置=4#楼扩容2; 资产编号=A-001\n"
                "序号=2; 电表位置=24#楼扩容2; 资产编号=OTHER-999"
            ),
        ),
        SimpleNamespace(
            chunk_id=12,
            doc_id=7,
            content=(
                "序号=3; 电表位置=4号楼扩容2; 资产编号=A-002\n"
                "序号=4; 电表位置=4#楼扩容2旁墙壁; 资产编号=NEARBY-888"
            ),
        ),
    ]
    intent = parse_table_list_all_intent("电表位置是4号楼扩容2的资产编号全部列出")
    assert intent is not None
    hit = extract_from_table_chunks(
        chunks,
        attrs_field=intent.filter_field,
        attrs_exact=intent.filter_value,
        columns=[intent.column],
        prefer_doc_ids=[7],
        limit=None,
    )
    assert [row["资产编号"] for row in hit.detail] == ["A-001", "A-002"]
    assert hit.chunk_ids == (11, 12)
    assert hit.rows_touched == 2
    answer = format_table_list_all_answer(intent, hit)
    assert "共匹配 2 条" in answer
    assert answer.index("A-001") < answer.index("A-002")
    assert "OTHER-999" not in answer
    assert "NEARBY-888" not in answer


def test_table_list_all_no_match_does_not_borrow_other_values() -> None:
    chunk = SimpleNamespace(
        chunk_id=11,
        doc_id=7,
        content="电表位置=4#楼扩容2; 资产编号=A-001",
    )
    hit = extract_from_table_chunks(
        [chunk],
        attrs_field="电表位置",
        attrs_exact="3号楼扩容2",
        columns=["资产编号"],
        prefer_doc_ids=[7],
        limit=None,
    )
    assert hit.is_na
    assert hit.reason == "not_found"
    assert not hit.detail


def test_table_list_all_excludes_out_of_scope_document() -> None:
    chunks = [
        SimpleNamespace(
            chunk_id=11,
            doc_id=7,
            content="电表位置=4#楼扩容2; 资产编号=ALLOWED",
        ),
        SimpleNamespace(
            chunk_id=99,
            doc_id=99,
            content="电表位置=4#楼扩容2; 资产编号=FORBIDDEN",
        ),
    ]
    hit = extract_from_table_chunks(
        chunks,
        attrs_field="电表位置",
        attrs_exact="4号楼扩容2",
        columns=["资产编号"],
        prefer_doc_ids=[7],
        limit=None,
    )
    assert [row["资产编号"] for row in hit.detail] == ["ALLOWED"]
    assert hit.chunk_ids == (11,)
    assert hit.doc_ids == (7,)


def test_module_sum_and_diff_ratio() -> None:
    total, surface = module_sum([1.5, 2.5])
    assert total == 4.0
    assert "4" in surface
    ratio, text = module_diff(120.0, 100.0, as_ratio=True)
    assert abs(ratio - 20.0) < 1e-9
    assert text.endswith("%")
