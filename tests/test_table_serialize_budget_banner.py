"""预算类 xlsx：合并横幅标题不得当表头（2027 商管报送模板回归）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ekbs.ingest.parser import (
    _parse_xlsx,
    _xlsx_merge_single_row_blocks,
    _xlsx_split_blocks,
)
import openpyxl
from ekbs.ingest.table_serialize import (
    _is_title_row,
    parse_table_html_with_headers,
    serialize_table_body,
)

_REPO = Path(__file__).resolve().parents[1]
_BUDGET_INBOX = _REPO.parent / "inbox/file-1794505657528-euffas.xlsx"


def _budget_xlsx() -> Path | None:
    """本地语料里的 2027 预算表：按文件名在 personal/* 下找，不写死用户编号。"""
    for candidate in sorted((_REPO / "var/raw/personal").glob("*/2027年度预算*.xlsx")):
        if candidate.is_file():
            return candidate
    return _BUDGET_INBOX if _BUDGET_INBOX.is_file() else None


@pytest.fixture(scope="module")
def budget_xlsx() -> Path:
    path = _budget_xlsx()
    if path is None or not path.is_file():
        pytest.skip("本地语料未挂载")
    return path


def test_th_header_count_skips_leading_td_banner() -> None:
    """横幅 <td> 后的多级 <th> 必须计入 header_n，不能把表头行当数据。"""
    html = (
        "<table><tr><td colspan='3'>2027年度商管公司年度预算报送初版</td></tr>"
        "<tr><th>组</th><th>组</th><th>金额</th></tr>"
        "<tr><th></th><th>子列</th><th>子额</th></tr>"
        "<tr><td>行1</td><td>值</td><td>100</td></tr></table>"
    )
    _rows, header_n, _merge_blank = parse_table_html_with_headers(html)
    assert header_n == 2
    blocks = serialize_table_body(caption="预算", body=html)
    text = blocks[0]
    assert "组/子列=值" in text or "子列=值" in text
    assert "子列=子列" not in text


def test_budget_banner_row_is_title_not_header() -> None:
    banner = ["2027年度商管公司年度预算报送初版"] * 10
    assert _is_title_row(banner)


def test_budget_wuye_sheet_single_blank_does_not_split_block(budget_xlsx: Path) -> None:
    wb = openpyxl.load_workbook(budget_xlsx, data_only=True)
    sh = wb["2027年度预算模板（物业填）"]
    blocks = _xlsx_merge_single_row_blocks(_xlsx_split_blocks(sh))
    # 单行空行不切段；双空行/新表头可切成多段（曾误切成 20+ 段且表头继承错乱）
    assert 2 <= len(blocks) <= 8
    assert max(len(b) for b in blocks) < 200


def test_budget_ref_cells_not_serialized(budget_xlsx: Path) -> None:
    doc = _parse_xlsx(budget_xlsx)
    bad = next(t for t in doc.tables if "第2段" in (t.caption or ""))
    blocks = serialize_table_body(caption=bad.caption, body=bad.body, table_id="x")
    assert "#REF!" not in "\n".join(blocks)


def test_budget_prose_note_blocks_not_tables(budget_xlsx: Path) -> None:
    doc = _parse_xlsx(budget_xlsx)
    caps = [t.caption or "" for t in doc.tables]
    assert not any("第5段" in c and "提报原因" in c for c in caps)


def test_budget_wuye_sheet_serializes_field_headers(budget_xlsx: Path) -> None:
    doc = _parse_xlsx(budget_xlsx)
    table = next(
        t
        for t in doc.tables
        if "物业填" in (t.caption or "") and "第1段" in (t.caption or "")
    )
    # 合并区按整表 max_col 垫宽会把 HTML 撑到千万单元格、入库分块假死。
    assert len(table.body or "") < 500_000
    from ekbs.ingest.table_serialize import coerce_rows_with_headers

    rows, _, _merge_blank = coerce_rows_with_headers(table.body)
    assert len(rows) < 500 and max(len(r) for r in rows) < 256
    text = serialize_table_body(
        caption=table.caption, body=table.body, table_id=table.table_id or "1"
    )[0]
    assert "相关表头:" in text
    assert "取数账套" in text and "2027年度计划金额" in text
    assert "报送初版/项目" not in text
    assert "项目=项目（收入成本均含税）" not in text
    assert "取数账套=1102/1103/1106" in text
    assert "凯西来" in text
