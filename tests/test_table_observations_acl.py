"""观测表双写 + structured_query ACL / B–E 验收。"""

from __future__ import annotations

import pytest

from ekbs.ingest.chunker import TableInput, _table_leaf_blocks
from ekbs.ingest.table_observations import (
    build_observations_for_table,
    build_observations_with_type,
    delete_observations_for_doc,
    write_observations_for_tables,
)
from ekbs.ingest.table_serialize import serialize_information_blocks, serialize_table_body
from ekbs.permission.context import PermContext
from ekbs.retrieval.structured_query import (
    count_observations,
    is_structured_query_intent,
    try_structured_query,
)

pytestmark = pytest.mark.legacy_structured


def _perm(*, shards: tuple[str, ...]) -> PermContext:
    return PermContext(
        user_id=1,
        dingtalk_userid="u1",
        clearance=2,
        dept_chain=("d1",),
        visible_shard_ids=shards,
        visible_kb_ids=(1,),
        policy_version=1,
    )


def _month_table_html() -> str:
    return (
        "<table>"
        "<tr><th>铺号</th><th>用户名</th><th>年度</th>"
        "<th>1月</th><th>2月</th><th>3月</th><th>4月</th><th>5月</th><th>6月</th></tr>"
        "<tr><td>A-1</td><td>甲商户</td><td>2026年</td>"
        "<td>10</td><td>20</td><td>30</td><td>40</td><td>50</td><td>60</td></tr>"
        "<tr><td>B-2</td><td>乙商户</td><td>2026年</td>"
        "<td>11</td><td>21</td><td>31</td><td>41</td><td>51</td><td>61</td></tr>"
        "</table>"
    )


def _html(matrix: list[list[str]]) -> str:
    parts = ["<table>"]
    for i, row in enumerate(matrix):
        tag = "th" if i == 0 else "td"
        parts.append("<tr>" + "".join(f"<{tag}>{c}</{tag}>" for c in row) + "</tr>")
    parts.append("</table>")
    return "".join(parts)


def test_type_a_builds_tidy_observations() -> None:
    rows = [
        ["铺号", "用户名", "年度", "1月", "2月", "3月", "4月", "5月", "6月"],
        ["A-1", "甲商户", "2026年", "10", "20", "30", "40", "50", "60"],
        ["B-2", "乙商户", "2026年", "11", "21", "31", "41", "51", "61"],
    ]
    obs = build_observations_for_table(caption="大户用电", rows=rows, table_id="t1")
    assert obs
    assert all(o.table_type == "A" for o in obs)
    assert len(obs) == 2 * 6
    hit = next(o for o in obs if o.entity_label == "乙商户" and o.period == "2026-06")
    assert hit.value == 61.0
    assert hit.metric == "用电量"


def test_unknown_writes_no_observations() -> None:
    rows = [["项目", "说明"], ["电话", "123"]]
    assert build_observations_for_table(caption="备注", rows=rows) == []


def test_invisible_shard_structured_path_empty(db) -> None:
    """不可见 shard → count=0；无可见分片 structured 拒答。"""
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('obs-acl', '观测ACL', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '用电', 'a.xlsx', 2, '[]', 'published', 'x', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.commit()

        tables = [
            TableInput(body=_month_table_html(), caption="大户用电监视", table_id="1")
        ]
        written = write_observations_for_tables(
            conn, doc_id=doc_id, shard_id="kb_all_L2", tables=tables
        )
        conn.commit()
        assert written > 0

        visible = _perm(shards=("kb_all_L2",))
        invisible = _perm(shards=("kb_hr_L2",))
        empty = _perm(shards=())

        assert count_observations(conn, perm=visible, doc_id=doc_id) == written
        assert count_observations(conn, perm=invisible, doc_id=doc_id) == 0
        assert count_observations(conn, perm=empty, doc_id=doc_id) == 0

        denied = try_structured_query(conn, "一共多少", empty)
        assert denied is not None
        assert denied.reason == "no_visible_shard"

        # 越权分片不得读到观测（COUNT 意图 → 0）
        sneak = try_structured_query(conn, "有多少条记录", invisible)
        assert sneak is not None
        assert sneak.op == "count"
        assert sneak.value == 0

        delete_observations_for_doc(conn, doc_id)
        conn.commit()
        assert count_observations(conn, perm=visible, doc_id=doc_id) == 0


def test_structured_intent_detection() -> None:
    assert is_structured_query_intent("某户某月电费合计多少")
    assert is_structured_query_intent("有多少条欠费记录")
    assert is_structured_query_intent("营业成本同比多少")
    assert is_structured_query_intent("电费平均多少")
    assert not is_structured_query_intent("9月谁用电更高")
    assert not is_structured_query_intent("制度里怎么规定年假")


def test_month_series_chunks_still_exist_alongside_observations() -> None:
    rows = [
        ["铺号", "用户名", "年度", "1月", "2月", "3月", "4月", "5月", "6月"],
        ["A-1", "甲商户", "2026年", "10", "20", "30", "40", "50", "60"],
    ]
    leaves = serialize_information_blocks(caption="大户用电", rows=rows, row_chunks=True)
    tidy = [b for b in leaves if "月份=" in b and "排名类型=" not in b]
    obs = build_observations_for_table(caption="大户用电", rows=rows)
    assert len(obs) == 6, "观测表仍一格一观测"
    assert tidy and len(tidy) < 6, "向量叶子按预算打包，少于观测数"
    joined = "\n".join(tidy)
    for month in range(1, 7):
        assert f"月份={month}" in joined


def test_fee_detail_sum_and_count(db) -> None:
    body = _html(
        [
            ["户号", "月份", "费用项", "金额"],
            ["H001", "2026-09", "电费", "100"],
            ["H001", "2026-09", "服务费", "50"],
            ["H002", "2026-09", "电费", "80"],
        ]
    )

    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('fee-b', '收费', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '收费明细', 'fee.xlsx', 2, '[]', 'published', 'y', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_all_L2",
            tables=[TableInput(body=body, caption="收费明细", table_id="1")],
        )
        conn.commit()
        perm = _perm(shards=("kb_all_L2",))
        summ = try_structured_query(conn, "户号H001 9月合计多少", perm)
        assert summ is not None and not summ.is_na
        assert float(summ.value) == 150.0
        # 费项等值过滤：只加电费
        elec = try_structured_query(conn, "户号H001 9月电费合计多少", perm)
        assert elec is not None and not elec.is_na
        assert float(elec.value) == 100.0
        assert elec.metric == "电费"
        cnt = try_structured_query(conn, "有多少条欠费记录", perm)
        assert cnt is not None and cnt.op == "count"
        assert int(cnt.value) == 3
        avg = try_structured_query(conn, "电费平均多少", perm)
        assert avg is not None and avg.op == "avg"
        assert float(avg.value) == 90.0  # (100+80)/2
        # ACL：不可见分片不得读到 B 观测
        denied = try_structured_query(conn, "户号H001 9月合计多少", _perm(shards=()))
        assert denied is not None and denied.reason == "no_visible_shard"


def test_budget_summary_observations_use_detail_project_col() -> None:
    body = _html(
        [
            ["项目类型", "项目类型", "2027年预算（商管稿）", "目标责任书"],
            ["二、运营成本", "工程费用", "2,049,450", "2,021,928.12"],
        ]
    )
    ttype, obs = build_observations_with_type(
        caption="目标责任书附件", body=body, table_id="1"
    )
    assert ttype == "C"
    eng = [o for o in obs if o.entity_label == "工程费用"]
    assert len(eng) == 2
    by_period = {o.period: o.value for o in eng}
    assert by_period["2027年预算（商管稿）"] == 2049450.0
    assert by_period["目标责任书"] == 2021928.12
    # 双项目列：分节进 attrs（ffill 后明细行仍带章节）
    assert any('"section": "二、运营成本"' in (o.attrs_json or "") for o in eng)


def test_budget_template_observations_use_item_detail_as_entity() -> None:
    """多级「项目/项目/项目明细」：entity 用项目明细，分节+中类进 attrs。"""
    rows = [
        [
            "项目（收入成本均含税）",
            "项目（收入成本均含税）/项目",
            "项目（收入成本均含税）/取数账套",
            "项目（收入成本均含税）/取数科目",
            "项目（收入成本均含税）/项目明细",
            "2027年度计划金额",
            "2026年度计划金额",
        ],
        [
            "六、工程费用",
            "1、电梯费用",
            "1204",
            "销售费用-维修费-电梯维保费",
            "电梯维保费（127部）",
            "457,200",
            "450,000",
        ],
        [
            "六、工程费用",
            "2、工程维护及日常维修材料费",
            "1204",
            "销售费用-其他设备维修费",
            "避雷系统维护",
            "7,000",
            "7,000",
        ],
    ]
    ttype, obs = build_observations_with_type(
        caption="预算模板", rows=rows, header_row_count=1, table_id="2"
    )
    assert ttype == "C"
    plan = [o for o in obs if o.period == "2027年度计划金额"]
    assert {o.entity_key for o in plan} == {"电梯维保费（127部）", "避雷系统维护"}
    elev = next(o for o in plan if o.entity_key == "电梯维保费（127部）")
    assert elev.value == 457200.0
    assert '"section": "六、工程费用"' in elev.attrs_json
    assert '"category": "1、电梯费用"' in elev.attrs_json
    assert '"项目明细": "电梯维保费（127部）"' in elev.attrs_json


def test_budget_section_total_not_polluted_by_prior_subtotal_ffill() -> None:
    """上一行「小计」不得 ffill 进「工程费用合计」的项目明细。"""
    rows = [
        [
            "项目（收入成本均含税）",
            "项目（收入成本均含税）/项目",
            "项目（收入成本均含税）/项目明细",
            "2027年度计划金额",
        ],
        ["六、工程费用", "7、低值易耗品", "维修工具", "0"],
        ["六、工程费用", "7、低值易耗品", "小计", "0"],
        # 项目明细空：旧逻辑会吃到上一行「小计」→ entity=小计/subtotal
        ["六、工程费用", "工程费用合计", "", "2,068,450"],
    ]
    ttype, obs = build_observations_with_type(
        caption="预算模板", rows=rows, header_row_count=1, table_id="2"
    )
    assert ttype == "C"
    plan = [o for o in obs if o.period == "2027年度计划金额"]
    total = next(o for o in plan if "工程费用合计" in (o.entity_key or ""))
    assert total.entity_key == "工程费用合计"
    assert total.line_role == "total"
    assert total.value == 2068450.0
    assert all(o.entity_key != "小计" or o.value != 2068450.0 for o in plan)


def test_energy_usage_明细_not_budget_fee_list() -> None:
    """「用电量明细」不得当预算费项清单（否则 period 收成裸年，打到同比列）。"""
    from ekbs.ingest.table_observations import _PERIOD_HEADER_RE
    from ekbs.retrieval.structured_query import (
        _budget_fee_list_intent,
        resolve_structured_op,
    )

    q = "2026年10月能耗分析，用电量明细"
    assert not _budget_fee_list_intent(q)
    assert resolve_structured_op(q) == "extract"
    assert _PERIOD_HEADER_RE.search("10用量（kw.h)")
    assert resolve_structured_op("2026年10月总用电量") == "lookup"


def test_budget_fee_list_extract_returns_named_items(db) -> None:
    """「工程费项清单」→ 带费项名的多行 extract，不是裸数字串。"""
    from ekbs.retrieval.structured_query import (
        is_structured_query_intent,
        resolve_structured_op,
        try_structured_query,
    )

    q = "2027年预算，工程费项清单"
    assert is_structured_query_intent(q)
    assert resolve_structured_op(q) == "extract"

    rows = [
        [
            "项目（收入成本均含税）",
            "项目（收入成本均含税）/项目",
            "项目（收入成本均含税）/项目明细",
            "2027年度计划金额",
        ],
        ["六、工程费用", "1、电梯费用", "电梯维保费（127部）", "457,200"],
        ["六、工程费用", "1、电梯费用", "电梯年检费（127部）", "106,850"],
        ["六、工程费用", "2、工程维护及日常维修材料费", "避雷系统维护", "7,000"],
    ]
    body = _html(rows)
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('bud-list', '个人', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '2027年度预算', 'budget.xlsx', 2, '[]', 'published', 'zl', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        from ekbs.ingest.table_observations import (
            build_observations_with_type,
            write_observations,
        )

        _tt, obs = build_observations_with_type(
            caption="预算模板", body=body, table_id="2"
        )
        write_observations(
            conn, doc_id=doc_id, shard_id="kb_list_L2", observations=obs
        )
        hit = try_structured_query(
            conn, q, _perm(shards=("kb_list_L2",)), prefer_doc_ids=[doc_id]
        )
        assert hit is not None and hit.op == "extract"
        assert hit.value == 3
        assert "电梯维保费（127部）" in hit.surface
        assert "457,200" in hit.surface
        assert "避雷系统维护" in hit.surface
        # 禁止旧口径：只有数字没有费项名
        assert not hit.surface.replace("；", "").replace("=", "").replace("，", "").replace(".", "").replace(",", "").isdigit()


def test_budget_fee_list_keeps_year_plan_only_and_allows_single_item(db) -> None:
    """计划金额优先去重，但不丢只在「年计划」出现的费项；滤 0 后剩 1 条仍可答。"""
    from ekbs.ingest.table_observations import TableObservation, write_observations
    from ekbs.retrieval.structured_query import try_structured_query

    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('bud-one', '个人', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '2027预算', 'b.xlsx', 2, '[]', 'published', 'z2', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        attrs = (
            '{"caption":"模板","section":"六、工程费用",'
            '"category":"1、电梯费用","项目明细":"%s"}'
        )
        obs = [
            TableObservation(
                table_id="1",
                table_type="C",
                entity_key="电梯维保费（127部）",
                entity_label="电梯维保费（127部）",
                period="2027年度计划金额",
                metric="电梯维保费（127部）",
                value=457200.0,
                value_surface="457,200",
                line_role="normal",
                attrs_json=attrs % "电梯维保费（127部）",
                source_row=0,
            ),
            # 双表部数写法不同：应被 stem 去重，保留计划金额的 127
            TableObservation(
                table_id="1",
                table_type="C",
                entity_key="电梯维保费（125部）",
                entity_label="电梯维保费（125部）",
                period="2027年计划",
                metric="电梯维保费（125部）",
                value=457200.0,
                value_surface="457200",
                line_role="normal",
                attrs_json=attrs % "电梯维保费（125部）",
                source_row=1,
            ),
            # 只在「年计划」出现：不得因有计划金额行而被整表丢掉
            TableObservation(
                table_id="1",
                table_type="C",
                entity_key="专项检修",
                entity_label="专项检修",
                period="2027年计划",
                metric="专项检修",
                value=8800.0,
                value_surface="8,800",
                line_role="normal",
                attrs_json=(
                    '{"caption":"模板","section":"六、工程费用",'
                    '"category":"2、工程维护及日常维修材料费","项目明细":"专项检修"}'
                ),
                source_row=2,
            ),
            TableObservation(
                table_id="1",
                table_type="C",
                entity_key="手套（双）",
                entity_label="手套（双）",
                period="2027年度计划金额",
                metric="手套（双）",
                value=0.0,
                value_surface="0",
                line_role="normal",
                attrs_json=(
                    '{"caption":"模板","section":"六、工程费用",'
                    '"category":"7、低值易耗品","项目明细":"手套（双）"}'
                ),
                source_row=3,
            ),
        ]
        write_observations(conn, doc_id=doc_id, shard_id="kb_one_L2", observations=obs)
        hit = try_structured_query(
            conn,
            "2027年预算，工程费项清单",
            _perm(shards=("kb_one_L2",)),
            prefer_doc_ids=[doc_id],
        )
        assert hit is not None and hit.op == "extract"
        names = [d["项目"] for d in (hit.detail or [])]
        assert names.count("电梯维保费（127部）") == 1
        assert "专项检修" in names
        assert "手套（双）" not in names
        assert hit.value == 2

        # 滤 0 后只剩 1 条非零：仍应返回 extract，不得 None
        conn.execute("DELETE FROM ekbs_table_observation WHERE doc_id=?", (doc_id,))
        write_observations(
            conn,
            doc_id=doc_id,
            shard_id="kb_one_L2",
            observations=[
                TableObservation(
                    table_id="1",
                    table_type="C",
                    entity_key="专项检修",
                    entity_label="专项检修",
                    period="2027年度计划金额",
                    metric="专项检修",
                    value=8800.0,
                    value_surface="8,800",
                    line_role="normal",
                    attrs_json=(
                        '{"caption":"模板","section":"六、工程费用",'
                        '"category":"2、工程维护","项目明细":"专项检修"}'
                    ),
                    source_row=0,
                ),
                TableObservation(
                    table_id="1",
                    table_type="C",
                    entity_key="手套（双）",
                    entity_label="手套（双）",
                    period="2027年度计划金额",
                    metric="手套（双）",
                    value=0.0,
                    value_surface="0",
                    line_role="normal",
                    attrs_json=(
                        '{"caption":"模板","section":"六、工程费用",'
                        '"category":"7、低值易耗品","项目明细":"手套（双）"}'
                    ),
                    source_row=1,
                ),
            ],
        )
        one = try_structured_query(
            conn,
            "2027年预算，工程费项清单",
            _perm(shards=("kb_one_L2",)),
            prefer_doc_ids=[doc_id],
        )
        assert one is not None and one.op == "extract"
        assert one.value == 1
        assert "专项检修" in one.surface


def test_financial_observations_use_flattened_year_quarter_periods() -> None:
    """P1：多级表头拍平成 ``2025年_Q1`` 后，观测 period 用列名原样。"""
    rows = [
        ["科目", "2025年", "2025年"],
        ["科目", "Q1", "Q2"],
        ["六、工程费用", "10", "20"],
        ["", "30", "40"],  # ffill 后科目应补齐
    ]
    ttype, obs = build_observations_with_type(
        caption="2025年预算", rows=rows, header_row_count=2, table_id="1"
    )
    assert ttype == "C"
    periods = {o.period for o in obs}
    assert "2025年_Q1" in periods
    assert "2025年_Q2" in periods
    # 两行数据、科目列 ffill 后都挂在「六、工程费用」
    assert {o.entity_label for o in obs} == {"六、工程费用"}
    q1_vals = sorted(o.value for o in obs if o.period == "2025年_Q1")
    q2_vals = sorted(o.value for o in obs if o.period == "2025年_Q2")
    assert q1_vals == [10.0, 30.0]
    assert q2_vals == [20.0, 40.0]


def test_period_scoring_uses_question_tokens_not_hardcoded_shangguan() -> None:
    """P1：period 消歧按问句词元打分；偏好列表不再硬编码「商管稿」。"""
    from ekbs.retrieval.structured_query import (
        _period_preference_from_question,
        _score_period_for_question,
    )

    prefs = _period_preference_from_question("2027年物业工程部预算总额为多少")
    assert "商管稿" not in prefs
    assert "2027" in prefs
    assert "预算" in prefs

    # 候选里谁含年份+预算谁赢——碰巧是商管稿列名，但是打分结果，不是写死优先
    a = "2027年预算（商管稿）"
    b = "目标责任书"
    assert _score_period_for_question(a, "2027年预算总额") < _score_period_for_question(
        b, "2027年预算总额"
    )
    # 问句点名责任书 → 责任书列更好
    assert _score_period_for_question(
        b, "2027目标责任书工程费用"
    ) < _score_period_for_question(a, "2027目标责任书工程费用")
    # 另一文档只有「计划金额」时，问 2027 预算应对上计划金额而非依赖商管稿词
    plan = "2027年度计划金额"
    assert _score_period_for_question(
        plan, "2027年预算是多少"
    ) < _score_period_for_question(b, "2027年预算是多少")


def test_budget_engineering_dept_total_uses_printed_total(db) -> None:
    """「物业工程部预算总额」→ 表内工程费用商管稿格，禁止 SUM 分月明细。"""
    body = _html(
        [
            ["项目类型", "项目类型", "2027年预算（商管稿）", "目标责任书"],
            ["二、运营成本", "工程费用", "2,049,450", "2,021,928.12"],
        ]
    )
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('bud-p86', '个人', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '2027年度预算', 'budget.xlsx', 2, '[]', 'published', 'z', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_p86_L2",
            tables=[TableInput(body=body, caption="目标责任书附件", table_id="1")],
        )
        conn.commit()
        hit = try_structured_query(
            conn,
            "2027年物业工程部预算总额为多少",
            _perm(shards=("kb_p86_L2",)),
            prefer_doc_ids=[doc_id],
            require_prefer_docs=True,
        )
        assert hit is not None
        assert hit.op == "printed_total"
        assert float(hit.value) == 2_049_450.0
        assert "商管稿" in (hit.period or "")


def test_budget_elevator_engineering_lookup(db) -> None:
    """工程口电梯：lookup 抄观测行，勿 SUM 多店明细。"""
    body = _html(
        [
            ["项目类型", "项目类型", "2027年预算（商管稿）", "目标责任书"],
            ["六、工程费用", "电梯费用", "704,050", "700,000"],
        ]
    )
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('bud-elev', '个人', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '2027年度预算', 'budget.xlsx', 2, '[]', 'published', 'z', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_p86_L2",
            tables=[TableInput(body=body, caption="目标责任书附件", table_id="1")],
        )
        conn.commit()
        hit = try_structured_query(
            conn,
            "2027预算，工程电梯费用是多少",
            _perm(shards=("kb_p86_L2",)),
            prefer_doc_ids=[doc_id],
            require_prefer_docs=True,
        )
        assert hit is not None
        assert hit.op == "lookup"
        assert float(hit.value) == 704_050.0


def test_financial_printed_total_and_yoy_na(db) -> None:
    """印刷合计优先于明细重算；无同比列严禁用本期/上期推算。"""
    body = _html(
        [
            ["科目", "本期金额", "本年累计", "上期金额"],
            # 明细与印刷合计刻意不一致：若误 SUM 明细会得到 80，正确应抄 100
            ["营业成本", "80", "800", "70"],
            ["管理费用", "50", "500", "40"],
            ["营业成本合计", "100", "1000", "90"],
        ]
    )
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('fin-c', '财报', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '利润表', 'pl.xlsx', 2, '[]', 'published', 'z', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_all_L2",
            tables=[TableInput(body=body, caption="利润表", table_id="1")],
        )
        conn.commit()
        roles = {
            r["line_role"]
            for r in conn.execute(
                "SELECT DISTINCT line_role FROM ekbs_table_observation "
                "WHERE doc_id = ? AND table_type = 'C'",
                (doc_id,),
            )
        }
        assert "total" in roles and "normal" in roles

        total = try_structured_query(
            conn, "营业成本合计是多少", _perm(shards=("kb_all_L2",))
        )
        assert total is not None
        assert total.op == "printed_total"
        assert float(total.value) == 100.0  # 本期印刷合计，不是明细 80
        assert "营业成本合计" in (total.entity_key or total.metric)

        ytd = try_structured_query(
            conn, "营业成本本年累计合计是多少", _perm(shards=("kb_all_L2",))
        )
        assert ytd is not None and ytd.op == "printed_total"
        assert float(ytd.value) == 1000.0
        assert "本年累计" in (ytd.period or "")

        # 有本期/上期但无同比列 → N/A，不得算出 (100-90)/90
        yoy = try_structured_query(
            conn, "营业成本同比多少", _perm(shards=("kb_all_L2",))
        )
        assert yoy is not None
        assert yoy.op == "yoy_na"
        assert yoy.is_na
        assert yoy.reason == "yoy_column_missing"


def test_financial_copies_printed_yoy_column_when_present(db) -> None:
    body = _html(
        [
            ["项目", "本期金额", "同比"],
            ["营业收入", "200", "0.12"],
            ["营业收入合计", "200", "0.12"],
        ]
    )
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('fin-yoy', '财报', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '利润表', 'pl2.xlsx', 2, '[]', 'published', 'y', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_all_L2",
            tables=[TableInput(body=body, caption="利润表", table_id="2")],
        )
        conn.commit()
        hit = try_structured_query(
            conn, "营业收入同比多少", _perm(shards=("kb_all_L2",))
        )
        assert hit is not None
        assert not hit.is_na
        assert float(hit.value) == 0.12
        assert hit.extras.get("yoy_copied") is True


def test_ledger_lookup_and_filter(db) -> None:
    body = _html(
        [
            ["合同号", "乙方", "状态"],
            ["HT-001", "甲公司", "在用"],
            ["HT-002", "乙公司", "停用"],
            ["HT-003", "丙公司", "在用"],
        ]
    )
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('led-d', '台账', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '合同台账', 'led.xlsx', 2, '[]', 'published', 'w', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_all_L2",
            tables=[TableInput(body=body, caption="合同台账", table_id="1")],
        )
        conn.commit()
        look = try_structured_query(
            conn, "合同 HT-001 的乙方是谁", _perm(shards=("kb_all_L2",))
        )
        assert look is not None
        assert look.value == "甲公司"
        filt = try_structured_query(
            conn, "状态=在用 有哪些", _perm(shards=("kb_all_L2",))
        )
        assert filt is not None
        assert int(filt.value) == 2
        assert "HT-001" in (filt.surface or "") and "HT-003" in (filt.surface or "")
        assert "HT-002" not in (filt.surface or "")


def test_ledger_asset_lookup_from_docx_style_table(db) -> None:
    """docx/pdf 抽出的 HTML 表同样可写观测并查找（不限 xlsx）。"""
    body = _html(
        [
            ["资产编号", "资产名称", "位置", "状态"],
            ["AS-9", "冷水机组", "地下室", "在用"],
            ["AS-10", "水泵", "机房", "停用"],
        ]
    )
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('led-asset', '台账', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        # source_path 伪装成 Word：双写逻辑不应再按后缀拒绝
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '设备台账', 'var/raw/gongkai/设备台账.docx', 2, '[]', "
            "'published', 'wa', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        n = write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_all_L2",
            tables=[TableInput(body=body, caption="设备台账", table_id="t1")],
            source_path="var/raw/gongkai/设备台账.docx",
        )
        assert n >= 2
        conn.commit()
        hit = try_structured_query(
            conn, "资产编号 AS-9 的位置是什么", _perm(shards=("kb_all_L2",))
        )
        assert hit is not None
        assert hit.value == "地下室"


def test_wide_bill_observations_melt() -> None:
    rows = [
        [
            "序号",
            "水卡号",
            "用途",
            "上月起度/2024-01-01",
            "本月止度/2024-01-01",
            "用量/2024-01-01",
            "金额/2024-01-01",
            "上月起度/2024-02-01",
            "本月止度/2024-02-01",
            "用量/2024-02-01",
            "金额/2024-02-01",
        ],
        ["1", "30005", "绿化", "100", "110", "10", "30", "110", "125", "15", "45"],
    ]
    ttype, obs = build_observations_with_type(
        caption="水费账单", body=_html(rows), table_id="1"
    )
    assert ttype == "E"
    # 每月金额+用量 → 至少 4 条
    assert len(obs) >= 4
    assert all(o.entity_key == "30005" for o in obs)
    jan = [o for o in obs if o.period == "2024-01"]
    feb = [o for o in obs if o.period == "2024-02"]
    assert any(o.metric == "金额" and o.value == 30.0 for o in jan)
    assert any(o.metric == "用量" and o.value == 10.0 for o in jan)
    assert any(o.metric == "金额" and o.value == 45.0 for o in feb)


def test_wide_bill_structured_amount_by_card_and_month(db) -> None:
    """验收：某水卡某月金额走观测表，不串到其它指标组。"""
    rows = [
        [
            "序号",
            "水卡号",
            "用途",
            "上月起度/2024-01-01",
            "本月止度/2024-01-01",
            "用量/2024-01-01",
            "金额/2024-01-01",
            "上月起度/2024-02-01",
            "本月止度/2024-02-01",
            "用量/2024-02-01",
            "金额/2024-02-01",
        ],
        ["1", "30005", "绿化", "100", "110", "10", "30", "110", "125", "15", "45"],
        ["2", "30006", "消防", "0", "20", "20", "60", "20", "50", "30", "90"],
    ]
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('bill-e', '账单', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '水费账单', 'water.xlsx', 2, '[]', 'published', 'e1', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_all_L2",
            tables=[
                TableInput(body=_html(rows), caption="水费账单", table_id="w1")
            ],
        )
        conn.commit()
        perm = _perm(shards=("kb_all_L2",))
        jan_amt = try_structured_query(
            conn, "水卡号30005 2024年1月金额是多少", perm
        )
        assert jan_amt is not None and not jan_amt.is_na
        assert float(jan_amt.value) == 30.0
        feb_usage = try_structured_query(
            conn, "水卡 30005 2月用量多少", perm
        )
        assert feb_usage is not None and not feb_usage.is_na
        assert float(feb_usage.value) == 15.0
        # 合计两月金额，不串用量
        total = try_structured_query(
            conn, "水卡号30005 金额合计多少", perm
        )
        assert total is not None and float(total.value) == 75.0
        other = try_structured_query(
            conn, "水卡号30006 2024年1月金额多少", perm
        )
        assert other is not None and float(other.value) == 60.0


def test_wide_bill_lookup_by_usage_label(db) -> None:
    """「1期绿化总水」在 attrs.用途，entity_key 是水卡号 —— 按用途仍应命中当月金额。"""
    from ekbs.retrieval.structured_query import execute_structured_plan

    rows = [
        [
            "序号",
            "水卡号",
            "用途",
            "上月起度/2026-08-01",
            "本月止度/2026-08-01",
            "用量/2026-08-01",
            "金额/2026-08-01",
            "上月起度/2026-09-01",
            "本月止度/2026-09-01",
            "用量/2026-09-01",
            "金额/2026-09-01",
        ],
        [
            "2",
            "30005020066",
            "1期绿化总水",
            "50",
            "100",
            "50",
            "200",
            "100",
            "1137",
            "1037",
            "4718.35",
        ],
        [
            "3",
            "30005020081",
            "1期消防用水",
            "0",
            "100",
            "100",
            "400",
            "100",
            "264",
            "164",
            "746.20",
        ],
    ]
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('bill-usage', '账单用途', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '水费账单', 'water-usage.xlsx', 2, '[]', 'published', 'u1', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_all_L2",
            tables=[
                TableInput(body=_html(rows), caption="水费账单", table_id="wu1")
            ],
        )
        conn.commit()
        perm = _perm(shards=("kb_all_L2",))
        hit = execute_structured_plan(
            conn,
            perm,
            op="extract",
            entity="1期绿化总水",
            period="2026-09",
            metric="水费",
            question="2026年9月1期绿化水费是多少",
        )
        assert hit is not None and not hit.is_na, hit
        assert float(hit.value) == 4718.35
        # 问句实体抽成「1期绿化」（无「总水」）也应命中用途
        by_q = try_structured_query(
            conn, "2026年9月1期绿化水费是多少", perm
        )
        assert by_q is not None and not by_q.is_na, by_q
        assert float(by_q.value) == 4718.35


def test_month_range_bare_entity_electricity_sum(db) -> None:
    """钉钉错答回归：「嘛嘛公寓2026年1-9月用电量合计」不得把「1-9月」吃成仅 9 月、
    也不得缺实体/指标时扫整库；应按 label + 用电量 + 月区间 SUM。"""
    from ekbs.retrieval.structured_query import (
        _entity_from_question,
        _metric_from_question,
        _period_from_question,
        is_structured_query_intent,
    )

    assert _period_from_question("嘛嘛公寓2026年1-9月的用电量合计") == "2026-01..2026-09"
    assert _period_from_question("2026年1—9月用电量") == "2026-01..2026-09"
    assert _entity_from_question("嘛嘛公寓2026年1-9月的用电量合计") == "嘛嘛公寓"
    assert _metric_from_question("嘛嘛公寓2026年1-9月的用电量合计") == "用电量"
    assert is_structured_query_intent("三期嘛嘛公寓2026年1—9月累计用电量是多少")

    rows = [
        ["铺号", "用户名", "年度", "1月", "2月", "3月", "4月", "5月", "6月", "9月", "10月"],
        ["M1", "嘛嘛公寓", "2026年", "100", "200", "0", "0", "0", "0", "300", "999"],
        ["M2", "嘛嘛公寓", "2026年", "10", "20", "0", "0", "0", "0", "30", "99"],
        ["X1", "其它公寓", "2026年", "1000", "1000", "1000", "1000", "1000", "1000", "1000", "1000"],
    ]
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('mama-a', '能耗', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '能耗分析', 'e.xlsx', 2, '[]', 'published', 'mama1', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_all_L2",
            tables=[
                TableInput(body=_html(rows), caption="大户用电监视", table_id="a1")
            ],
        )
        conn.commit()
        perm = _perm(shards=("kb_all_L2",))
        # 裸合计无实体无指标 → underspecified，禁止扫库
        bare = try_structured_query(conn, "合计多少", perm)
        assert bare is not None and bare.reason == "underspecified"
        hit = try_structured_query(
            conn, "嘛嘛公寓2026年1-9月的用电量合计", perm
        )
        assert hit is not None and not hit.is_na
        # 1–9 月两表（含中间 0）：100+200+300 + 10+20+30 = 660；不得含 10 月 999/99
        assert float(hit.value) == 660.0
        assert hit.metric == "用电量"
        assert hit.entity_key == "嘛嘛公寓"
        assert hit.period == "2026-01..2026-09"
        assert hit.rows_touched == 14  # 两表 × (1–6 月 + 9 月)


def test_month_only_electricity_pins_to_latest_year_not_cross_year_sum(db) -> None:
    """「三期嘛嘛公寓2月用电量是多少」无年份时，不得把多年 2 月 SUM 成假合计。

    大户监视已有单月现成数；跨年相加（如 59744+48948+29905）是错答案。
    """
    rows = [
        ["铺号", "用户名", "年度", "1月", "2月", "3月", "4月", "5月", "6月"],
        ["三期3幢表号SG-1", "嘛嘛公寓", "2024年", "1", "59744", "3", "4", "5", "6"],
        ["三期3幢表号SG-1", "嘛嘛公寓", "2025年", "1", "48948", "3", "4", "5", "6"],
        ["三期3幢表号SG-1", "嘛嘛公寓", "2026年", "1", "29905", "3", "4", "5", "6"],
        ["四期总表X", "嘛嘛公寓", "2026年", "1", "23586", "3", "4", "5", "6"],
    ]
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('mama-feb', '能耗', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '大户用电', 'f.xlsx', 2, '[]', 'published', 'feb1', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        write_observations_for_tables(
            conn,
            doc_id=doc_id,
            shard_id="kb_all_L2",
            tables=[
                TableInput(body=_html(rows), caption="大户用电监视", table_id="a1")
            ],
        )
        conn.commit()
        perm = _perm(shards=("kb_all_L2",))
        hit = try_structured_query(conn, "三期嘛嘛公寓2月用电量是多少", perm)
        assert hit is not None and not hit.is_na
        assert float(hit.value) == 29905.0
        assert hit.period == "2026-02"
        assert hit.rows_touched == 1
        assert (hit.extras or {}).get("period_pinned_from") == "02"


def test_meter_reading_price_classifies_electric_and_sums_by_bearer() -> None:
    """户内抄表明细：按名取列；单价 <1.5 判电（总表无「电表」二字也不得漏）；
    「0.04,0.77」双价可解析；退铺→0；按费用承担对象聚合。"""
    from ekbs.ingest.table_observations import (
        _classify_utility_kind,
        _parse_price_cells,
        _parse_usage_cell,
        _period_from_meter_date,
        build_observations_with_type,
    )

    assert _parse_usage_cell("退铺") == 0.0
    assert _parse_price_cells("0.04,0.77") == [0.04, 0.77]
    assert _classify_utility_kind("SG-0601184986（嘛嘛公寓总表）", [0.54]) == "electric"
    assert _classify_utility_kind("205086056024空调", [0.77]) == "electric"
    assert _classify_utility_kind("绿化用水", [4.55]) == "water"
    assert _period_from_meter_date("2026-10-01") == "2026-09"

    headers = [
        "项目名称",
        "资源编号",
        "费用承担对象",
        "表计编号",
        "表计名称",
        "抄表日期",
        "起数",
        "止数",
        "旧表用量",
        "倍率",
        "损耗",
        "合计用量",
        "单价（元）",
        "金额（元）",
        "抄表来源",
        "操作人",
        "操作时间",
    ]
    rows = [
        headers,
        # 总表：表名无「电表」，靠单价 0.54 判电
        [
            "示例物业",
            "x",
            "某市嘛嘛公寓管理有限公司",
            "SG-1",
            "SG-0601184986（嘛嘛公寓总表）",
            "2026-10-01",
            "0",
            "0",
            "",
            "1",
            "",
            "58678",
            "0.54",
            "100",
            "",
            "a",
            "t",
        ],
        [
            "示例物业",
            "x",
            "某市嘛嘛公寓管理有限公司",
            "SG-2",
            "1300012750455总表",
            "2026-10-01",
            "0",
            "0",
            "",
            "1",
            "",
            "26070",
            "0.54",
            "50",
            "",
            "a",
            "t",
        ],
        # 水：单价 4.55 不得进用电量
        [
            "示例物业",
            "x",
            "某市嘛嘛公寓管理有限公司",
            "W-1",
            "公区水表",
            "2026-10-01",
            "0",
            "0",
            "",
            "1",
            "",
            "999",
            "4.55",
            "10",
            "",
            "a",
            "t",
        ],
        # 双价电
        [
            "示例物业",
            "x",
            "某市全宜酒店管理有限公司",
            "E-1",
            "原表6000014换新",
            "2026-10-01",
            "0",
            "0",
            "",
            "1",
            "",
            "17660",
            "0.04,0.77",
            "1",
            "",
            "a",
            "t",
        ],
        # 退铺
        [
            "示例物业",
            "x",
            "某市全宜酒店管理有限公司",
            "E-2",
            "电表",
            "2026-10-01",
            "0",
            "0",
            "",
            "1",
            "",
            "退铺",
            "0.84",
            "0",
            "",
            "a",
            "t",
        ],
    ]
    ttype, obs = build_observations_with_type(
        caption="模板", rows=rows, table_id="m1", header_row_count=1
    )
    assert ttype == "B"
    elec = [o for o in obs if o.metric == "用电量"]
    assert sum(o.value or 0 for o in elec if "嘛嘛" in o.entity_label) == 84748.0
    assert all(o.period == "2026-09" for o in elec)
    assert sum(o.value or 0 for o in elec if "全宜" in o.entity_label) == 17660.0
    assert not any(o.metric == "用电量" and (o.value or 0) == 999 for o in obs)


def test_phase_entity_and_prefer_doc_relax(db) -> None:
    """「三期嘛嘛公寓」要跨列合取（key 含三期、label 含嘛嘛公寓）；
    prefer_doc 指到无观测文档时须回退全分片，避免 9 月分析抢走 1–9 月合计。"""
    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('phase-a', '能耗', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '宽表', 'w.xlsx', 2, '[]', 'published', 'ph1', 'v1')",
            (kb_id,),
        )
        doc_obs = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '9月分析', 'sep.xlsx', 2, '[]', 'published', 'ph2', 'v1')",
            (kb_id,),
        )
        doc_sep = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        # 贴近生产：key=三期3幢… / 四期总表…，label=嘛嘛公寓
        rows = [
            ("三期3幢表号SG-3", "嘛嘛公寓", "2026-01", 100.0),
            ("三期3幢表号SG-3", "嘛嘛公寓", "2026-02", 200.0),
            ("三期3幢表号SG-3", "嘛嘛公寓", "2026-09", 50.0),
            ("四期总表SG-4", "嘛嘛公寓", "2026-01", 10.0),
            ("四期总表SG-4", "嘛嘛公寓", "2026-02", 20.0),
            ("四期总表SG-4", "嘛嘛公寓", "2026-09", 5.0),
        ]
        for key, label, period, value in rows:
            conn.execute(
                "INSERT INTO ekbs_table_observation("
                "doc_id, shard_id, table_id, table_type, entity_key, entity_label, "
                "metric, period, value, value_surface, line_role, source_row, chunk_id"
                ") VALUES (?, 'kb_all_L2', 'p1', 'A', ?, ?, '用电量', ?, ?, ?, 'detail', 0, NULL)",
                (doc_obs, key, label, period, value, str(value)),
            )
        conn.commit()
        perm = _perm(shards=("kb_all_L2",))
        hit = try_structured_query(
            conn, "三期嘛嘛公寓2026年1-9月的用电量合计", perm
        )
        assert hit is not None and not hit.is_na
        assert float(hit.value) == 350.0
        assert hit.rows_touched == 3
        hit2 = try_structured_query(
            conn,
            "三期嘛嘛公寓2026年1-9月的用电量合计",
            perm,
            prefer_doc_ids=[doc_sep],
        )
        assert hit2 is not None and not hit2.is_na
        assert float(hit2.value) == 350.0
        assert (hit2.extras or {}).get("prefer_doc_relaxed") is True


def test_leaf_sample_budget_for_fee_detail() -> None:
    """B 大表明细：先按 ~384 行组打包（远少于行数）；超 leaf_sample_max 再抽样封顶。"""
    parts = ["<table><tr><th>户号</th><th>月份</th><th>金额</th></tr>"]
    for i in range(250):
        parts.append(f"<tr><td>H{i:04d}</td><td>2026-09</td><td>{i}</td></tr>")
    parts.append("</table>")
    body = "".join(parts)
    table = TableInput(body=body, caption="收费明细", table_id="1")
    full = serialize_table_body(caption=table.caption, body=body, table_id="1")
    leaves = _table_leaf_blocks(
        table,
        full,
        row_chunks=True,
        leaf_policy="auto",
        leaf_sample_max=64,
        leaf_sample_min_rows=200,
    )
    assert len(leaves) <= 64
    assert len(leaves) < 250, "行组打包后叶子应远少于行数"
    assert all("相关表头:" in leaf for leaf in leaves)
    ttype, obs = build_observations_with_type(
        caption="收费明细", body=body, table_id="1"
    )
    assert ttype == "B"
    assert len(obs) == 250
    assert len(leaves) < len(obs)

    # 压低上限时才出现抽样摘要叶（打包后仍可能 > cap）
    capped = _table_leaf_blocks(
        table,
        full,
        row_chunks=True,
        leaf_policy="auto",
        leaf_sample_max=8,
        leaf_sample_min_rows=200,
    )
    assert len(capped) <= 8
    assert any("数据行数=250" in leaf or "序列化叶子=" in leaf for leaf in capped)


def test_sampled_large_b_table_skips_full_segment_explosion() -> None:
    """B 大表走摘要父容器 + ≤64 叶，不再因容器超 2048 全量分段爆叶。"""
    from ekbs.ingest.chunker import chunk_markdown

    parts = ["<table><tr><th>户号</th><th>月份</th><th>金额</th></tr>"]
    for i in range(400):
        parts.append(f"<tr><td>H{i:04d}</td><td>2026-09</td><td>{i * 10}</td></tr>")
    parts.append("</table>")
    body = "".join(parts)
    table = TableInput(body=body, caption="收费明细大表", table_id="1")
    result = chunk_markdown(
        "抄表明细如下。",
        tables=[table],
        doc_title="能耗测试",
        source_path="/data/meter.xlsx",
        table_row_chunks=True,
        table_leaf_policy="auto",
        table_leaf_sample_max=64,
        table_leaf_sample_min_rows=200,
    )
    table_nodes = [n for n in result.nodes if n.chunk_type == "table"]
    # 1 个摘要父 + ≤64 叶
    assert 2 <= len(table_nodes) <= 65
    assert any("向量叶子=抽样" in (n.content or "") for n in table_nodes)
    assert any("完整行已写入结构化观测表" in (n.content or "") for n in table_nodes)


def test_month_series_a_also_samples_leaves() -> None:
    """A 型月份宽表：tidy 打包后仍受 leaf_sample_max 约束（非一行一月一叶）。"""
    header = (
        "<tr><th>铺号</th><th>用户名</th><th>年度</th>"
        "<th>1月</th><th>2月</th><th>3月</th><th>4月</th><th>5月</th><th>6月</th></tr>"
    )
    rows = []
    for i in range(120):
        months = "".join(f"<td>{(i + 1) * (m + 1)}</td>" for m in range(6))
        rows.append(f"<tr><td>P{i:03d}</td><td>用户{i}</td><td>2026</td>{months}</tr>")
    body = f"<table>{header}{''.join(rows)}</table>"
    assert build_observations_with_type(caption="用电分析", body=body, table_id="1")[0] == "A"
    table = TableInput(body=body, caption="用电分析", table_id="1")
    # 无上限：打包后叶子 << 720 观测，但仍可能 > 64
    full = _table_leaf_blocks(
        table,
        (),
        row_chunks=True,
        leaf_policy="full",
        leaf_sample_max=64,
        leaf_sample_min_rows=200,
    )
    assert len(full) < 120 * 6, "tidy 应按预算打包，不是一观测一叶"
    leaves = _table_leaf_blocks(
        table,
        (),
        row_chunks=True,
        leaf_policy="auto",
        leaf_sample_max=32,
        leaf_sample_min_rows=200,
    )
    assert len(leaves) <= 32
    assert any("向量叶子=抽样" in leaf or "序列化叶子=" in leaf for leaf in leaves)


def test_hash_switchroom_loss_not_whole_table_sum(db) -> None:
    """「二期15#专配室…变压器损耗合计」必须抽出含 # 的地点，禁止全表 SUM。"""
    import json

    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('xfmr3', '能耗', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '2026年9月能耗分析', 't15.xlsx', 2, '[]', 'published', 'xf15', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        # 目标专配室 2 台 + 其它地点干扰行 + 全表汇总行
        samples = [
            ("3", "二期15#专配室", "-2744"),
            ("4", "二期15#专配室", "3150"),
            ("5", "二期18#专配室", "9999"),
            ("", "", "91064.8"),
        ]
        for seq, loc, loss in samples:
            attrs = json.dumps(
                {"序号": seq, "安装地点": loc, "损耗": loss},
                ensure_ascii=False,
            )
            conn.execute(
                "INSERT INTO ekbs_table_observation("
                "doc_id, shard_id, table_id, table_type, entity_key, entity_label, "
                "period, metric, value, value_surface, attrs_json) "
                "VALUES (?, 'kb_all_L2', '1', 'B', ?, '', '', '变压器损耗', NULL, '', ?)",
                (doc_id, seq or "agg", attrs),
            )
        conn.commit()
        perm = _perm(shards=("kb_all_L2",))
        hit = try_structured_query(
            conn, "二期15#专配室2026年9月变压器损耗合计", perm
        )
        assert hit is not None and not hit.is_na
        assert float(hit.value) == 406.0  # -2744 + 3150
        assert hit.entity_key == "二期15#专配室"
        bare = try_structured_query(conn, "2026年9月变压器损耗合计", perm)
        assert bare is not None and bare.reason == "underspecified"


def test_switchroom_transformer_loss_uses_attrs_and_doc_title_period(db) -> None:
    """「1期4号配电房2026年9月变压器损耗」：地点别名 + attrs.损耗 + 标题账期。"""
    import json

    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('xfmr2', '能耗', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '2026年9月能耗分析', 't9.xlsx', 2, '[]', 'published', 'xf9', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        for seq, loss in (("1", "-2569"), ("2", "-2802")):
            attrs = json.dumps(
                {
                    "序号": seq,
                    "安装地点": "一期4#专配室",
                    "额定容量": "1600KVA",
                    "损耗": loss,
                    "理论值": "5814",
                },
                ensure_ascii=False,
            )
            conn.execute(
                "INSERT INTO ekbs_table_observation("
                "doc_id, shard_id, table_id, table_type, entity_key, entity_label, "
                "period, metric, value, value_surface, attrs_json) "
                "VALUES (?, 'kb_all_L2', '1', 'B', ?, '', '', '变压器损耗', NULL, '', ?)",
                (doc_id, seq, attrs),
            )
        conn.commit()
        perm = _perm(shards=("kb_all_L2",))
        hit = try_structured_query(
            conn, "1期4号配电房2026年9月变压器损耗是多少", perm
        )
        assert hit is not None and not hit.is_na
        assert float(hit.value) == -5371.0
        assert hit.metric == "变压器损耗"
        assert hit.period == "2026-09"


def test_equipment_unit_count_dedups_by_serial_not_row_count(db) -> None:
    """「一共有多少台变压器」按序号去重，禁止把损耗明细行数当成台数。"""
    import json

    with db.sync_connect() as conn:
        conn.execute(
            "INSERT INTO ekbs_kb(code, name, default_level, status) "
            "VALUES ('xfmr', '能耗', 2, 1)"
        )
        kb_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO ekbs_document(kb_id, title, source_path, level, "
            "visible_dept_ids, status, checksum, doc_version) "
            "VALUES (?, '变压器损耗', 't.xlsx', 2, '[]', 'published', 'xf1', 'v1')",
            (kb_id,),
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        # 2 台设备 × 2 期明细 = 4 行；正确台数是 2，不是 4
        for seq, period in (("1", "2026-08"), ("1", "2026-09"), ("2", "2026-08"), ("2", "2026-09")):
            attrs = json.dumps(
                {"序号": seq, "安装地点": f"配室{seq}", "额定容量": "1600KVA"},
                ensure_ascii=False,
            )
            conn.execute(
                "INSERT INTO ekbs_table_observation("
                "doc_id, shard_id, table_id, table_type, entity_key, entity_label, "
                "period, metric, value, value_surface, attrs_json) "
                "VALUES (?, 'kb_all_L2', '1', 'B', ?, '', ?, '变压器损耗', 100.0, '100', ?)",
                (doc_id, seq, period, attrs),
            )
        conn.commit()
        perm = _perm(shards=("kb_all_L2",))
        hit = try_structured_query(conn, "一共有多少台变压器", perm)
        assert hit is not None and hit.op == "count"
        assert not hit.is_na
        assert int(hit.value) == 2
        bare = try_structured_query(conn, "一共有多少台", perm)
        assert bare is not None and bare.reason == "underspecified"
