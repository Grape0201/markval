"""Per-literature curated JSON library: draft generation, load/save, and candidate lookup."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import pymupdf as fitz

from .models import (
    CuratedRecord,
    PdfCandidate,
    SheetInputCell,
    SourceLibraryDoc,
    dedupe_candidates,
)
from .pdf_search import LineEntry, PdfCorpusIndex
from .text_utils import (
    COMMON_UNANCHORED_NUMBERS,
    canonical_nuclide,
    extract_anchors_from_label,
    match_numeric_with_scales,
    normalize_compact,
)

DEFAULT_LIB_DIR = Path("library")
_logger = logging.getLogger(__name__)


def library_json_path(pdf_name_or_path: str | Path, lib_dir: str | Path = DEFAULT_LIB_DIR) -> Path:
    stem = Path(pdf_name_or_path).stem
    return Path(lib_dir) / f"{stem}.json"


def compute_pdf_sha256(pdf_path: Path) -> str:
    h = hashlib.sha256()
    with pdf_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _infer_category(meta_text: str, stem: str) -> str:
    combined = f"{stem} {meta_text}"
    if "107" in combined:
        return "ICRP Pub.107"
    if "116" in combined:
        return "ICRP Pub.116"
    if "数量等を定める" in combined or "suryo" in stem.lower():
        return "数量告示"
    return stem


def _rect_to_list(rect: fitz.Rect | None) -> list[float] | None:
    if rect is None:
        return None
    return [round(rect.x0, 2), round(rect.y0, 2), round(rect.x1, 2), round(rect.y1, 2)]


def _detect_row_anchor(
    line: LineEntry,
    l_idx: int,
    category: str,
    last_nuc: tuple[int, str, str, fitz.Rect] | None,
) -> tuple[str, str, fitz.Rect | None, tuple[int, str, str, fitz.Rect] | None]:
    for w in line.words[:3]:
        nuc = canonical_nuclide(w.norm)
        if nuc is not None:
            return nuc, w.norm, w.rect, (l_idx, nuc, w.norm, w.rect)

    w0 = line.words[0]
    if w0.num is not None and "116" in category:
        return w0.norm, w0.norm, w0.rect, last_nuc
    if last_nuc is not None and 0 < l_idx - last_nuc[0] <= 3:
        return last_nuc[1], last_nuc[2], last_nuc[3], last_nuc
    if w0.num is None and len(w0.norm) >= 2:
        return w0.norm, w0.norm, w0.rect, last_nuc
    return "", "", None, last_nuc


def build_library_draft(pdf_path: str | Path) -> SourceLibraryDoc:
    """Mechanically extract an initial curated library draft from a reference PDF."""
    path = Path(pdf_path).resolve()
    index = PdfCorpusIndex([path])
    pages = index.pages_by_pdf.get(path.name, [])
    meta = index.doc_meta_by_pdf.get(path.name, "")
    category = _infer_category(meta, path.stem)

    records: list[CuratedRecord] = []
    rec_seq = 1

    for pg in pages:
        last_nuc: tuple[int, str, str, fitz.Rect] | None = None
        for l_idx, line in enumerate(pg.lines):
            if not line.words:
                continue

            row_anchor, raw_anchor, anchor_rect, last_nuc = _detect_row_anchor(line, l_idx, category, last_nuc)
            for ws in pg.num_spans:
                if ws.line_idx != l_idx:
                    continue
                if anchor_rect is not None and ws.rect == anchor_rect:
                    continue
                records.append(
                    CuratedRecord(
                        id=f"rec_{rec_seq:05d}",
                        pdf_page=pg.pdf_page,
                        doc_page=pg.doc_page,
                        section=pg.section_hint,
                        anchor_text=row_anchor,
                        raw_anchor=raw_anchor,
                        source_token=ws.norm,
                        numeric_value=ws.num,
                        anchor_bbox=_rect_to_list(anchor_rect),
                        value_bbox=_rect_to_list(ws.rect),
                        origin="auto",
                        verified=False,
                    )
                )
                rec_seq += 1

    return SourceLibraryDoc(
        schema_version=1,
        source_pdf=path.name,
        pdf_path=str(path),
        pdf_sha256=compute_pdf_sha256(path),
        total_pages=len(pages),
        category=category,
        records=records,
    )


def save_library_doc(doc: SourceLibraryDoc, lib_dir: str | Path = DEFAULT_LIB_DIR) -> Path:
    out_path = library_json_path(doc.source_pdf, lib_dir)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
    return out_path


def load_library_doc(
    pdf_path: str | Path,
    lib_dir: str | Path = DEFAULT_LIB_DIR,
    auto_create: bool = False,
) -> SourceLibraryDoc | None:
    json_path = library_json_path(pdf_path, lib_dir)
    if json_path.exists():
        return SourceLibraryDoc.model_validate_json(json_path.read_text(encoding="utf-8"))
    if auto_create:
        doc = build_library_draft(pdf_path)
        save_library_doc(doc, lib_dir)
        return doc
    return None


def load_all_libraries(lib_dir: str | Path = DEFAULT_LIB_DIR) -> dict[str, SourceLibraryDoc]:
    d = Path(lib_dir)
    if not d.exists():
        return {}
    out: dict[str, SourceLibraryDoc] = {}
    for p in sorted(d.glob("*.json")):
        try:
            doc = SourceLibraryDoc.model_validate_json(p.read_text(encoding="utf-8"))
            out[doc.source_pdf] = doc
        except (OSError, ValueError) as exc:
            _logger.warning("Skipping invalid library file %s: %s", p, exc)
    return out


def search_libraries_for_cell(
    cell: SheetInputCell,
    libs: dict[str, SourceLibraryDoc],
    max_results: int = 6,
) -> list[PdfCandidate]:
    """Search curated per-literature JSON records, surfacing verified flags and human notes."""
    if not libs:
        return []

    cell_ctx = f"{cell.row_label} {cell.col_label} {cell.context_note}"
    ctx_cmp = normalize_compact(cell_ctx)
    anchors = extract_anchors_from_label(cell_ctx)
    anchor_nucs = {nuc for a in anchors if (nuc := canonical_nuclide(a))}
    anchor_cmps = {normalize_compact(a) for a in anchors}
    target_num = cell.numeric_value
    u_cmp = normalize_compact(f"{cell.unit} {cell.col_label}")

    scored: list[tuple[float, PdfCandidate]] = []
    for pdf_name, doc in libs.items():
        hint_tokens = (normalize_compact(Path(pdf_name).stem), normalize_compact(doc.category))
        src_bonus = 40.0 if any(len(tok) >= 3 and tok in ctx_cmp for tok in hint_tokens) else 0.0

        for rec in doc.records:
            rec_nuc = canonical_nuclide(rec.anchor_text) or canonical_nuclide(rec.raw_anchor)
            rec_anc_cmp = normalize_compact(rec.anchor_text)
            anchor_hit = bool((rec_nuc and rec_nuc in anchor_nucs) or (rec_anc_cmp and rec_anc_cmp in anchor_cmps))

            matched = (
                match_numeric_with_scales(rec.numeric_value, target_num)
                if target_num is not None and rec.numeric_value is not None
                else None
            )
            best_rel, scale_tag = matched if matched is not None else (None, "")

            if not anchor_hit and best_rel is None:
                continue
            if not anchor_hit and anchors and rec.numeric_value in COMMON_UNANCHORED_NUMBERS:
                continue

            score = src_bonus + (35.0 if rec.verified else 0.0) + (190.0 if anchor_hit else 0.0)
            if best_rel is not None:
                is_exact = best_rel <= 1e-4
                score += (125.0 if is_exact else 100.0) - best_rel * 500.0 - (15.0 if scale_tag else 0.0)
                kind = ("anchor+" if anchor_hit else "") + ("exact_num" if is_exact else "approx_num")
                if scale_tag:
                    kind = f"{kind}({scale_tag})"
            else:
                kind = "curated_anchor_row"
                score += 130.0

            if rec.quantity and normalize_compact(rec.quantity) in ctx_cmp:
                score += 35.0
            if rec.unit and normalize_compact(rec.unit) in u_cmp:
                score += 20.0
            if rec.notes:
                score += 10.0

            parts = [
                f"[{rec.anchor_text or rec.raw_anchor}]",
                f"{rec.quantity}: {rec.source_token} {rec.unit}".strip(),
            ]
            if rec.verified:
                parts.append("[確定済み]")
            if rec.notes:
                parts.append(f"[備考: {rec.notes}]")

            scored.append(
                (
                    score,
                    PdfCandidate(
                        cand_id="",
                        pdf_name=pdf_name,
                        pdf_path=doc.pdf_path or str(Path(pdf_name).resolve()),
                        pdf_page=rec.pdf_page,
                        doc_page=rec.doc_page,
                        section_hint=rec.section,
                        anchor_text=rec.anchor_text or rec.raw_anchor,
                        matched_token=rec.source_token,
                        line_snippet=" | ".join(p for p in parts if p)[:280],
                        numeric_value=rec.numeric_value,
                        match_kind=kind,
                        rel_error=round(best_rel, 6) if best_rel is not None else None,
                    ),
                )
            )

    scored.sort(key=lambda item: item[0], reverse=True)
    return dedupe_candidates([cand for _, cand in scored], max_results)
