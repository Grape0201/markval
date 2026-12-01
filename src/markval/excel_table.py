"""Read and write the human-editable evidence summary workbook (3_evidence_table.xlsx)."""

from __future__ import annotations

from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .models import EvidenceRow, format_bbox, parse_bbox, parse_match_status

COLUMNS: list[tuple[str, str, int]] = [
    ("item_id", "照合ID", 9),
    ("sheet_name", "シート名", 16),
    ("cell_ref", "セル番地", 10),
    ("item_label", "項目名", 28),
    ("sheet_value", "シート入力値", 15),
    ("unit", "単位", 10),
    ("source_pdf", "出典ファイル", 22),
    ("pdf_page", "PDFページ", 11),
    ("doc_page", "文書記載ページ・箇所", 24),
    ("anchor_text", "行アンカー", 14),
    ("source_value_text", "出典記載値", 16),
    ("status", "判定", 12),
    ("notes", "備考・根拠メモ", 42),
    ("value_bbox", "値座標(pt)", 22),
    ("anchor_bbox", "アンカー座標(pt)", 22),
]

_STATUS_FILLS: dict[str, PatternFill] = {
    "OK": PatternFill("solid", fgColor="E8F5E9"),
    "WARN": PatternFill("solid", fgColor="FFF8E1"),
    "NG": PatternFill("solid", fgColor="FFEBEE"),
    "UNRESOLVED": PatternFill("solid", fgColor="F3F4F6"),
}


def write_evidence_table(rows: list[EvidenceRow], out_path: str | Path) -> Path:
    """Write EvidenceRow list to a formatted, human-editable .xlsx file."""
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "根拠整理表"

    header_fill = PatternFill("solid", fgColor="1E3A5F")
    header_font = Font(name="BIZ UDGothic", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="BIZ UDGothic", size=10)
    status_font = Font(name="BIZ UDGothic", size=10, bold=True)
    thin = Side(border_style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for col_idx, (_, title, width) in enumerate(COLUMNS, start=1):
        c = ws.cell(1, col_idx, title)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    ws.row_dimensions[1].height = 24
    ws.freeze_panes = "A2"

    for r_idx, row in enumerate(rows, start=2):
        data = row.model_dump()
        row_fill = _STATUS_FILLS.get(row.status, _STATUS_FILLS["UNRESOLVED"])
        for col_idx, (field_name, _, _) in enumerate(COLUMNS, start=1):
            raw_val = data[field_name]
            cell_val = format_bbox(raw_val) if field_name in ("value_bbox", "anchor_bbox") else raw_val
            cell = ws.cell(r_idx, col_idx, cell_val)
            cell.font = status_font if field_name == "status" else body_font
            cell.border = border
            if field_name in ("item_id", "cell_ref", "pdf_page", "status", "unit"):
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif field_name == "sheet_value":
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif field_name in ("value_bbox", "anchor_bbox"):
                cell.alignment = Alignment(horizontal="left", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            if field_name == "status":
                cell.fill = row_fill

    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{max(1, len(rows) + 1)}"
    wb.save(path)
    return path


def read_evidence_table(xlsx_path: str | Path) -> list[EvidenceRow]:
    """Read back a (potentially human-edited) 3_evidence_table.xlsx into EvidenceRow objects."""
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    try:
        ws = wb["根拠整理表"] if "根拠整理表" in wb.sheetnames else wb.active
        assert ws is not None

        title_to_field = {title: field for field, title, _ in COLUMNS}
        field_names = {field for field, _, _ in COLUMNS}

        header_map: dict[int, str] = {}
        for c in range(1, ws.max_column + 1):
            raw = str(ws.cell(1, c).value or "").strip()
            if raw in title_to_field:
                header_map[c] = title_to_field[raw]
            elif raw in field_names:
                header_map[c] = raw

        rows: list[EvidenceRow] = []
        for r in range(2, ws.max_row + 1):
            rec = {f_name: ws.cell(r, c).value for c, f_name in header_map.items()}
            if not rec.get("item_id") and not rec.get("cell_ref"):
                continue

            raw_page = rec.get("pdf_page")
            pdf_page: int | None = None
            if raw_page is not None and str(raw_page).strip():
                try:
                    pdf_page = int(float(str(raw_page).strip()))
                except ValueError:
                    pdf_page = None

            sv = rec.get("sheet_value")
            sheet_val: float | int | str = sv if isinstance(sv, (int, float)) else str(sv or "")

            rows.append(
                EvidenceRow(
                    item_id=str(rec.get("item_id") or f"#{len(rows) + 1}").strip(),
                    sheet_name=str(rec.get("sheet_name") or "").strip(),
                    cell_ref=str(rec.get("cell_ref") or "").strip(),
                    item_label=str(rec.get("item_label") or "").strip(),
                    sheet_value=sheet_val,
                    unit=str(rec.get("unit") or "").strip(),
                    source_pdf=str(rec.get("source_pdf") or "").strip(),
                    pdf_page=pdf_page,
                    doc_page=str(rec.get("doc_page") or "").strip(),
                    anchor_text=str(rec.get("anchor_text") or "").strip(),
                    source_value_text=str(rec.get("source_value_text") or "").strip(),
                    status=parse_match_status(rec.get("status")),
                    notes=str(rec.get("notes") or "").strip(),
                    value_bbox=parse_bbox(rec.get("value_bbox")),
                    anchor_bbox=parse_bbox(rec.get("anchor_bbox")),
                )
            )
        return rows
    finally:
        wb.close()
