"""Word DrawingML 图片「放入方式」与正文锚点行为（``_docx_drawing_layout`` / ``_docx_emit_figure_anchor``）。

Office 用户可见的版式（嵌入 / 四周 / 上下 / 浮于文字上或下 / 衬于文字下）在 OOXML 上映射为
``wp:inline`` 或 ``wp:anchor`` + ``wp:wrap*`` / ``behindDoc``。解析层须认全这些种类，
否则图能落盘但锚点与阅读顺序错位。

本模块不测整篇 ``parse_file``（见 ``test_office_figures`` / ``test_placement_orientation``），
只钉住版式分类与「嵌入型同行、其余独占行」的锚点输出契约。
"""

from __future__ import annotations

import pytest

lxml_etree = pytest.importorskip("lxml.etree")

from ekbs.ingest.parser import (  # noqa: E402 — 依赖上面 importorskip
    _WP_DRAWING_NS,
    _docx_drawing_layout,
    _docx_emit_figure_anchor,
)

_WP = _WP_DRAWING_NS
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"


def _blip_under(parent_tag: str, *, wrap_child: str | None = None, behind: str = "0"):
    anchor = lxml_etree.Element(f"{{{_WP}}}{parent_tag}")
    if parent_tag == "anchor":
        anchor.set("behindDoc", behind)
        if wrap_child:
            lxml_etree.SubElement(anchor, f"{{{_WP}}}{wrap_child}")
    blip = lxml_etree.SubElement(anchor, f"{{{_A}}}blip")
    blip.set("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed", "rId1")
    return blip


@pytest.mark.parametrize(
    ("parent_tag", "wrap_child", "behind", "expected"),
    [
        ("inline", None, "0", "inline"),
        ("anchor", "wrapSquare", "0", "wrap_square"),
        ("anchor", "wrapTight", "0", "wrap_tight"),
        ("anchor", "wrapThrough", "0", "wrap_through"),
        ("anchor", "wrapTopAndBottom", "0", "wrap_top_bottom"),
        ("anchor", "wrapNone", "0", "wrap_none"),
        ("anchor", None, "1", "behind"),
        ("anchor", None, "0", "anchor"),
    ],
    ids=[
        "inline",
        "wrap_square",
        "wrap_tight",
        "wrap_through",
        "wrap_top_bottom",
        "wrap_none",
        "behind",
        "anchor_generic",
    ],
)
def test_docx_drawing_layout_ooxml_kinds(
    parent_tag: str, wrap_child: str | None, behind: str, expected: str
) -> None:
    blip = _blip_under(parent_tag, wrap_child=wrap_child, behind=behind)
    assert _docx_drawing_layout(blip) == expected


def test_docx_drawing_layout_unknown_when_orphan_blip() -> None:
    blip = lxml_etree.Element(f"{{{_A}}}blip")
    assert _docx_drawing_layout(blip) == "unknown"


@pytest.mark.parametrize(
    "layout",
    [
        "wrap_square",
        "wrap_tight",
        "wrap_through",
        "wrap_top_bottom",
        "wrap_none",
        "anchor",
        "behind",
        "unknown",
    ],
)
def test_emit_non_inline_anchor_on_own_line(layout: str) -> None:
    text_parts: list[str] = ["更换前："]
    image_lines: list[str] = []
    _docx_emit_figure_anchor(
        layout=layout,
        stem12="abcd1234efgh",
        caption="",
        text_parts=text_parts,
        image_lines=image_lines,
    )
    assert text_parts == ["更换前："]
    assert image_lines == ["[图片 abcd1234efgh]"]


def test_emit_inline_anchor_appends_to_same_run_text() -> None:
    text_parts: list[str] = ["见图"]
    image_lines: list[str] = []
    _docx_emit_figure_anchor(
        layout="inline",
        stem12="abcd1234efgh",
        caption="现场",
        text_parts=text_parts,
        image_lines=image_lines,
    )
    # 题注在锚点方括号外：``[图片 stem] caption``（与 ``_docx_figure_anchor`` 一致）
    assert "".join(text_parts) == "见图 [图片 abcd1234efgh] 现场"
    assert image_lines == []


def test_emit_inline_with_no_text_uses_image_line() -> None:
    text_parts: list[str] = []
    image_lines: list[str] = []
    _docx_emit_figure_anchor(
        layout="inline",
        stem12="abcd1234efgh",
        caption="",
        text_parts=text_parts,
        image_lines=image_lines,
    )
    assert text_parts == []
    assert image_lines == ["[图片 abcd1234efgh]"]