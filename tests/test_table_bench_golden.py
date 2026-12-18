"""表格 bench 黄金断言：逻辑单测 + 真实语料 optional 集成。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ekbs.tools.table_bench_golden import load_table_bench_golden, run_golden_tiers, score_serialized_table

REPO = Path(__file__).resolve().parents[1]
OCT_XLSX = REPO / "var/trash/72/personal/86/2026年10月能耗分析.xlsx"

_EKBS_SNIPPET = """
表名: 用电分析（第1段）（熙街2026年10月用电分析表 / 电量分析(KW/h））
相关表头: 用量   日期 | 2026-10 | 2025-10 | 2026-09 | 同比 | 环比
用量   日期=总电量; 2026-10=3378229.00; 2026-09=4379405.00; 同比=-10.94%; 环比=-22.86%;
用量   日期=商铺电量; 2026-10=2470524.10;
用量   日期=经营用电; 2026-09=186726;
"""

_PANDAS_SNIPPET = """
## 用电分析
0,1,2,3,4
 用量   日期,46326,45961,46295,同比
总电量,3378229,3793239,4379405,-0.109407817435179,-0.228610050908742
商铺电量,2470524.1,2677140.6,2999814.8
经营用电,90124,146844,186726
1、同比-10.9%（-41.5万度）
"""


def test_golden_spec_loads() -> None:
    spec = load_table_bench_golden()
    assert len(spec["facts"]) >= 4
    assert len(spec["contract"]) >= 4


def test_ekbs_snippet_passes_all_contract_tiers() -> None:
    tier = run_golden_tiers(_EKBS_SNIPPET)
    assert tier["facts_passed"] == tier["facts_total"]
    assert tier["contract_passed"] == tier["contract_total"]


def test_pandas_snippet_passes_facts_but_fails_contract() -> None:
    tier = run_golden_tiers(_PANDAS_SNIPPET)
    assert tier["facts_passed"] == tier["facts_total"]
    assert tier["contract_passed"] < tier["contract_total"]
    assert tier["contract"].get("hdr_账期_非序列号") is False
    assert tier["contract"].get("kv_总电量_同比") is False


@pytest.mark.skipif(not OCT_XLSX.is_file(), reason="2026年10月能耗分析语料未挂载")
def test_ekbs_real_corpus_meets_golden_contract() -> None:
    from ekbs.ingest.chunker import TableInput, chunk_fixed_windows
    from ekbs.ingest.parser import parse_file

    doc = parse_file(OCT_XLSX)
    flat = chunk_fixed_windows(
        doc.markdown,
        source_path=str(OCT_XLSX),
        max_tokens=800,
        tables=[
            TableInput(body=t.body, caption=t.caption, page=t.page, table_id=t.table_id)
            for t in doc.tables
        ],
        figures=[],
    )
    dian = "\n".join(
        n.content for n in flat.nodes if "用电" in (n.heading_path or "") + n.content
    )
    scored = score_serialized_table("ekbs", dian)
    assert scored["facts_passed"] == scored["facts_total"]
    assert scored["contract_passed"] == scored["contract_total"]
