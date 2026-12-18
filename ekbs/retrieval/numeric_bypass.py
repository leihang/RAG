"""检索命中「入库旁路库」+ 问句求值 → 结构化计算旁路。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from ekbs.ingest.numeric_bypass import metadata_has_numeric_bypass
from ekbs.retrieval.structured_query import (
    is_document_stated_value_intent,
    wants_document_prose,
)

#: 问句在要表内数字（非方案散文）
_VALUE_SEEKING_RE = re.compile(
    r"(?:多少|为多少|多少钱|是多少|金额|费用|预算|合计|总计|总额|小计|数|单价|用量|电费|水费)"
)


def is_value_seeking_question(question: str) -> bool:
    text = (question or "").strip()
    if not text:
        return False
    if is_document_stated_value_intent(text) and wants_document_prose(text):
        return False
    if re.search(
        r"(?:说明|介绍|概述|要点|内容|怎么|如何|是什么|干什么|干啥|用途)",
        text,
    ) and not re.search(r"(?:多少|金额|合计|总计|总额)", text):
        return False
    if re.search(r"\d", text):
        return True
    return bool(_VALUE_SEEKING_RE.search(text))


def retrieval_has_numeric_bypass_doc(chunks: Sequence[Any]) -> bool:
    """精排块来自至少一份 ``metadata_json.numeric_bypass`` 为真的文档。"""
    for chunk in chunks:
        if getattr(chunk, "doc_numeric_bypass", False):
            return True
        meta = getattr(chunk, "doc_metadata_json", None)
        if metadata_has_numeric_bypass(str(meta) if meta else None):
            return True
    return False


def should_route_structured_numeric_bypass(
    question: str,
    chunks: Sequence[Any],
    *,
    has_spreadsheet: bool,
) -> bool:
    if not has_spreadsheet:
        return False
    if not retrieval_has_numeric_bypass_doc(chunks):
        return False
    return is_value_seeking_question(question)
