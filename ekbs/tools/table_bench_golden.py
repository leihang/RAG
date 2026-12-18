"""表格入库对比：真实语料黄金断言（事实层 + EKBS 契约层）。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GOLDEN = REPO_ROOT / "docs" / "eval" / "table_energy_golden_oct2026.json"


def load_table_bench_golden(path: Path | None = None) -> dict[str, Any]:
    golden_path = path or DEFAULT_GOLDEN
    if not golden_path.is_file():
        raise FileNotFoundError(f"黄金断言文件不存在：{golden_path}")
    raw = json.loads(golden_path.read_text(encoding="utf-8"))
    if not isinstance(raw.get("facts"), list) or not isinstance(raw.get("contract"), list):
        raise ValueError(f"黄金断言格式错误：{golden_path}")
    return raw


def _rule_passes(text: str, rule: dict[str, Any]) -> bool:
    if "contains" in rule and rule["contains"] not in text:
        return False
    if "contains_any" in rule:
        opts = rule["contains_any"]
        if not any(tok in text for tok in opts):
            return False
    return "not_contains" not in rule or rule["not_contains"] not in text


def run_golden_tiers(text: str, golden: dict[str, Any] | None = None) -> dict[str, Any]:
    """对给定文本跑事实层与契约层检查。"""
    spec = golden or load_table_bench_golden()
    tiers: dict[str, dict[str, bool]] = {}
    for tier in ("facts", "contract"):
        results: dict[str, bool] = {}
        for rule in spec.get(tier, []):
            rid = str(rule.get("id", ""))
            if not rid:
                continue
            results[rid] = _rule_passes(text, rule)
        tiers[tier] = results
    return {
        "facts_passed": sum(1 for v in tiers["facts"].values() if v),
        "facts_total": len(tiers["facts"]),
        "contract_passed": sum(1 for v in tiers["contract"].values() if v),
        "contract_total": len(tiers["contract"]),
        "facts": tiers["facts"],
        "contract": tiers["contract"],
    }


def scope_sheet_text(full_text: str, sheet: str) -> str:
    """从 ``## sheet`` 分段文本里取出目标 sheet（兼容 EKBS 与 pandas CSV 导出）。"""
    if not sheet:
        return full_text
    # EKBS chunk 流的开头可能是全表目录，目录里的 ## sheet 并不包裹正文。
    if "表名:" in full_text:
        return full_text
    m = re.search(rf"^##\s*{re.escape(sheet)}\s*\n", full_text, re.M)
    if m:
        rest = full_text[m.end() :]
        nxt = re.search(r"^##\s", rest, re.M)
        return rest[: nxt.start()] if nxt else rest
    # EKBS chunk 流：无 ## 时靠关键词过滤（调用方可能已过滤）
    if sheet in full_text:
        return full_text
    return full_text


def score_serialized_table(label: str, text: str, *, golden: dict[str, Any] | None = None) -> dict[str, Any]:
    spec = golden or load_table_bench_golden()
    scoped = scope_sheet_text(text, str(spec.get("score_sheet", "")))
    tier = run_golden_tiers(scoped, spec)
    merged_checks = {**tier["facts"], **tier["contract"]}
    return {
        "label": label,
        "chars": len(scoped),
        "lines": scoped.count("\n") + (1 if scoped else 0),
        "checks_passed": tier["facts_passed"] + tier["contract_passed"],
        "checks_total": tier["facts_total"] + tier["contract_total"],
        "facts_passed": tier["facts_passed"],
        "facts_total": tier["facts_total"],
        "contract_passed": tier["contract_passed"],
        "contract_total": tier["contract_total"],
        "checks": merged_checks,
        "facts": tier["facts"],
        "contract": tier["contract"],
        "sample_head": scoped[:1200],
    }
