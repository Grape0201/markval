"""Per-literature curated JSON library: draft generation, load/save, and candidate lookup."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pymupdf as fitz

from .models import CuratedRecord, PdfCandidate, SheetInputCell, SourceLibraryDoc
from .pdf_search import (
    PdfCorpusIndex,
    canonical_nuclide,
    extract_anchors_from_label,
    normalize_compact,
)

DEFAULT_LIB_DIR = Path("library")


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
        # Track active nuclide anchor across up to 3 lines for daughter-nuclide blocks
        last_nuc: tuple[int, str, str, fitz.Rect] | None = None

        for l_idx, line in enumerate(pg.lines):
            if not line.words:
                continue

            # Detect row anchor on this line
            row_anchor = ""
            raw_anchor = ""
            anchor_rect: fitz.Rect | None = None

            for w in line.words[:3]:
                nuc = canonical_nuclide(w.norm)
                if nuc is not None:
                    row_anchor = nuc
                    raw_anchor = w.norm
                    anchor_rect = w.rect
                    last_nuc = (l_idx, row_anchor, raw_anchor, w.rect)
                    break

            if not row_anchor:
                w0 = line.words[0]
                if w0.num is not None and "116" in category:
                    row_anchor = w0.norm
                    raw_anchor = w0.norm
                    anchor_rect = w0.rect
                elif last_nuc is not None and 0 < l_idx - last_nuc[0] <= 3:
                    row_anchor = last_nuc[1]
                    raw_anchor = last_nuc[2]
                    anchor_rect = last_nuc[3]
                elif w0.num is None and len(w0.norm) >= 2:
                    row_anchor = w0.norm
                    raw_anchor = w0.norm
                    anchor_rect = w0.rect

            line_nums = [ws for ws in pg.num_spans if ws.line_idx == l_idx]
            for ws in line_nums:
                # Skip row's own energy key token as a value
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
                        quantity="",
                        source_token=ws.norm,
                        numeric_value=ws.num,
                        unit="",
                        anchor_bbox=_rect_to_list(anchor_rect),
                        value_bbox=_rect_to_list(ws.rect),
                        notes="",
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
            import logging

            logging.getLogger(__name__).warning("Skipping invalid library file %s: %s", p, exc)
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
    anchor_nucs = {canonical_nuclide(a) for a in anchors if canonical_nuclide(a)}
    anchor_cmps = {normalize_compact(a) for a in anchors}
    target_num = cell.numeric_value
    u_cmp = normalize_compact(f"{cell.unit} {cell.col_label}")

    scales: list[tuple[float, str]] = [
        (1.0, ""),
        (0.01, "%→ratio"),
        (100.0, "ratio→%"),
        (1000.0, "MeV→keV/k→base"),
        (0.001, "keV→MeV/base→k"),
        (1e-6, "base→M"),
        (1e6, "M→base"),
        (1e-9, "base→G"),
        (1e9, "G→base"),
    ]

    scored: list[tuple[float, PdfCandidate]] = []
    for pdf_name, doc in libs.items():
        cat_cmp = normalize_compact(f"{doc.category} {Path(pdf_name).stem}")
        src_bonus = 40.0 if (cat_cmp and any(tok in ctx_cmp for tok in (normalize_compact(Path(pdf_name).stem), normalize_compact(doc.category)) if len(tok) >= 3)) else 0.0

        for rec in doc.records:
            rec_nuc = canonical_nuclide(rec.anchor_text) or canonical_nuclide(rec.raw_anchor)
            rec_anc_cmp = normalize_compact(rec.anchor_text)
            anchor_hit = bool(
                (rec_nuc and rec_nuc in anchor_nucs)
                or (rec_anc_cmp and rec_anc_cmp in anchor_cmps)
            )

            best_rel: float | None = None
            scale_tag = ""
            if target_num is not None and rec.numeric_value is not None:
                for mult, s_tag in scales:
                    denom = max(abs(target_num), 1e-30)
                    rel = abs(rec.numeric_value * mult - target_num) / denom
                    if rel <= 0.015 and (best_rel is None or rel < best_rel):
                        best_rel = rel
                        scale_tag = s_tag

            if not anchor_hit and best_rel is None:
                continue
            if not anchor_hit and anchors and rec.numeric_value in (0.0, 1.0, 2.0, 10.0, 100.0, 1e3, 1e4, 1e5, 1e6, 1e7):
                continue

            score = src_bonus
            if rec.verified:
                score += 35.0
            if anchor_hit:
                score += 190.0
            if best_rel is not None:
                is_exact = best_rel <= 1e-4
                score += (125.0 if is_exact else 100.0) - best_rel * 500.0
                if scale_tag:
                    score -= 15.0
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
            snippet = " | ".join(p for p in parts if p)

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
                        line_snippet=snippet[:280],
                        numeric_value=rec.numeric_value,
                        match_kind=kind,
                        rel_error=round(best_rel, 6) if best_rel is not None else None,
                    ),
                )
            )

    scored.sort(key=lambda item: item[0], reverse=True)
    out: list[PdfCandidate] = []
    seen: set[tuple[str, int, str, str]] = set()
    for _, cand in scored:
        k = (cand.pdf_name, cand.pdf_page, cand.anchor_text, cand.matched_token)
        if k in seen:
            continue
        seen.add(k)
        cand.cand_id = f"C{len(out) + 1}"
        out.append(cand)
        if len(out) >= max_results:
            break
    return out
