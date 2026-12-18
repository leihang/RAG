"""多级表头拍平 + 合并格前向填充（入库前置）。

契约（与用户四条中的 1、2 对齐）：

1. **拍平**：多级表头 → 一列一个稳定名，如 ``2025年_Q1``、``2025年_销售额``。
   用 ``_`` 拼接层级；相邻层同文案去重；全局重名加 ``_2``。
2. **ffill**：仅对**合并几何**留空（HTML ``merge_blank`` 为 True）向下补齐；
   无掩码时退回标签列启发式（Markdown/裸矩阵）。**数值列不向下灌**。

日期行拼字段仍走 ``table_serialize`` 的 ``字段/YYYY-MM`` 口径（观测/期间解析依赖 ``/``）。
"""

from __future__ import annotations

import re
from typing import Sequence

#: 多级字段表头拼接符（``2025年_Q1``）
HEADER_LEVEL_SEP = "_"

_NUMERIC_CELL_RE = re.compile(
    r"^["
    r"\d"
    r",，.．%"
    r"￥¥$€£"
    r"\-+−()"
    r"\s"
    r"]+$"
)


def _clean_label(text: str, *, limit: int = 48) -> str:
    label = " ".join(str(text or "").split())
    if len(label) <= limit:
        return label
    return label[: limit - 1] + "…"


def is_numeric_cell(text: str) -> bool:
    """能否当数值格（千分位/货币/百分比/空括号负数）。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    if raw in {"-", "—", "–", "N/A", "n/a", "#N/A"}:
        return False
    cleaned = raw
    for token in (",", "，", "¥", "￥", "$", "€", "£", "RMB", "CNY", "%", "％",
                  "(", ")", "（", "）", " ", "−"):
        cleaned = cleaned.replace(token, "")
    if not cleaned or cleaned in {"-", "."}:
        return False
    try:
        float(cleaned)
        return True
    except ValueError:
        return _NUMERIC_CELL_RE.fullmatch(raw) is not None and any(ch.isdigit() for ch in raw)


def ffill_across(row: Sequence[str]) -> list[str]:
    """横向前向填充（表头合并格从格为空）。非空格打断，不跨「有字的隔断」。"""
    out: list[str] = []
    last = ""
    for cell in row:
        text = str(cell or "").strip()
        if text:
            last = text
            out.append(text)
        else:
            out.append(last)
    return out


def _is_prose_note_row(row: Sequence[str]) -> bool:
    """跨列备注/说明行：只有一格长文、其余空——禁止对它 ffill，否则会灌进上一行字段。"""
    cells = [str(c or "").strip() for c in row]
    filled = [c for c in cells if c]
    if len(filled) != 1:
        return False
    text = filled[0]
    return len(text) > 20 or any(sep in text for sep in ("。", "；", "应", "备注", "说明"))


def _is_terminal_label(text: str) -> bool:
    """合计/小计等行尾标签：本行有效，但不得向下 ffill 进下一行空格。"""
    t = str(text or "").strip()
    if not t:
        return False
    return "合计" in t or "小计" in t or "总计" in t


def _normalized_merge_blank(
    merge_blank: Sequence[Sequence[bool]] | None,
    *,
    row_count: int,
    width: int,
) -> list[list[bool]] | None:
    if merge_blank is None:
        return None
    rows = [
        [bool(merge_blank[r][c]) if c < len(merge_blank[r]) else False for c in range(width)]
        + [False] * (width - len(merge_blank[r]))
        for r in range(len(merge_blank))
    ]
    while len(rows) < row_count:
        rows.append([False] * width)
    return rows


def _label_column_indices(rows: Sequence[Sequence[str]], width: int) -> set[int]:
    columns: set[int] = set()
    for col in range(width):
        values = [row[col] for row in rows if row[col]]
        if not values:
            continue
        numeric_n = sum(1 for value in values if is_numeric_cell(value))
        if numeric_n * 2 < len(values):
            columns.add(col)
    return columns


def ffill_down(
    matrix: Sequence[Sequence[str]],
    *,
    only_label_cols: bool = True,
    merge_blank: Sequence[Sequence[bool]] | None = None,
) -> list[list[str]]:
    """纵向前向填充（``df.ffill(axis=0)`` 语义）。

    ``only_label_cols=True``（默认）：只填「标签列」——列内非空格多数不是数字。
    金额/用量等数值列留空，避免合并区外的空金额被上一行灌进来。
    ``merge_blank`` 与 ``matrix`` 同形时：仅 ``merge_blank[r][c]`` 为 True 的空格才灌。
    跨列备注行整行跳过，不吃也不传 last。
    「小计/合计」本行保留，但不作为 last 向下灌（避免灌进「工程费用合计」行的项目明细）。
    """
    if not matrix:
        return []
    width = max((len(r) for r in matrix), default=0)
    rows = [[str(c).strip() if c is not None else "" for c in r] + [""] * (width - len(r))
            for r in matrix]
    if width == 0:
        return rows

    blank_rows = _normalized_merge_blank(merge_blank, row_count=len(rows), width=width)
    label_cols = (
        _label_column_indices(rows, width) if only_label_cols else set(range(width))
    )

    last = [""] * width
    out: list[list[str]] = []
    for r, row in enumerate(rows):
        if _is_prose_note_row(row):
            out.append(list(row))
            last = [""] * width  # 备注打断继承
            continue
        filled = list(row)
        for col in label_cols:
            if filled[col]:
                # 行尾合计/小计不向下继承
                last[col] = "" if _is_terminal_label(filled[col]) else filled[col]
            elif last[col]:
                if blank_rows is not None:
                    if blank_rows[r][col]:
                        filled[col] = last[col]
                else:
                    filled[col] = last[col]
        for col in range(width):
            if col not in label_cols and filled[col]:
                last[col] = ""
        out.append(filled)
    return out


def dedupe_header_labels(headers: Sequence[str]) -> list[str]:
    """全局重名列加 ``_2`` / ``_3``（与 ``flatten_header_block`` 尾段同口径）。

    xlsx 横向合并「流量卡」跨三列且无子表头时，单行路径不会走拍平，必须在此去重，
    否则序列化成三个 ``流量卡=``，模型分不清营运商 / 卡号 / 套餐启用。
    """
    seen: dict[str, int] = {}
    final: list[str] = []
    for raw in headers:
        name = str(raw or "").strip() or "列"
        if name not in seen:
            seen[name] = 0
            final.append(name)
        else:
            seen[name] += 1
            final.append(f"{name}_{seen[name] + 1}")
    return final


def flatten_header_block(
    header_block: Sequence[Sequence[str]],
    *,
    sep: str = HEADER_LEVEL_SEP,
    keep_cols: Sequence[int] | None = None,
) -> list[str]:
    """多级表头 → 平铺列名（MultiIndex 风格）。

    步骤：每行先横向 ffill → 按列纵向拼接（相邻同文案去重）→ 全局重名加序号。
    """
    if not header_block:
        return []
    width = max((len(r) for r in header_block), default=0)
    if width <= 0:
        return []
    filled_rows = [ffill_across(list(r) + [""] * (width - len(r))) for r in header_block]
    # 表头区内纵向也补空（上层合并、下层有子名）
    filled_rows = ffill_down(filled_rows, only_label_cols=False)

    cols = list(keep_cols) if keep_cols is not None else list(range(width))
    names: list[str] = []
    for c in cols:
        parts: list[str] = []
        for row in filled_rows:
            label = _clean_label(row[c] if c < len(row) else "")
            if label and (not parts or parts[-1] != label):
                parts.append(label)
        names.append(sep.join(parts) if parts else f"列{c + 1}")

    return dedupe_header_labels(names)


def apply_body_ffill(
    data_rows: Sequence[Sequence[str]],
    *,
    merge_blank: Sequence[Sequence[bool]] | None = None,
) -> list[list[str]]:
    """数据区合并格向下补齐（只动标签列；有 ``merge_blank`` 时只填合并几何空位）。"""
    return ffill_down(data_rows, only_label_cols=True, merge_blank=merge_blank)
