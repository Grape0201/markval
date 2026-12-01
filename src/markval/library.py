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
from .pdf_search import IndexedPage, LineEntry, PdfCorpusIndex
from .systemone import (
    DEFAULT_SYSTEMONE_BASE_URL,
    LineContextItem,
    SystemOneFilter,
)
from .text_utils import (
    COMMON_UNANCHORED_NUMBERS,
    canonical_nuclide,
    extract_anchors_from_label,
    match_numeric_with_scales,
    normalize_compact,
)
from .yomitoku_ocr import YomitokuOcrClient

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
    del meta_text
    return stem


def _rect_to_list(rect: fitz.Rect | None) -> list[float] | None:
    if rect is None:
        return None
    return [round(rect.x0, 2), round(rect.y0, 2), round(rect.x1, 2), round(rect.y1, 2)]


def _detect_row_anchor(
    line: LineEntry,
    l_idx: int,
    row_num_count: int,
    last_anchor: tuple[int, str, str, fitz.Rect] | None,
) -> tuple[str, str, fitz.Rect | None, tuple[int, str, str, fitz.Rect] | None]:
    for w in line.words[:3]:
        nuc = canonical_nuclide(w.norm)
        if nuc is not None:
            return nuc, w.norm, w.rect, (l_idx, nuc, w.norm, w.rect)

    w0 = line.words[0]
    if w0.num is None and len(w0.norm) >= 2:
        return w0.norm, w0.norm, w0.rect, (l_idx, w0.norm, w0.norm, w0.rect)
    if w0.num is not None and row_num_count >= 2:
        return w0.norm, w0.norm, w0.rect, last_anchor
    if last_anchor is not None and 0 < l_idx - last_anchor[0] <= 3:
        return last_anchor[1], last_anchor[2], last_anchor[3], last_anchor
    return "", "", None, last_anchor


def _resolve_systemone_filter(
    *,
    systemone_filter: SystemOneFilter | None = None,
    systemone_model: str | None = None,
    systemone_base_url: str = DEFAULT_SYSTEMONE_BASE_URL,
    systemone_api_key: str | None = None,
    systemone_threshold: float = 0.5,
    systemone_concurrency: int = 4,
) -> SystemOneFilter | None:
    if systemone_filter is not None:
        return systemone_filter
    model = (systemone_model or "").strip()
    if not model:
        return None
    return SystemOneFilter(
        model=model,
        base_url=systemone_base_url,
        api_key=systemone_api_key,
        threshold=systemone_threshold,
        concurrency=systemone_concurrency,
    )


def build_library_draft(
    pdf_path: str | Path,
    *,
    systemone_filter: SystemOneFilter | None = None,
    systemone_model: str | None = None,
    systemone_base_url: str = DEFAULT_SYSTEMONE_BASE_URL,
    systemone_api_key: str | None = None,
    systemone_threshold: float = 0.5,
    systemone_concurrency: int = 4,
    ocr_client: YomitokuOcrClient | None = None,
    enable_ocr: bool = True,
) -> SourceLibraryDoc:
    """Mechanically extract an initial curated library draft, optionally filtered by a System One model."""
    path = Path(pdf_path).resolve()
    index = PdfCorpusIndex([path], ocr_client=ocr_client, enable_ocr=enable_ocr)
    pages = index.pages_by_pdf.get(path.name, [])
    meta = index.doc_meta_by_pdf.get(path.name, "")
    category = _infer_category(meta, path.stem)

    s1_filter = _resolve_systemone_filter(
        systemone_filter=systemone_filter,
        systemone_model=systemone_model,
        systemone_base_url=systemone_base_url,
        systemone_api_key=systemone_api_key,
        systemone_threshold=systemone_threshold,
        systemone_concurrency=systemone_concurrency,
    )

    staged: list[tuple[tuple[int, int], CuratedRecord]] = []
    line_items: list[LineContextItem] = []

    for pg in pages:
        last_anchor: tuple[int, str, str, fitz.Rect] | None = None
        for l_idx, line in enumerate(pg.lines):
            if not line.words:
                continue

            row_spans = [ws for ws in pg.num_spans if ws.line_idx == l_idx]
            row_anchor, raw_anchor, anchor_rect, last_anchor = _detect_row_anchor(
                line, l_idx, len(row_spans), last_anchor
            )
            line_recs: list[CuratedRecord] = []
            for ws in row_spans:
                if anchor_rect is not None and ws.rect == anchor_rect:
                    continue
                rec = CuratedRecord(
                    id="",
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
                line_recs.append(rec)

            if not line_recs:
                continue

            key = (pg.pdf_page, l_idx)
            for rec in line_recs:
                staged.append((key, rec))

            if s1_filter is not None:
                prev_txt = pg.lines[l_idx - 1].text if l_idx > 0 else ""
                next_txt = pg.lines[l_idx + 1].text if l_idx + 1 < len(pg.lines) else ""
                line_items.append(
                    LineContextItem(
                        key=key,
                        pdf_name=path.name,
                        pdf_page=pg.pdf_page,
                        section_hint=pg.section_hint,
                        prev_line=prev_txt,
                        target_line=line.text,
                        next_line=next_txt,
                        anchor_text=row_anchor or raw_anchor,
                        sample_tokens=[r.source_token for r in line_recs],
                    )
                )

    if s1_filter is not None and line_items:
        kept_keys = s1_filter.filter_keys(line_items)
        staged = [(k, r) for k, r in staged if k in kept_keys]

    records = [
        rec.model_copy(update={"id": f"rec_{idx:05d}"})
        for idx, (_, rec) in enumerate(staged, start=1)
    ]

    return SourceLibraryDoc(
        schema_version=1,
        source_pdf=path.name,
        pdf_path=str(path),
        pdf_sha256=compute_pdf_sha256(path),
        total_pages=len(pages),
        category=category,
        records=records,
    )


def _match_page_line(pg: IndexedPage, rec: CuratedRecord) -> tuple[int, LineEntry] | None:
    if rec.value_bbox and len(rec.value_bbox) == 4:
        y0 = rec.value_bbox[1]
        best: tuple[float, int, LineEntry] | None = None
        for idx, line in enumerate(pg.lines):
            dist = abs(line.y0 - y0)
            if dist <= 6.0 and (best is None or dist < best[0]):
                best = (dist, idx, line)
        if best is not None:
            return best[1], best[2]
    return None


def filter_library_doc(
    doc: SourceLibraryDoc,
    pdf_path: str | Path | None = None,
    *,
    systemone_filter: SystemOneFilter | None = None,
    systemone_model: str | None = None,
    systemone_base_url: str = DEFAULT_SYSTEMONE_BASE_URL,
    systemone_api_key: str | None = None,
    systemone_threshold: float = 0.5,
    systemone_concurrency: int = 4,
    ocr_client: YomitokuOcrClient | None = None,
    enable_ocr: bool = True,
) -> SourceLibraryDoc:
    """Filter noisy auto-extracted records in an existing library doc using a System One model.

    Records with `verified=True` or `origin != "auto"` are always preserved.
    """
    s1_filter = _resolve_systemone_filter(
        systemone_filter=systemone_filter,
        systemone_model=systemone_model,
        systemone_base_url=systemone_base_url,
        systemone_api_key=systemone_api_key,
        systemone_threshold=systemone_threshold,
        systemone_concurrency=systemone_concurrency,
    )
    if s1_filter is None:
        return doc

    pages_by_num: dict[int, IndexedPage] = {}
    resolved_pdf = Path(pdf_path).resolve() if pdf_path else (Path(doc.pdf_path) if doc.pdf_path else None)
    if resolved_pdf is not None and resolved_pdf.exists():
        idx = PdfCorpusIndex([resolved_pdf], ocr_client=ocr_client, enable_ocr=enable_ocr)
        for pg in idx.pages_by_pdf.get(resolved_pdf.name, []):
            pages_by_num[pg.pdf_page] = pg

    groups: dict[tuple[int, int], list[CuratedRecord]] = {}
    line_items: dict[tuple[int, int], LineContextItem] = {}

    for rec_idx, rec in enumerate(doc.records):
        if rec.verified or rec.origin != "auto":
            continue
        pg = pages_by_num.get(rec.pdf_page)
        matched_line = _match_page_line(pg, rec) if pg is not None else None
        if matched_line is not None and pg is not None:
            l_idx, line = matched_line
            key = (rec.pdf_page, l_idx)
            prev_txt = pg.lines[l_idx - 1].text if l_idx > 0 else ""
            next_txt = pg.lines[l_idx + 1].text if l_idx + 1 < len(pg.lines) else ""
            target_txt = line.text
            sec_hint = rec.section or pg.section_hint
        else:
            y_bucket = round(rec.value_bbox[1] * 2) if rec.value_bbox and len(rec.value_bbox) == 4 else -rec_idx - 1
            key = (rec.pdf_page, y_bucket)
            prev_txt = ""
            next_txt = ""
            target_txt = f"{rec.raw_anchor or rec.anchor_text} {rec.source_token}".strip()
            sec_hint = rec.section

        groups.setdefault(key, []).append(rec)
        if key not in line_items:
            line_items[key] = LineContextItem(
                key=key,
                pdf_name=doc.source_pdf,
                pdf_page=rec.pdf_page,
                section_hint=sec_hint,
                prev_line=prev_txt,
                target_line=target_txt,
                next_line=next_txt,
                anchor_text=rec.anchor_text or rec.raw_anchor,
                sample_tokens=[],
            )

    if not line_items:
        return doc

    enriched_items = [
        LineContextItem(
            key=it.key,
            pdf_name=it.pdf_name,
            pdf_page=it.pdf_page,
            section_hint=it.section_hint,
            prev_line=it.prev_line,
            target_line=it.target_line,
            next_line=it.next_line,
            anchor_text=it.anchor_text,
            sample_tokens=[r.source_token for r in groups[it.key]],
        )
        for it in line_items.values()
    ]
    kept_keys = s1_filter.filter_keys(enriched_items)
    kept_auto_ids = {id(r) for k in kept_keys for r in groups[k]}

    filtered_records = [
        rec
        for rec in doc.records
        if rec.verified or rec.origin != "auto" or id(rec) in kept_auto_ids
    ]
    return doc.model_copy(update={"records": filtered_records})


def save_library_doc(doc: SourceLibraryDoc, lib_dir: str | Path = DEFAULT_LIB_DIR) -> Path:
    out_path = library_json_path(doc.source_pdf, lib_dir)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
    return out_path


def load_library_doc(
    pdf_path: str | Path,
    lib_dir: str | Path = DEFAULT_LIB_DIR,
    auto_create: bool = False,
    *,
    systemone_model: str | None = None,
    systemone_base_url: str = DEFAULT_SYSTEMONE_BASE_URL,
    systemone_api_key: str | None = None,
    systemone_threshold: float = 0.5,
    ocr_client: YomitokuOcrClient | None = None,
    enable_ocr: bool = True,
) -> SourceLibraryDoc | None:
    json_path = library_json_path(pdf_path, lib_dir)
    if json_path.exists():
        return SourceLibraryDoc.model_validate_json(json_path.read_text(encoding="utf-8"))
    if auto_create:
        doc = build_library_draft(
            pdf_path,
            systemone_model=systemone_model,
            systemone_base_url=systemone_base_url,
            systemone_api_key=systemone_api_key,
            systemone_threshold=systemone_threshold,
            ocr_client=ocr_client,
            enable_ocr=enable_ocr,
        )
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
    anchors = extract_anchors_from_label(cell.row_label.strip() or cell.col_label.strip())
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
