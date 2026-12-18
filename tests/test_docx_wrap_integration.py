"""Word 浮动环绕图：正文须有独占行 ``[图片]`` 锚点（与嵌入型可同行区分）。"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import pytest

from ekbs.ingest.parser import parse_file

from tests.test_office_figures import _png_bytes


def _inline_to_wrap_square(document_xml: str) -> str:
    """把首个 ``wp:inline`` 改成 ``wp:anchor`` + ``wp:wrapSquare``（实验室改 OOXML）。"""
    if "wp:inline" not in document_xml:
        return document_xml
    inner = re.sub(
        r"<wp:inline(\s[^>]*)?>",
        r'<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" '
        r'relativeHeight="0" behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1"\1>',
        document_xml,
        count=1,
    )
    inner = inner.replace("</wp:inline>", '<wp:wrapSquare wrapText="bothSides"/></wp:anchor>', 1)
    return inner


def test_docx_wrap_square_anchor_on_own_line(tmp_path: Path) -> None:
    docx = pytest.importorskip("docx")
    png = tmp_path / "wrap.png"
    png.write_bytes(_png_bytes(400, 300, b"\x22\x33\x44"))

    document = docx.Document()
    document.add_paragraph("上文")
    document.add_picture(str(png))
    document.add_paragraph("下文")
    base = tmp_path / "wrap_base.docx"
    document.save(str(base))

    out = tmp_path / "wrap.docx"
    with zipfile.ZipFile(base, "r") as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "word/document.xml":
                text = data.decode("utf-8")
                data = _inline_to_wrap_square(text).encode("utf-8")
            dst.writestr(item, data)

    assets = tmp_path / "parse" / "wrap"
    parsed = parse_file(out, assets_dir=assets)
    assert parsed.figures
    stem = parsed.figures[0].figure_id[:12]
    anchor = f"[图片 {stem}]"
    assert anchor in parsed.markdown
    pos_up = parsed.markdown.index("上文")
    pos_anchor = parsed.markdown.index(anchor)
    pos_down = parsed.markdown.index("下文")
    assert pos_up < pos_anchor < pos_down
    anchor_line = next(
        ln for ln in parsed.markdown.splitlines() if anchor in ln
    )
    assert anchor_line.strip() == anchor, "环绕型应独占一行，不与「上文」拼同行"