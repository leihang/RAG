"""旧版 Excel ``.xls`` → ``xlsx``，再走 openpyxl 解析链。

优先 LibreOffice ``soffice``；没有则 ``xlrd`` + ``openpyxl`` 写临时 xlsx。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

from ekbs.logging import get_logger

log = get_logger(component="ingest.office_convert")


class OfficeConvertError(Exception):
    """Office 转换失败（由 parser 包一层为 ParserUnavailable）。"""


def find_soffice() -> str | None:
    """定位 LibreOffice 无头转换可执行文件。"""
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    mac = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
    if mac.is_file():
        return str(mac)
    return None


def convert_with_soffice(
    path: Path,
    *,
    convert_to: str,
    out_dir: Path,
    timeout_s: int = 180,
) -> Path | None:
    """``--headless --convert-to``；成功返回输出文件路径。"""
    binary = find_soffice()
    if binary is None:
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        [
            binary,
            "--headless",
            "--norestore",
            "--convert-to",
            convert_to,
            "--outdir",
            str(out_dir),
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or "").strip().splitlines()[-2:]
        log.warning(
            "soffice_convert_failed",
            file=path.name,
            convert_to=convert_to,
            tail=" / ".join(tail),
        )
        return None
    dest = out_dir / f"{path.stem}.{convert_to}"
    if dest.is_file():
        log.info("soffice_converted", file=path.name, convert_to=convert_to, out=str(dest))
        return dest
    return None


def convert_xls_to_xlsx(path: Path, *, tmp_dir: Path) -> tuple[Path, str]:
    """返回 (xlsx 路径, ``soffice|xlrd``)。"""
    via_soffice = convert_with_soffice(path, convert_to="xlsx", out_dir=tmp_dir)
    if via_soffice is not None:
        return via_soffice, "soffice"
    dest = tmp_dir / f"{path.stem}.xlsx"
    _xlrd_write_xlsx(path, dest)
    return dest, "xlrd"


def _scalar_text(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value).strip()


def _xlrd_cell_value(cell: Any, book: Any, xlrd: Any) -> str:
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate_as_datetime(cell.value, book.datemode).strftime("%Y-%m-%d")
        except Exception:
            return _scalar_text(cell.value)
    return _scalar_text(cell.value)


def _xlrd_write_xlsx(path: Path, dest: Path) -> None:
    """xlrd 读簿 → openpyxl 写 xlsx（含合并格），供 ``_parse_xlsx`` 消费。"""
    import xlrd
    from openpyxl import Workbook

    book = xlrd.open_workbook(str(path))
    wb = Workbook()
    wb.remove(wb.active)
    for sheet in book.sheets():
        title = (sheet.name or "Sheet").strip() or "Sheet"
        ws = wb.create_sheet(title[:31])
        for row_index in range(sheet.nrows):
            for col_index in range(sheet.ncols):
                cell = sheet.cell(row_index, col_index)
                value = _xlrd_cell_value(cell, book, xlrd)
                if value != "":
                    ws.cell(row=row_index + 1, column=col_index + 1, value=value)
        for rlo, rhi, clo, chi in sheet.merged_cells:
            if rhi > rlo + 1 or chi > clo + 1:
                ws.merge_cells(
                    start_row=rlo + 1,
                    end_row=rhi,
                    start_column=clo + 1,
                    end_column=chi,
                )
    if not wb.sheetnames:
        wb.create_sheet("Sheet1")
    wb.save(dest)