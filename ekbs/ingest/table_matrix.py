"""观测/分类共用的表矩阵预处理：多级列表头 + 行标签 ffill。"""

from __future__ import annotations

from typing import Sequence

from ekbs.ingest.table_serialize import (
    _prepare_information_blocks,
    coerce_rows_with_headers,
)


def prepare_observation_table(
    *,
    caption: str = "",
    body: str = "",
    table_id: str = "",
    rows: Sequence[Sequence[str]] | None = None,
    header_row_count: int = 0,
) -> tuple[str, list[str], list[list[str]], bool] | None:
    """HTML/矩阵 → (caption, 拍平 headers, ffill 后 data_rows, form_like)。"""
    merge_blank: list[list[bool]] | None = None
    if rows is None:
        matrix, header_n, merge_blank = coerce_rows_with_headers(body)
        explicit_h = max(int(header_row_count or 0), int(header_n or 0))
    else:
        matrix = [list(r) for r in rows]
        explicit_h = int(header_row_count or 0)
    if not matrix:
        return None
    prepared = _prepare_information_blocks(
        caption=caption,
        rows=matrix,
        table_id=table_id or "",
        header_row_count=explicit_h,
        merge_blank_mask=merge_blank,
    )
    if prepared is None:
        return None
    cap, _pre, form_like, headers, data_rows = prepared
    return cap, headers, data_rows, form_like
