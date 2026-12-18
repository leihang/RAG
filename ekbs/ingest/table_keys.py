"""表头/行标签语境下的主键列识别（观测双写、结构化 lookup）。

列表头经 ``table_serialize`` 拍平（``父_子``）；行侧合并格经 ``apply_body_ffill`` 补齐。
本模块只在**拍平后的列名**上找「编号/铺号/合同号」类主键，避免误用第 0 列。
"""

from __future__ import annotations

import re
from typing import Sequence

from ekbs.ingest.table_flatten import HEADER_LEVEL_SEP
from ekbs.ingest.table_serialize import _leading_identity_width

#: 台账主键列名 hint（优先级从高到低）；匹配拍平列名的任一层级。
LEDGER_KEY_HEADER_HINTS: tuple[str, ...] = (
    "合同号",
    "合同编号",
    "资产编号",
    "资产号",
    "设备编号",
    "流水号",
    "单据号",
    "工单号",
    "单元代码",
    "单元编号",
    "商铺编号",
    "铺位编号",
    "铺号",
    "编码",
    "编号",
)

_LEDGER_KEY_SEGMENT_RE = re.compile(
    r"(合同号|合同编号|资产编号|资产号|设备编号|流水号|单号|工单号|"
    r"单元代码|单元编号|商铺编号|铺位编号|铺号|设备号|编码|编号)$"
)


def _header_tokens(header: str) -> list[str]:
    text = str(header or "").strip()
    if not text:
        return []
    parts: list[str] = [text]
    for sep in (HEADER_LEVEL_SEP, "/", "｜", "|"):
        if sep in text:
            parts = [p.strip() for p in text.split(sep) if p.strip()]
            break
    return parts


def header_matches_key_hint(header: str, hint: str) -> bool:
    """列名精确/后缀/拍平层级段命中 hint。"""
    h = str(hint or "").strip()
    if not h:
        return False
    text = str(header or "").strip()
    if not text:
        return False
    if text == h or h in text:
        return True
    for token in _header_tokens(text):
        if token == h or token.endswith(h) or h in token:
            return True
        if _LEDGER_KEY_SEGMENT_RE.search(token) and h in token:
            return True
    return False


def find_ledger_key_column(headers: Sequence[str]) -> int | None:
    """在拍平列表头中找主键列；无命中返回 ``None``。"""
    normalized = [str(h).strip() for h in headers]
    for hint in LEDGER_KEY_HEADER_HINTS:
        for i, text in enumerate(normalized):
            if header_matches_key_hint(text, hint):
                return i
    for i, text in enumerate(normalized):
        if _LEDGER_KEY_SEGMENT_RE.search(text):
            return i
    return None


def pick_ledger_key_column(headers: Sequence[str]) -> int:
    """主键列索引；无 hint 时在身份列带内或首列兜底。"""
    if not headers:
        return 0
    found = find_ledger_key_column(headers)
    if found is not None:
        return found
    id_n = max(1, _leading_identity_width(headers))
    for i in range(min(id_n, len(headers))):
        text = str(headers[i]).strip()
        if text in {"序号", "序", "No", "NO", "#"}:
            continue
        if text and not text.startswith("列"):
            return i
    return 0


def identity_column_indices(headers: Sequence[str]) -> tuple[int, ...]:
    """左侧身份列（含行表头维）索引，不含重复指标区。"""
    id_n = _leading_identity_width(headers)
    return tuple(range(min(id_n, len(headers))))