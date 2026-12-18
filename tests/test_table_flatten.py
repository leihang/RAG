"""多级表头拍平 + 合并格 ffill（入库前置 1+2）。"""

from __future__ import annotations

from ekbs.ingest.table_flatten import (
    apply_body_ffill,
    ffill_across,
    ffill_down,
    flatten_header_block,
)
from ekbs.ingest.table_serialize import (
    _resolve_headers_and_data,
    coerce_rows_with_headers,
    serialize_information_blocks,
    serialize_table_body,
)


def test_flatten_year_quarter_like_user_example() -> None:
    header = [
        ["科目", "2025年", "2025年", "备注"],
        ["科目", "Q1", "Q2", "备注"],
    ]
    assert flatten_header_block(header) == [
        "科目",
        "2025年_Q1",
        "2025年_Q2",
        "备注",
    ]


def test_flatten_dedupes_global_same_names() -> None:
    assert flatten_header_block([["金额", "金额"]]) == ["金额", "金额_2"]


def test_resolve_headers_dedupes_merged_sim_card_band() -> None:
    """流量卡横向合并三列、无子表头：进模型须是 流量卡 / 流量卡_2 / 流量卡_3。

    回归：物联网设备信息表「开闭所」行三个同名键，问答分不清营运商与启用套餐。
    """
    from ekbs.ingest.table_flatten import dedupe_header_labels

    assert dedupe_header_labels(["流量卡", "流量卡", "流量卡"]) == [
        "流量卡",
        "流量卡_2",
        "流量卡_3",
    ]
    # xlsx 合并灌值后的单行表头（三列同名）+ 数据
    matrix = [
        [
            "序号",
            "名称",
            "品牌",
            "采购方式",
            "型号",
            "位置",
            "数量",
            "流量卡",
            "流量卡",
            "流量卡",
            "备注",
        ],
        [
            "2",
            "开闭所",
            "Thingscloud",
            "Thingscloud-厂商直购",
            "4G DTU",
            "一期开闭所",
            "1",
            "移动",
            "89860499102280077958",
            "3年/100MB月/2026.2.4启用",
            "官方续费",
        ],
    ]
    _form, headers, data, _sec = _resolve_headers_and_data(matrix, header_row_count=1)
    assert _form is False
    assert "流量卡" not in headers  # 已按样本值改成运营商/卡号/套餐启用
    assert data and data[0][1] == "开闭所"
    text = "\n".join(
        serialize_information_blocks(
            caption="流量卡",
            rows=matrix,
            table_id="sim",
            header_row_count=1,
        )
    )
    # 按样本值语义改名，问答「营运商/卡号」才能对齐
    assert "运营商=移动" in text
    assert "卡号=89860499102280077958" in text
    assert "套餐启用=3年/100MB月/2026.2.4启用" in text
    assert "流量卡=移动" not in text
    assert headers == [
        "序号",
        "名称",
        "品牌",
        "采购方式",
        "型号",
        "位置",
        "数量",
        "运营商",
        "卡号",
        "套餐启用",
        "备注",
    ]


def test_flatten_ffills_sparse_top_row() -> None:
    """顶行合并格只写首格时，横向补齐再拍平。"""
    header = [
        ["大区", "2025年", "", "备注"],
        ["大区", "销售额", "利润", "备注"],
    ]
    assert flatten_header_block(header) == [
        "大区",
        "2025年_销售额",
        "2025年_利润",
        "备注",
    ]


def test_ffill_across_stops_at_nonempty() -> None:
    assert ffill_across(["A", "", "B", ""]) == ["A", "A", "B", "B"]


def test_ffill_down_respects_merge_blank_mask() -> None:
    """真空白（merge_blank=False）不向下灌；合并延续空位（True）才灌。"""
    matrix = [
        ["土建斗车", "银尔达"],
        ["", "塔石"],
    ]
    blank = [
        [False, False],
        [False, False],
    ]
    filled = ffill_down(matrix, only_label_cols=True, merge_blank=blank)
    assert filled[1][0] == ""


def test_ffill_down_merge_blank_allows_vertical_fill() -> None:
    matrix = [
        ["工程部", "电梯"],
        ["", "空调"],
    ]
    blank = [
        [False, False],
        [True, False],
    ]
    filled = ffill_down(matrix, only_label_cols=True, merge_blank=blank)
    assert filled[1][0] == "工程部"


def test_ffill_down_label_cols_only() -> None:
    matrix = [
        ["工程部", "电梯费用", "100"],
        ["", "空调费用", "200"],
        ["营运部", "保洁", ""],
        ["", "保安", "50"],
    ]
    filled = ffill_down(matrix, only_label_cols=True)
    assert filled[1][0] == "工程部"
    assert filled[3][0] == "营运部"
    # 金额列空位不灌上一行数字
    assert filled[2][2] == ""


def test_apply_body_ffill_wrapper() -> None:
    rows = [["甲", "1"], ["", "2"]]
    assert apply_body_ffill(rows)[1][0] == "甲"


def test_ffill_does_not_propagate_subtotal_into_next_row() -> None:
    """「小计」本行保留，不灌进下一行空的项目明细。"""
    rows = [
        ["六、工程费用", "7、低值易耗品", "维修工具"],
        ["", "", "小计"],
        ["", "工程费用合计", ""],
    ]
    out = apply_body_ffill(rows)
    assert out[1][2] == "小计"
    assert out[2][0] == "六、工程费用"  # 分节仍可 ffill
    assert out[2][1] == "工程费用合计"
    assert out[2][2] == ""  # 不得变成「小计」


def test_sparse_ledger_row_does_not_ffill_explicit_empty_html_cells() -> None:
    from pathlib import Path

    from ekbs.ingest.parser import _parse_xlsx
    from ekbs.ingest.table_serialize import (
        _resolve_headers_and_data,
        coerce_rows_with_headers,
    )

    path = Path(__file__).resolve().parents[1] / "var/_inbox_preview.xlsx"
    if not path.is_file():
        return
    body = _parse_xlsx(path).tables[0].body
    matrix, header_n, merge_blank = coerce_rows_with_headers(body)
    _form, headers, data, _sec = _resolve_headers_and_data(
        matrix,
        header_row_count=header_n,
        merge_blank_mask=merge_blank,
    )
    name_i = next(i for i, h in enumerate(headers) if str(h).endswith("名称"))
    row20 = next(r for r in data if str(r[0]).strip() == "20")
    assert row20[name_i] == ""


def test_resolve_headers_flattens_and_ffills_body() -> None:
    matrix = [
        ["科目", "2025年", "2025年"],
        ["科目", "Q1", "Q2"],
        ["工程费用", "10", "20"],
        ["", "30", "40"],  # 合并科目留空
    ]
    _form, headers, data, _section = _resolve_headers_and_data(
        matrix, header_row_count=2
    )
    assert headers == ["科目", "2025年_Q1", "2025年_Q2"]
    assert data[1][0] == "工程费用"
    assert data[0][1] == "10"


def test_serialize_uses_underscore_composite_headers() -> None:
    rows = [
        ["项目", "2025年", "2025年"],
        ["项目", "Q1", "Q2"],
        ["电梯", "1", "2"],
    ]
    text = serialize_information_blocks(
        caption="预算", rows=rows, header_row_count=2
    )[0]
    assert "2025年_Q1" in text
    assert "2025年_Q2" in text
    assert "2025年_Q1=1" in text


def test_row_chunks_each_leaf_binds_flattened_headers() -> None:
    """第 3 步：行组叶子每块都绑拍平后的同一套表头（小表可打成一块）。"""
    from ekbs.ingest.table_serialize import block_binds_headers

    rows = [
        ["科目", "2025年", "2025年"],
        ["科目", "Q1", "Q2"],
        ["工程", "10", "20"],
        ["电梯", "30", "40"],
    ]
    blocks = serialize_information_blocks(
        caption="预算", rows=rows, header_row_count=2, row_chunks=True
    )
    assert blocks
    headers = ["科目", "2025年_Q1", "2025年_Q2"]
    for block in blocks:
        assert block_binds_headers(block, headers), block
    joined = "\n".join(blocks)
    assert "科目=工程" in joined and "科目=电梯" in joined
    assert "2025年_Q1=10" in joined and "2025年_Q1=30" in joined


def test_title_row_strip_keeps_explicit_empty_cells_unfilled() -> None:
    """合并标题行 + 显式空 td：剥标题后掩码须同步裁切，禁止把上行故障处理灌进本行。

    回归：熙物联「故障排查」表空调控制器行原文现象/故障处理为空，入库后被母排传感器行灌满，
    问答「空调控制器，故障排查」会错误输出「更换集中器」。
    """
    html = (
        "<table>"
        '<tr><td colspan="6">故障排查指南</td></tr>'
        "<tr><th>序号</th><th>设备</th><th>品牌型号</th><th>现象</th><th>故障处理</th><th>测试</th></tr>"
        "<tr><td>1</td><td>母排传感器</td><td>华导集中器</td><td>不上报数据</td>"
        "<td>1、断电重启；2、更换集中器测试。</td><td></td></tr>"
        "<tr><td>2</td><td>空调控制器</td><td>云尚电子</td><td></td><td></td>"
        "<td>1、app手动开关测试。</td></tr>"
        "</table>"
    )
    rows, header_n, merge_blank = coerce_rows_with_headers(html)
    blocks = serialize_information_blocks(
        caption="故障排查",
        rows=rows,
        table_id="t1",
        header_row_count=header_n,
        merge_blank_mask=merge_blank,
    )
    assert len(blocks) == 1
    text = blocks[0]
    assert "设备=空调控制器" in text
    assert "设备=母排传感器" in text
    # 空调行不得继承母排的故障处理
    ac_line = next(line for line in text.splitlines() if "设备=空调控制器" in line)
    assert "更换集中器" not in ac_line
    assert "故障处理=" in ac_line
    # 空单元格序列化为空值
    assert "现象=;" in ac_line or "现象= ;" in ac_line or "; 现象=;" in ac_line.replace(
        " ", ""
    )
    # 更稳：解析键值
    parts = dict(
        p.split("=", 1) for p in ac_line.split("; ") if "=" in p
    )
    assert parts.get("现象", "x") == ""
    assert parts.get("故障处理", "x") == ""
    assert "app手动开关" in parts.get("测试", "")

    # 入口 serialize_table_body 同口径
    via_body = "\n".join(
        serialize_table_body(caption="故障排查", body=html, table_id="t1")
    )
    ac2 = next(line for line in via_body.splitlines() if "设备=空调控制器" in line)
    assert "更换集中器" not in ac2
