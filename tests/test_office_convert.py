"""旧版 Office → docx/xlsx 桥接。"""

from __future__ import annotations

from ekbs.ingest.office_convert import convert_xls_to_xlsx, find_soffice
from ekbs.ingest.parser import _parse_xls


def test_find_soffice_does_not_crash() -> None:
    _ = find_soffice()


def test_xls_bridge_produces_xlsx_parseable_tables(tmp_path) -> None:
    import xlwt

    path = tmp_path / "bridge.xls"
    wb = xlwt.Workbook()
    ws = wb.add_sheet("明细")
    ws.write(0, 0, "姓名")
    ws.write(0, 1, "部门")
    ws.write(1, 0, "张三")
    ws.write(1, 1, "工程部")
    wb.save(str(path))

    xlsx_path, via = convert_xls_to_xlsx(path, tmp_dir=tmp_path)
    assert xlsx_path.is_file()
    assert via in {"soffice", "xlrd"}

    doc = _parse_xls(path)
    assert doc.engine == "xls"
    assert doc.tables
    assert "<table" in doc.tables[0].body
