"""Render highlighted spreadsheet PDFs, highlighted source PDFs, excerpts, and crop previews."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl
import pymupdf as fitz
from openpyxl.styles import PatternFill

from .models import EvidenceRow, MatchStatus, parse_bbox
from .pdf_search import locate_evidence_rect
from .progress import progress_task, status_step
from .yomitoku_ocr import YomitokuOcrClient

# Highlight RGB colors (used with PDF Highlight annotation / Multiply blend)
_HIGHLIGHT_COLORS: dict[MatchStatus, tuple[float, float, float]] = {
    "OK": (1.0, 0.93, 0.22),          # Fluorescent yellow
    "WARN": (0.55, 0.95, 0.55),       # Fluorescent green (rounding / unit conversion)
    "NG": (1.0, 0.52, 0.55),          # Fluorescent pink/red (mismatch)
    "UNRESOLVED": (0.80, 0.84, 0.90), # Soft slate
}

_BADGE_COLORS: dict[MatchStatus, tuple[tuple[float, float, float], tuple[float, float, float]]] = {
    # (border_and_text_rgb, fill_rgb)
    "OK": ((0.55, 0.32, 0.0), (1.0, 0.97, 0.80)),
    "WARN": ((0.08, 0.42, 0.18), (0.88, 0.98, 0.90)),
    "NG": ((0.70, 0.08, 0.12), (1.0, 0.90, 0.91)),
    "UNRESOLVED": ((0.30, 0.35, 0.42), (0.94, 0.95, 0.97)),
}


@dataclass
class RenderSummary:
    marked_sheet_pdf: Path | None = None
    marked_source_pdfs: list[Path] = field(default_factory=list)
    marked_excerpt_pdfs: list[Path] = field(default_factory=list)
    preview_images: list[Path] = field(default_factory=list)
    sheet_marks_placed: int = 0
    source_marks_placed: int = 0
    marks_by_source_pdf: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _find_soffice() -> str:
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    mac_path = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
    if mac_path.exists():
        return str(mac_path)
    raise RuntimeError("LibreOffice ('soffice') not found. Please install LibreOffice.")


def _prepare_workbook_for_pdf(wb: openpyxl.Workbook) -> None:
    """Ensure page-width fit so wide spreadsheets do not split awkwardly across horizontal pages."""
    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            continue
        if not ws.sheet_properties.pageSetUpPr.fitToPage:
            ws.sheet_properties.pageSetUpPr.fitToPage = True
            ws.page_setup.fitToWidth = 1
            ws.page_setup.fitToHeight = 0


def _convert_xlsx_to_pdf(xlsx_path: Path, out_dir: Path, soffice_bin: str) -> Path:
    # Isolate LibreOffice user profile + ensure macOS system CJK fonts are visible to Homebrew Fontconfig
    with tempfile.TemporaryDirectory() as prof_dir:
        prof_p = Path(prof_dir)
        env = os.environ.copy()
        if sys.platform == "darwin" and "FONTCONFIG_FILE" not in env:
            fc_cache = prof_p / "fc_cache"
            fc_cache.mkdir()
            fc_conf = prof_p / "fonts.conf"
            fc_conf.write_text(
                '<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n'
                "<fontconfig>\n"
                "  <dir>/System/Library/Fonts</dir>\n"
                "  <dir>/System/Library/Fonts/Supplemental</dir>\n"
                "  <dir>/Library/Fonts</dir>\n"
                f"  <cachedir>{fc_cache}</cachedir>\n"
                "</fontconfig>\n",
                encoding="utf-8",
            )
            env["FONTCONFIG_FILE"] = str(fc_conf)

        prof_uri = (prof_p / "lo_profile").as_uri()
        with status_step(f"Converting {xlsx_path.name} to PDF via LibreOffice..."):
            subprocess.run(
                [
                    soffice_bin,
                    f"-env:UserInstallation={prof_uri}",
                    "--headless",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    str(out_dir),
                    str(xlsx_path),
                ],
                check=True,
                env=env,
                capture_output=True,
            )
    pdf_out = out_dir / f"{xlsx_path.stem}.pdf"
    if not pdf_out.exists():
        raise RuntimeError(f"LibreOffice did not produce expected PDF: {pdf_out}")
    return pdf_out


def _probe_has_words(page: fitz.Page, clip: fitz.Rect, word_rects: Sequence[fitz.Rect] | None) -> bool:
    if page.get_text("words", clip=clip):
        return True
    if word_rects:
        return any(r.intersects(clip) for r in word_rects)
    return False


def _draw_highlight_and_badge(
    page: fitz.Page,
    target_rect: fitz.Rect,
    item_id: str,
    status: MatchStatus,
    tooltip: str,
    badge_inside_left_of: fitz.Rect | None = None,
    word_rects: Sequence[fitz.Rect] | None = None,
) -> fitz.Rect:
    """Apply PDF Highlight annotation (Multiply blend) + crisp printable #ID badge."""
    hl_rgb = _HIGHLIGHT_COLORS.get(status, _HIGHLIGHT_COLORS["OK"])
    fg_rgb, bg_rgb = _BADGE_COLORS.get(status, _BADGE_COLORS["OK"])

    padded = fitz.Rect(
        target_rect.x0 - 1.5,
        target_rect.y0 - 1.0,
        target_rect.x1 + 1.5,
        target_rect.y1 + 1.0,
    )
    annot = page.add_highlight_annot(padded)
    annot.set_colors(stroke=hl_rgb)
    annot.set_info(title="markval", content=tooltip)
    annot.update()

    label = item_id.strip()
    bw = max(9.6, 3.3 * len(label) + 3.2)
    bh = 6.6

    if badge_inside_left_of is not None and (padded.x0 - badge_inside_left_of.x0) >= bw + 2.5:
        bx0 = badge_inside_left_of.x0 + 1.8
        by0 = padded.y0 + (padded.height - bh) / 2.0
    else:
        left_probe = fitz.Rect(padded.x0 - bw - 1.4, padded.y0 + 1.0, padded.x0 - 0.6, padded.y1 - 1.0)
        right_probe = fitz.Rect(padded.x1 + 0.8, padded.y0 + 1.0, padded.x1 + bw + 1.8, padded.y1 - 1.0)
        if left_probe.x0 > 6.0 and not _probe_has_words(page, left_probe, word_rects):
            bx0 = padded.x0 - bw - 1.0
            by0 = padded.y0 + (padded.height - bh) / 2.0
        elif right_probe.x1 < page.rect.width - 6.0 and not _probe_has_words(page, right_probe, word_rects):
            bx0 = padded.x1 + 1.2
            by0 = padded.y0 + (padded.height - bh) / 2.0
        else:
            bx0 = max(4.0, padded.x1 - bw)
            by0 = max(4.0, padded.y0 - bh + 0.8)

    badge_rect = fitz.Rect(bx0, by0, bx0 + bw, by0 + bh)
    shape = page.new_shape()
    shape.draw_rect(badge_rect)
    shape.finish(color=fg_rgb, fill=bg_rgb, width=0.5)
    shape.commit(overlay=True)

    text_pt = fitz.Point(badge_rect.x0 + 1.5, badge_rect.y1 - 1.4)
    page.insert_text(text_pt, label, fontsize=4.9, fontname="helv", color=fg_rgb, overlay=True)

    return padded | badge_rect


def _save_crop_preview(page: fitz.Page, focus_rect: fitz.Rect, out_png: Path) -> Path:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    clip = fitz.Rect(
        max(0.0, focus_rect.x0 - 110.0),
        max(0.0, focus_rect.y0 - 38.0),
        min(page.rect.width, focus_rect.x1 + 110.0),
        min(page.rect.height, focus_rect.y1 + 38.0),
    )
    pix = page.get_pixmap(dpi=180, clip=clip, annots=True)
    pix.save(out_png)
    return out_png


def _scan_probe_cells(
    doc_probe: fitz.Document,
    color_key_to_row: dict[tuple[int, int, int], EvidenceRow],
) -> dict[str, tuple[int, fitz.Rect]]:
    """Scan probe PDF vector fills to map each unique RGB back to (page_idx, cell_rect)."""
    found_cells: dict[str, tuple[int, fitz.Rect]] = {}
    for p_idx in range(len(doc_probe)):
        for d in doc_probe[p_idx].get_drawings():
            fill = d.get("fill")
            if not fill or len(fill) < 3:
                continue
            rgb = (round(fill[0] * 255), round(fill[1] * 255), round(fill[2] * 255))
            erow = color_key_to_row.get(rgb)
            if erow is None:
                continue
            r = fitz.Rect(d["rect"])
            if erow.item_id in found_cells:
                prev_p, prev_r = found_cells[erow.item_id]
                if prev_p == p_idx:
                    r = prev_r | r
            found_cells[erow.item_id] = (p_idx, r)
    return found_cells


def render_marked_sheet_pdf(
    xlsx_path: Path,
    rows: list[EvidenceRow],
    out_pdf_path: Path,
    preview_dir: Path | None = None,
) -> tuple[int, list[Path], list[str]]:
    """Convert .xlsx via LibreOffice and highlight exact cells using the RGB color-probe technique."""
    soffice_bin = _find_soffice()
    warnings: list[str] = []
    previews: list[Path] = []

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        clean_xlsx = tmp_dir / "clean.xlsx"
        probe_xlsx = tmp_dir / "probe.xlsx"

        wb_clean = openpyxl.load_workbook(xlsx_path)
        _prepare_workbook_for_pdf(wb_clean)
        wb_clean.save(clean_xlsx)
        wb_clean.close()

        wb_probe = openpyxl.load_workbook(xlsx_path)
        _prepare_workbook_for_pdf(wb_probe)

        # Assign unique RGB marker (R=254, G=idx//250, B=(idx%250)+1) to each target cell
        color_key_to_row: dict[tuple[int, int, int], EvidenceRow] = {}
        for idx, erow in enumerate(rows):
            if not erow.sheet_name or not erow.cell_ref:
                continue
            if erow.sheet_name not in wb_probe.sheetnames:
                warnings.append(f"{erow.item_id}: シート '{erow.sheet_name}' が見つかりません")
                continue
            g_val = (idx // 250) % 256
            b_val = (idx % 250) + 1
            hex_color = f"FE{g_val:02X}{b_val:02X}"
            wb_probe[erow.sheet_name][erow.cell_ref].fill = PatternFill("solid", fgColor=hex_color)
            color_key_to_row[(254, g_val, b_val)] = erow

        wb_probe.save(probe_xlsx)
        wb_probe.close()

        clean_dir = tmp_dir / "out_clean"
        probe_dir = tmp_dir / "out_probe"
        clean_dir.mkdir()
        probe_dir.mkdir()

        clean_pdf = _convert_xlsx_to_pdf(clean_xlsx, clean_dir, soffice_bin)
        probe_pdf = _convert_xlsx_to_pdf(probe_xlsx, probe_dir, soffice_bin)

        with fitz.open(clean_pdf) as doc_clean, fitz.open(probe_pdf) as doc_probe:
            found_cells = _scan_probe_cells(doc_probe, color_key_to_row)
            placed = 0
            with progress_task("Highlighting sheet PDF", total=len(rows)) as task:
                for erow in rows:
                    loc = found_cells.get(erow.item_id)
                    if loc is None:
                        warnings.append(
                            f"{erow.item_id} ({erow.sheet_name}!{erow.cell_ref}): シートPDF上でセル座標を特定できませんでした"
                        )
                        task.advance(1)
                        continue
                    p_idx, cell_rect = loc
                    page = doc_clean[p_idx]

                    cell_words = page.get_text("words", clip=cell_rect)
                    if cell_words:
                        txt_rect = fitz.Rect(cell_words[0][:4])
                        for w in cell_words[1:]:
                            txt_rect |= fitz.Rect(w[:4])
                    else:
                        txt_rect = fitz.Rect(
                            cell_rect.x0 + 2.0, cell_rect.y0 + 2.0, cell_rect.x1 - 2.0, cell_rect.y1 - 2.0
                        )

                    tooltip = (
                        f"{erow.item_id} [{erow.status}] {erow.item_label} = {erow.sheet_value} {erow.unit} "
                        f"(出典: {erow.source_pdf} p.{erow.pdf_page})"
                    )
                    union_r = _draw_highlight_and_badge(
                        page,
                        txt_rect,
                        erow.item_id,
                        erow.status,
                        tooltip,
                        badge_inside_left_of=cell_rect,
                    )
                    placed += 1
                    if preview_dir is not None:
                        safe_id = erow.item_id.lstrip("#")
                        previews.append(_save_crop_preview(page, union_r, preview_dir / f"{safe_id}_sheet.png"))
                    task.advance(1)

            out_pdf_path.parent.mkdir(parents=True, exist_ok=True)
            doc_clean.save(out_pdf_path)

    return placed, previews, warnings


def _resolve_evidence_rects(
    page: fitz.Page,
    erow: EvidenceRow,
    *,
    ocr_client: YomitokuOcrClient | None,
    enable_ocr: bool,
) -> tuple[fitz.Rect | None, fitz.Rect | None]:
    """Use pre-extracted bounding boxes when available, falling back to text search only if absent."""
    parsed_val = parse_bbox(erow.value_bbox)
    if parsed_val is not None:
        val_rect = fitz.Rect(parsed_val)
        if not val_rect.is_empty and val_rect.intersects(page.rect):
            parsed_anchor = parse_bbox(erow.anchor_bbox)
            anchor_rect: fitz.Rect | None = None
            if parsed_anchor is not None:
                cand_anchor = fitz.Rect(parsed_anchor)
                if not cand_anchor.is_empty and cand_anchor.intersects(page.rect):
                    anchor_rect = cand_anchor
            return val_rect, anchor_rect

    return locate_evidence_rect(
        page,
        erow.anchor_text,
        erow.source_value_text,
        ocr_client=ocr_client,
        enable_ocr=enable_ocr,
    )


def render_marked_source_pdfs(
    rows: list[EvidenceRow],
    pdf_lookup: dict[str, Path],
    out_dir: Path,
    preview_dir: Path | None = None,
    *,
    ocr_client: YomitokuOcrClient | None = None,
    enable_ocr: bool = True,
) -> tuple[list[Path], list[Path], list[Path], int, dict[str, int], list[str]]:
    """Highlight matched values across all referenced source PDFs + build marked-pages excerpt PDFs."""
    active_ocr = ocr_client if ocr_client is not None else (YomitokuOcrClient() if enable_ocr else None)
    by_pdf: dict[str, list[EvidenceRow]] = {}
    warnings: list[str] = []
    for erow in rows:
        if erow.source_pdf and erow.pdf_page:
            by_pdf.setdefault(erow.source_pdf, []).append(erow)

    marked_pdfs: list[Path] = []
    excerpt_pdfs: list[Path] = []
    previews: list[Path] = []
    marks_by_out: dict[str, int] = {}
    placed = 0

    total_rows = sum(len(erows) for erows in by_pdf.values())
    with progress_task("Highlighting source PDFs", total=total_rows) as task:
        for pdf_name, erows in by_pdf.items():
            src_path = pdf_lookup.get(pdf_name) or pdf_lookup.get(Path(pdf_name).name)
            if src_path is None or not src_path.exists():
                warnings.append(f"出典PDF '{pdf_name}' が見つかりません")
                task.advance(len(erows))
                continue

            with fitz.open(src_path) as doc:
                touched_pages: set[int] = set()
                pdf_placed = 0

                for erow in erows:
                    assert erow.pdf_page is not None
                    p_idx = erow.pdf_page - 1
                    if not (0 <= p_idx < len(doc)):
                        warnings.append(f"{erow.item_id}: PDFページ範囲外 ({erow.pdf_page})")
                        task.advance(1)
                        continue
                    page = doc[p_idx]
                    val_rect, anchor_rect = _resolve_evidence_rects(
                        page,
                        erow,
                        ocr_client=active_ocr,
                        enable_ocr=enable_ocr,
                    )
                    if val_rect is None:
                        warnings.append(
                            f"{erow.item_id}: {pdf_name} p.{erow.pdf_page} 上で値 '{erow.source_value_text}' (anchor='{erow.anchor_text}') の座標が見つかりません"
                        )
                        task.advance(1)
                        continue

                    if anchor_rect is not None and not anchor_rect.intersects(val_rect):
                        sh = page.new_shape()
                        y_line = anchor_rect.y1 + 0.6
                        sh.draw_line(fitz.Point(anchor_rect.x0, y_line), fitz.Point(anchor_rect.x1, y_line))
                        fg_rgb, _ = _BADGE_COLORS.get(erow.status, _BADGE_COLORS["OK"])
                        sh.finish(color=fg_rgb, width=0.8, dashes="[2 1] 0")
                        sh.commit(overlay=True)

                    word_rects: list[fitz.Rect] | None = None
                    if not page.get_text("words") and active_ocr is not None and enable_ocr:
                        word_rects = [w.to_rect() for w in active_ocr.extract_page_words(page)]

                    tooltip = (
                        f"{erow.item_id} [{erow.status}] シート {erow.sheet_name}!{erow.cell_ref} "
                        f"({erow.item_label} = {erow.sheet_value})"
                    )
                    union_r = _draw_highlight_and_badge(
                        page,
                        val_rect,
                        erow.item_id,
                        erow.status,
                        tooltip,
                        word_rects=word_rects,
                    )
                    if anchor_rect is not None:
                        union_r = union_r | anchor_rect
                    touched_pages.add(p_idx)
                    placed += 1
                    pdf_placed += 1

                    if preview_dir is not None:
                        safe_id = erow.item_id.lstrip("#")
                        previews.append(_save_crop_preview(page, union_r, preview_dir / f"{safe_id}_source.png"))
                    task.advance(1)

                stem = src_path.stem
                out_full = out_dir / f"2_marked_{stem}.pdf"
                out_dir.mkdir(parents=True, exist_ok=True)
                doc.save(out_full)
                marked_pdfs.append(out_full)
                marks_by_out[str(out_full)] = pdf_placed

                if touched_pages:
                    with fitz.open() as ex_doc:
                        for p_idx in sorted(touched_pages):
                            ex_doc.insert_pdf(doc, from_page=p_idx, to_page=p_idx)
                        out_ex = out_dir / f"2_marked_{stem}_excerpt.pdf"
                        ex_doc.save(out_ex)
                    excerpt_pdfs.append(out_ex)

    return marked_pdfs, excerpt_pdfs, previews, placed, marks_by_out, warnings


def render_all_deliverables(
    xlsx_path: str | Path,
    rows: list[EvidenceRow],
    source_pdfs: Sequence[str | Path],
    out_dir: str | Path,
    with_previews: bool = True,
    *,
    ocr_client: YomitokuOcrClient | None = None,
    enable_ocr: bool = True,
) -> RenderSummary:
    """Generate Deliverable 1 (marked sheet PDF), Deliverable 2 (marked source PDFs), and crop previews."""
    xlsx_p = Path(xlsx_path).resolve()
    out_p = Path(out_dir).resolve()
    out_p.mkdir(parents=True, exist_ok=True)
    preview_dir = (out_p / "previews") if with_previews else None

    pdf_lookup: dict[str, Path] = {}
    for p in source_pdfs:
        rp = Path(p).resolve()
        pdf_lookup[rp.name] = rp
        pdf_lookup[str(p)] = rp

    summary = RenderSummary()
    out_sheet_pdf = out_p / f"1_marked_{xlsx_p.stem}.pdf"
    s_placed, s_prevs, s_warns = render_marked_sheet_pdf(xlsx_p, rows, out_sheet_pdf, preview_dir=preview_dir)
    summary.marked_sheet_pdf = out_sheet_pdf
    summary.sheet_marks_placed = s_placed
    summary.preview_images.extend(s_prevs)
    summary.warnings.extend(s_warns)

    m_pdfs, ex_pdfs, src_prevs, src_placed, marks_by_out, src_warns = render_marked_source_pdfs(
        rows,
        pdf_lookup,
        out_p,
        preview_dir=preview_dir,
        ocr_client=ocr_client,
        enable_ocr=enable_ocr,
    )
    summary.marked_source_pdfs = m_pdfs
    summary.marked_excerpt_pdfs = ex_pdfs
    summary.source_marks_placed = src_placed
    summary.marks_by_source_pdf = marks_by_out
    summary.preview_images.extend(src_prevs)
    summary.warnings.extend(src_warns)

    return summary
