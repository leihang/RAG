#!/usr/bin/env python3
"""Compare EKBS table ingest vs common LangChain Excel/CSV loaders on real 能耗分析 xlsx."""

from __future__ import annotations

import json
import re
import sys
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GOLDEN_PATH = REPO / "docs" / "eval" / "table_energy_golden_oct2026.json"
sys.path.insert(0, str(REPO))

from ekbs.tools.table_bench_golden import (  # noqa: E402
    load_table_bench_golden,
    score_serialized_table,
)

CANDIDATES = [
    REPO / "var/trash/72/personal/86/2026年10月能耗分析.xlsx",
    REPO
    / "var/raw/wuye/工程部受控文件L3/2026年9月能耗分析/2026年9月能耗分析.xlsx",
    REPO / "var/raw/wuye/工程部受控文件L3/2026年7月能耗分析/2026年7月能耗分析.xlsx",
]


def find_xlsx() -> Path:
    for p in CANDIDATES:
        if p.is_file():
            return p
    raise FileNotFoundError("未找到能耗分析 xlsx，候选：\n" + "\n".join(str(c) for c in CANDIDATES))


def ekbs_pipeline(path: Path) -> tuple[str, dict]:
    from ekbs.ingest.chunker import TableInput, chunk_fixed_windows
    from ekbs.ingest.parser import parse_file

    doc = parse_file(path)
    meta = {
        "engine": doc.engine,
        "table_count": len(doc.tables),
        "sheet_markers": len(re.findall(r"^## ", doc.markdown, re.M)),
    }
    flat = chunk_fixed_windows(
        doc.markdown,
        source_path=str(path),
        max_tokens=800,
        tables=[
            TableInput(body=t.body, caption=t.caption, page=t.page, table_id=t.table_id)
            for t in doc.tables
        ],
        figures=[],
    )
    meta["chunk_nodes"] = len(flat.nodes)
    meta["chunk_types"] = {}
    for n in flat.nodes:
        meta["chunk_types"][n.chunk_type] = meta["chunk_types"].get(n.chunk_type, 0) + 1
    text = "\n\n---\n\n".join(n.content for n in flat.nodes if n.content.strip())
    dian = [n.content for n in flat.nodes if "用电" in (n.heading_path or "") + n.content]
    score_text_blob = "\n".join(dian) if dian else text
    return score_text_blob, meta


def langchain_pandas_df(path: Path) -> str:
    import pandas as pd

    xl = pd.ExcelFile(path)
    parts: list[str] = []
    for sheet in xl.sheet_names:
        df = pd.read_excel(path, sheet_name=sheet, header=None)
        parts.append(f"## {sheet}\n{df.to_csv(index=False)}")
    return "\n\n".join(parts)


def langchain_pandas_dian_only(path: Path) -> str:
    import pandas as pd

    df = pd.read_excel(path, sheet_name="用电分析", header=None)
    return df.to_csv(index=False)


def langchain_dataframe_loader(path: Path) -> str:
    import pandas as pd
    from langchain_community.document_loaders import DataFrameLoader

    df = pd.read_excel(path, sheet_name="用电分析", header=None).fillna("")
    df[df.columns[0]] = df[df.columns[0]].astype(str)
    loader = DataFrameLoader(df, page_content_column=df.columns[0])
    return "\n\n".join(d.page_content for d in loader.load())


def langchain_unstructured_excel(path: Path) -> str | None:
    try:
        from langchain_community.document_loaders import UnstructuredExcelLoader
    except ImportError:
        return None
    loader = UnstructuredExcelLoader(str(path), mode="elements")
    docs = loader.load()
    return "\n\n".join(d.page_content for d in docs)


def _print_scores(method: str, data: dict) -> None:
    if "facts_passed" in data:
        print(
            f"{method:32} "
            f"事实 {data['facts_passed']}/{data['facts_total']}  "
            f"契约 {data['contract_passed']}/{data['contract_total']}  "
            f"chars={data['chars']}"
        )
        failed_f = [k for k, v in data.get("facts", {}).items() if not v]
        failed_c = [k for k, v in data.get("contract", {}).items() if not v]
        if failed_f:
            print(f"  事实未通过: {', '.join(failed_f)}")
        if failed_c:
            print(f"  契约未通过: {', '.join(failed_c)}")
    elif "error" in data:
        print(f"{method:32} ERROR: {data['error'][:120]}")
    else:
        print(f"{method:32} {data}")


def main() -> int:
    golden = load_table_bench_golden()
    path = find_xlsx()
    print(f"语料: {path}")
    print(f"黄金断言: {golden.get('source_hint', 'docs/eval/table_energy_golden_oct2026.json')}\n")

    report: dict = {"file": str(path), "golden": str(GOLDEN_PATH), "methods": {}}

    try:
        text, meta = ekbs_pipeline(path)
        report["methods"]["ekbs"] = {**score_serialized_table("ekbs", text, golden=golden), "meta": meta}
    except Exception as exc:
        report["methods"]["ekbs"] = {"error": str(exc), "trace": traceback.format_exc()}

    for name, fn in [
        ("langchain_pandas_csv", langchain_pandas_df),
        ("langchain_pandas_dian", langchain_pandas_dian_only),
        ("langchain_dataframe_loader", langchain_dataframe_loader),
        ("langchain_unstructured_excel", langchain_unstructured_excel),
    ]:
        try:
            out = fn(path)
            if out is None:
                report["methods"][name] = {"skipped": "dependency missing"}
                continue
            report["methods"][name] = score_serialized_table(name, out, golden=golden)
        except Exception as exc:
            report["methods"][name] = {"error": str(exc), "trace": traceback.format_exc()[:2000]}

    print("=== 黄金断言（事实=数值保留；契约=EKBS 序列化口径）===")
    for method, data in report["methods"].items():
        _print_scores(method, data)

    out_path = REPO / "var/bench_table_ekbs_vs_langchain.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n完整报告: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
