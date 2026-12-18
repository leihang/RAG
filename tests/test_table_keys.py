"""主键列识别 + 观测矩阵预处理（多级表头 / 行标签）。"""

from __future__ import annotations

from ekbs.ingest.table_keys import find_ledger_key_column, header_matches_key_hint, pick_ledger_key_column
from ekbs.ingest.table_matrix import prepare_observation_table
from ekbs.ingest.table_observations import build_observations_with_type


def test_header_matches_flattened_nested_key() -> None:
    assert header_matches_key_hint("基础信息_单元代码", "单元代码")
    assert header_matches_key_hint("2025年_合同编号", "合同编号")
    assert find_ledger_key_column(["大区", "2025年_资产编号", "备注"]) == 1


def test_pick_key_skips_serial_column() -> None:
    headers = ["序号", "HT-001", "名称"]
    assert pick_ledger_key_column(headers) == 1


def test_multi_level_header_ledger_observation() -> None:
    html = (
        "<table>"
        "<tr><th>分区</th><th>基础信息</th><th>基础信息</th></tr>"
        "<tr><th>分区</th><th>单元代码</th><th>电表位置</th></tr>"
        "<tr><td>A区</td><td>UNIT-01-01-1F40</td><td>铺外</td></tr>"
        "<tr><td>A区</td><td>UNIT-01-01-1F41</td><td>铺内</td></tr>"
        "</table>"
    )
    prep = prepare_observation_table(body=html, header_row_count=2)
    assert prep is not None
    _cap, headers, data, _fl = prep
    assert "基础信息_单元代码" in headers or any("单元代码" in h for h in headers)
    ttype, obs = build_observations_with_type(body=html, header_row_count=2)
    assert ttype == "D"
    keys = {o.entity_key for o in obs}
    assert "UNIT-01-01-1F40" in keys
    one = next(o for o in obs if o.entity_key == "UNIT-01-01-1F40")
    import json

    attrs = json.loads(one.attrs_json)
    assert attrs.get("分区") == "A区" or "A区" in attrs.values()


def test_explicit_empty_cell_does_not_ffill_row_label_in_attrs() -> None:
    """显式 ``<td></td>`` 不是合并几何留空，标签列不得向下灌进观测 attrs。"""
    html = (
        "<table>"
        "<tr><th>部门</th><th>设备编号</th><th>位置</th></tr>"
        "<tr><td>工程部</td><td>EQ-100</td><td>机房</td></tr>"
        "<tr><td></td><td>EQ-101</td><td>配电室</td></tr>"
        "</table>"
    )
    ttype, obs = build_observations_with_type(body=html)
    assert ttype == "D"
    second = next(o for o in obs if o.entity_key == "EQ-101")
    import json

    attrs = json.loads(second.attrs_json)
    assert attrs.get("部门", "") == ""


def test_merge_blank_row_label_ffill_in_attrs() -> None:
    """rowspan 延续格（merge_blank）才向下补齐行标签。"""
    html = (
        "<table>"
        "<tr><th>部门</th><th>设备编号</th></tr>"
        "<tr><td rowspan='2'>工程部</td><td>EQ-100</td></tr>"
        "<tr><td>EQ-101</td></tr>"
        "</table>"
    )
    ttype, obs = build_observations_with_type(body=html)
    assert ttype == "D"
    second = next(o for o in obs if o.entity_key == "EQ-101")
    import json

    attrs = json.loads(second.attrs_json)
    assert attrs.get("部门") == "工程部"
