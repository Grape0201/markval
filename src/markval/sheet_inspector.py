"""Extract data-only (non-formula) constant numeric cells grouped by fill color and dump sheet context for LLM."""

from __future__ import annotations

import colorsys
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

import openpyxl
from openpyxl.cell.cell import Cell, MergedCell
from openpyxl.styles.colors import COLOR_INDEX
from openpyxl.utils import get_column_letter

from .models import ColorGroup, SheetInputCell
from .text_utils import parse_cell_float

_THEME_COLOR_TAGS = (
    "dk1",
    "lt1",
    "dk2",
    "lt2",
    "accent1",
    "accent2",
    "accent3",
    "accent4",
    "accent5",
    "accent6",
    "hlink",
    "folHlink",
)
_CELL_REF_SELECTOR_RE = re.compile(r"^(?:([^!]+)!)?([A-Za-z]{1,3}\d+)$")


def _cell_str(val: object) -> str:
    return "" if val is None else str(val).strip()


def _extract_theme_palette(wb: openpyxl.Workbook) -> list[str]:
    """Parse workbook theme XML into a 12-element list of '#RRGGBB' strings."""
    raw_theme = getattr(wb, "loaded_theme", None)
    if not raw_theme:
        return []
    try:
        root = ET.fromstring(raw_theme)
    except ET.ParseError:
        return []

    ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    clr_scheme = root.find(".//a:clrScheme", ns)
    if clr_scheme is None:
        return []

    palette: list[str] = []
    for tag in _THEME_COLOR_TAGS:
        node = clr_scheme.find(f"a:{tag}", ns)
        hex_val = ""
        if node is not None:
            srgb = node.find("a:srgbClr", ns)
            sys_clr = node.find("a:sysClr", ns)
            if srgb is not None and srgb.get("val"):
                hex_val = f"#{srgb.get('val', '').upper()}"
            elif sys_clr is not None and sys_clr.get("lastClr"):
                hex_val = f"#{sys_clr.get('lastClr', '').upper()}"
        palette.append(hex_val)
    return palette


def _apply_tint(hex_rgb: str, tint: float) -> str:
    """Apply Excel's HLS tint (-1.0..1.0) to '#RRGGBB'."""
    if not hex_rgb.startswith("#") or len(hex_rgb) != 7 or abs(tint) < 1e-6:
        return hex_rgb
    r = int(hex_rgb[1:3], 16) / 255.0
    g = int(hex_rgb[3:5], 16) / 255.0
    b = int(hex_rgb[5:7], 16) / 255.0
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    l = l * (1.0 + tint) if tint < 0 else l * (1.0 - tint) + tint
    l = max(0.0, min(1.0, l))
    nr, ng, nb = colorsys.hls_to_rgb(h, l, s)
    return f"#{round(nr * 255):02X}{round(ng * 255):02X}{round(nb * 255):02X}"


def resolve_fill_color(cell: Cell, theme_palette: list[str] | None = None) -> tuple[str, str]:
    """Return (color_key, hex_rgb) for a cell's fill. 'none' when unfilled."""
    fill = getattr(cell, "fill", None)
    if fill is None or not fill.fill_type or fill.fill_type == "none":
        return "none", ""

    color = fill.start_color
    if color is None:
        return "none", ""

    ctype = getattr(color, "type", None)
    if ctype == "rgb":
        rgb = str(color.rgb or "").upper()
        if len(rgb) == 8:
            if rgb == "00000000":
                return "none", ""
            rgb = rgb[2:]
        if len(rgb) == 6:
            hx = f"#{rgb}"
            return hx, hx
    elif ctype == "indexed":
        idx = color.indexed
        if isinstance(idx, int) and 0 <= idx < len(COLOR_INDEX):
            raw = COLOR_INDEX[idx]
            if raw and len(raw) >= 6:
                hx = f"#{raw[-6:].upper()}"
                return hx, hx
        return "none", ""
    elif ctype == "theme":
        idx = color.theme
        tint = float(getattr(color, "tint", 0.0) or 0.0)
        if theme_palette and isinstance(idx, int) and 0 <= idx < len(theme_palette) and theme_palette[idx]:
            hx = _apply_tint(theme_palette[idx], tint)
            return hx, hx
        return f"theme:{idx}{tint:+.2f}", ""

    return "none", ""


def _describe_color(color_key: str, hex_rgb: str) -> str:
    if color_key == "none":
        return "塗りつぶしなし"
    if not hex_rgb or len(hex_rgb) != 7:
        return color_key
    r = int(hex_rgb[1:3], 16) / 255.0
    g = int(hex_rgb[3:5], 16) / 255.0
    b = int(hex_rgb[5:7], 16) / 255.0
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    if l >= 0.97 and s < 0.08:
        name = "白"
    elif l <= 0.15:
        name = "黒"
    elif s < 0.12:
        name = "灰"
    else:
        deg = h * 360.0
        tone = "薄" if l >= 0.78 else ("濃" if l <= 0.38 else "")
        if deg < 20 or deg >= 340:
            base = "赤"
        elif deg < 45:
            base = "橙"
        elif deg < 70:
            base = "黄"
        elif deg < 160:
            base = "緑"
        elif deg < 205:
            base = "水色"
        elif deg < 260:
            base = "青"
        elif deg < 305:
            base = "紫"
        else:
            base = "桃"
        name = f"{tone}{base}"
    return f"{hex_rgb} ({name})"


def _iter_dataonly_numeric_cells(
    wb: openpyxl.Workbook,
    palette: list[str],
) -> Iterator[tuple[str, int, int, Cell, float, str, str]]:
    """Yield (sheet_name, row, col, cell, numeric_value, color_key, hex_rgb) for constant numeric cells."""
    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        if ws.sheet_state != "visible":
            continue
        for r in range(1, ws.max_row + 1):
            for c in range(1, ws.max_column + 1):
                cell = ws.cell(r, c)
                if isinstance(cell, MergedCell):
                    continue
                raw = cell.value
                if raw is None or (isinstance(raw, str) and raw.strip().startswith("=")):
                    continue
                num = parse_cell_float(raw)
                if num is None:
                    continue
                color_key, hex_rgb = resolve_fill_color(cell, palette)
                yield sheet_name, r, c, cell, num, color_key, hex_rgb


def _resolve_color_selectors_from_wb(
    wb: openpyxl.Workbook,
    palette: list[str],
    selectors: list[str],
) -> set[str]:
    resolved: set[str] = set()
    for raw_sel in selectors:
        sel = raw_sel.strip()
        if not sel:
            continue
        if sel.lower() == "none":
            resolved.add("none")
            continue
        m = _CELL_REF_SELECTOR_RE.match(sel)
        if m:
            sname, coord = m.group(1), m.group(2).upper()
            target_ws = wb[sname] if sname and sname in wb.sheetnames else wb.active
            if target_ws is not None:
                key, _ = resolve_fill_color(target_ws[coord], palette)
                resolved.add(key)
                continue
        if re.fullmatch(r"#?[0-9A-Fa-f]{6}", sel):
            resolved.add(f"#{sel.lstrip('#').upper()}")
            continue
        resolved.add(sel)
    return resolved


def resolve_color_selectors(xlsx_path: str | Path, selectors: list[str]) -> set[str]:
    """Resolve color keys or sample cell references (e.g. '#FFF2CC', 'FFF2CC', 'none', 'C5', 'Sheet1!C5')."""
    wb = openpyxl.load_workbook(Path(xlsx_path), data_only=False)
    try:
        return _resolve_color_selectors_from_wb(wb, _extract_theme_palette(wb), selectors)
    finally:
        wb.close()


def group_dataonly_cells_by_color(xlsx_path: str | Path) -> list[ColorGroup]:
    """Group all constant numeric (data-only, non-formula) cells by fill color."""
    wb = openpyxl.load_workbook(Path(xlsx_path), data_only=False)
    try:
        palette = _extract_theme_palette(wb)
        counts: dict[str, int] = defaultdict(int)
        hex_map: dict[str, str] = {}
        samples: dict[str, list[str]] = defaultdict(list)

        for sheet_name, r, c, cell, _num, key, hx in _iter_dataonly_numeric_cells(wb, palette):
            counts[key] += 1
            if hx and key not in hex_map:
                hex_map[key] = hx
            if len(samples[key]) < 5:
                samples[key].append(f"{sheet_name}!{get_column_letter(c)}{r}={cell.value}")
    finally:
        wb.close()

    groups = [
        ColorGroup(
            color_key=key,
            hex_rgb=hex_map.get(key, ""),
            label=_describe_color(key, hex_map.get(key, "")),
            count=cnt,
            samples=samples[key],
        )
        for key, cnt in counts.items()
    ]
    groups.sort(key=lambda g: (1 if g.color_key == "none" else 0, -g.count, g.color_key))
    return groups


def inspect_workbook(
    xlsx_path: str | Path,
    fill_colors: list[str] | None = None,
) -> list[SheetInputCell]:
    """Extract constant numeric (data-only) cells, optionally filtered by fill color.

    Surrounding row/column labels, units, and notes are intentionally left blank
    so that the LLM extracts full context from `dump_workbook_context()`.
    """
    path = Path(xlsx_path)
    wb_formula = openpyxl.load_workbook(path, data_only=False)
    wb_val = openpyxl.load_workbook(path, data_only=True)
    try:
        palette = _extract_theme_palette(wb_formula)
        target_colors = (
            _resolve_color_selectors_from_wb(wb_formula, palette, fill_colors) if fill_colors else None
        )

        results: list[SheetInputCell] = []
        for sheet_name, r, c, cell_f, num, color_key, _hx in _iter_dataonly_numeric_cells(wb_formula, palette):
            if target_colors is not None and color_key not in target_colors:
                continue
            raw_f = cell_f.value
            disp_v = wb_val[sheet_name].cell(r, c).value
            results.append(
                SheetInputCell(
                    item_id=f"#{len(results) + 1}",
                    sheet_name=sheet_name,
                    cell_ref=f"{get_column_letter(c)}{r}",
                    raw_value=raw_f if isinstance(raw_f, (int, float, str)) else str(raw_f),
                    numeric_value=num,
                    display_text=_cell_str(disp_v if disp_v is not None else raw_f),
                    fill_color=color_key,
                )
            )
        return results
    finally:
        wb_formula.close()
        wb_val.close()


def dump_workbook_context(
    xlsx_path: str | Path,
    target_cells: list[SheetInputCell] | None = None,
    max_rows_per_sheet: int = 200,
) -> str:
    """Render visible sheets as compact row-by-row text for LLM context extraction."""
    path = Path(xlsx_path)
    wb_f = openpyxl.load_workbook(path, data_only=False)
    wb_v = openpyxl.load_workbook(path, data_only=True)
    try:
        target_map: dict[tuple[str, str], str] = {}
        target_sheets: set[str] = set()
        if target_cells:
            for tc in target_cells:
                target_map[(tc.sheet_name, tc.cell_ref.upper())] = tc.item_id
                target_sheets.add(tc.sheet_name)

        sections: list[str] = []
        for sheet_name in wb_f.sheetnames:
            ws_f = wb_f[sheet_name]
            ws_v = wb_v[sheet_name]
            if ws_f.sheet_state != "visible":
                continue
            if target_sheets and sheet_name not in target_sheets:
                continue

            lines = [f"=== Sheet: {sheet_name} ==="]
            row_limit = min(ws_f.max_row, max_rows_per_sheet)
            for r in range(1, row_limit + 1):
                entries: list[str] = []
                for c in range(1, ws_f.max_column + 1):
                    cell_f = ws_f.cell(r, c)
                    if isinstance(cell_f, MergedCell) or cell_f.value is None:
                        continue
                    raw_f = cell_f.value
                    col_let = get_column_letter(c)
                    marker = target_map.get((sheet_name, f"{col_let}{r}"), "")
                    tag = f" [{marker}]" if marker else ""
                    if isinstance(raw_f, str) and raw_f.strip().startswith("="):
                        val_v = ws_v.cell(r, c).value
                        val_note = f" (val={val_v})" if val_v is not None else ""
                        entries.append(f"{col_let}={raw_f.strip()}{val_note}{tag}")
                    elif isinstance(raw_f, str):
                        txt = raw_f.strip().replace("\n", " ")
                        if txt:
                            entries.append(f'{col_let}="{txt}"{tag}')
                    else:
                        entries.append(f"{col_let}={raw_f}{tag}")
                if entries:
                    lines.append(f"R{r}: " + " | ".join(entries))
            if len(lines) > 1:
                sections.append("\n".join(lines))

        return "\n\n".join(sections)
    finally:
        wb_f.close()
        wb_v.close()
