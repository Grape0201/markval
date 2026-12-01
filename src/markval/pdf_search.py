"""Deterministic PDF indexing, numeric/anchor reverse lookup, and exact bounding-box location."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf as fitz

from .models import (
    CuratedRecord,
    PdfCandidate,
    SheetInputCell,
    SourceLibraryDoc,
    dedupe_candidates,
)
from .progress import progress_task
from .text_utils import (
    BASE_NUMERIC_SCALES,
    COMMON_UNANCHORED_NUMBERS,
    canonical_nuclide,
    extract_anchors_from_label,
    match_numeric_with_scales,
    normalize_compact,
    normalize_text,
    parse_pdf_number,
    strip_trailing_footnote,
)
from .yomitoku_ocr import YomitokuOcrClient

__all__ = [
    "IndexedPage",
    "LineEntry",
    "PdfCorpusIndex",
    "WordSpan",
    "detect_line_anchor",
    "extract_page_lines",
    "locate_evidence_rect",
    "rect_to_bbox",
]

_SECTION_RE = re.compile(
    r"^((?:別表|付表|表)\s*(?:第\s*[一二三四五六七八九十0-9]+|[A-Z0-9.．\-]+)[^\n]*|Table\s+[A-Z0-9.\-]+[^\n]*|第\s*[一二三四五六七八九十0-9]+\s*[章節条][^\n]*|\d+(?:\.\d+)+\s+[^\n]+)",
    re.IGNORECASE,
)
_ROMAN_OR_INT_RE = re.compile(r"^([ivxlcdm]+|\d{1,4})$", re.IGNORECASE)
_META_TOKEN_RE = re.compile(r"[A-Za-z0-9]{2,}|[ァ-ヶー]{2,}|[一-龥]{2,}")


@dataclass
class WordSpan:
    rect: fitz.Rect
    text: str
    norm: str
    num: float | None
    line_idx: int


@dataclass
class LineEntry:
    y0: float
    y1: float
    text: str
    norm_compact: str
    words: list[WordSpan] = field(default_factory=list)


@dataclass
class IndexedPage:
    pdf_page: int  # 1-based
    doc_page: str
    section_hint: str
    lines: list[LineEntry]
    num_spans: list[WordSpan]


def _cluster_word_boxes(
    raw_items: list[tuple[fitz.Rect, str]],
    *,
    match_center_y: bool = False,
) -> list[LineEntry]:
    words_sorted = sorted(raw_items, key=lambda item: (round(item[0].y0 / 3.5), item[0].x0))

    lines: list[LineEntry] = []
    for rect, txt in words_sorted:
        same_line = False
        if lines:
            prev = lines[-1]
            if abs(rect.y0 - prev.y0) <= 4.0:
                same_line = True
            elif match_center_y:
                cy = (rect.y0 + rect.y1) * 0.5
                p_cy = (prev.y0 + prev.y1) * 0.5
                if abs(cy - p_cy) <= 4.0:
                    same_line = True
        if same_line:
            line = lines[-1]
            line.y0 = min(line.y0, rect.y0)
            line.y1 = max(line.y1, rect.y1)
        else:
            line = LineEntry(y0=rect.y0, y1=rect.y1, text="", norm_compact="")
            lines.append(line)
        l_idx = len(lines) - 1
        line.words.append(
            WordSpan(rect=rect, text=txt, norm=normalize_text(txt), num=parse_pdf_number(txt), line_idx=l_idx)
        )

    for line in lines:
        line.words.sort(key=lambda ws: ws.rect.x0)
        line.text = " ".join(ws.text for ws in line.words)
        line.norm_compact = normalize_compact(line.text)

    return lines


def extract_page_lines(
    page: fitz.Page,
    *,
    ocr_client: YomitokuOcrClient | None = None,
    enable_ocr: bool = True,
) -> list[LineEntry]:
    """Cluster page words into lines, falling back to Yomitoku OCR when a page has no embedded text."""
    raw_words = page.get_text("words")
    if raw_words:
        return _cluster_word_boxes([(fitz.Rect(w[0], w[1], w[2], w[3]), str(w[4])) for w in raw_words])
    if not enable_ocr:
        return []
    client = ocr_client if ocr_client is not None else YomitokuOcrClient()
    ocr_words = client.extract_page_words(page)
    if not ocr_words:
        return []
    return _cluster_word_boxes([(w.to_rect(), w.text) for w in ocr_words], match_center_y=True)


def _extract_num_spans(lines: list[LineEntry]) -> list[WordSpan]:
    """Extract numeric spans from lines, joining split scientific / '×10' tokens."""
    num_spans: list[WordSpan] = []
    for l_idx, line in enumerate(lines):
        i = 0
        n_w = len(line.words)
        while i < n_w:
            ws = line.words[i]
            merged_span: WordSpan | None = None
            merged_len = 1
            for span_len in (4, 3, 2):
                if i + span_len > n_w:
                    continue
                sub = line.words[i : i + span_len]
                if not all(sub[k + 1].rect.x0 - sub[k].rect.x1 < 8.0 for k in range(span_len - 1)):
                    continue
                joined = "".join(s.norm for s in sub)
                if "e" not in joined.lower() and "×10" not in joined and "x10" not in joined.lower():
                    continue
                val = parse_pdf_number(joined)
                if val is not None:
                    u_rect = sub[0].rect
                    for s in sub[1:]:
                        u_rect = u_rect | s.rect
                    merged_span = WordSpan(
                        rect=u_rect,
                        text="".join(s.text for s in sub),
                        norm=joined,
                        num=val,
                        line_idx=l_idx,
                    )
                    merged_len = span_len
                    break
            if merged_span is not None:
                num_spans.append(merged_span)
                i += merged_len
            else:
                if ws.num is not None:
                    num_spans.append(ws)
                i += 1
    return num_spans


def _union_rects(words: list[WordSpan]) -> fitz.Rect:
    rect = words[0].rect
    for w in words[1:]:
        rect = rect | w.rect
    return rect


def rect_to_bbox(rect: fitz.Rect | None) -> list[float] | None:
    """Convert a PyMuPDF Rect into rounded [x0, y0, x1, y1] coordinates."""
    if rect is None:
        return None
    return [round(rect.x0, 2), round(rect.y0, 2), round(rect.x1, 2), round(rect.y1, 2)]


def detect_line_anchor(
    lines: Sequence[LineEntry],
    line_idx: int,
    *,
    row_num_count: int = 0,
    exclude_rect: fitz.Rect | None = None,
) -> tuple[str, str, fitz.Rect | None]:
    """Infer (anchor_text, raw_anchor, anchor_rect) for a line, looking up to 3 lines above when needed."""
    if not (0 <= line_idx < len(lines)):
        return "", "", None
    line = lines[line_idx]
    if not line.words:
        return "", "", None

    for w in line.words[:3]:
        if exclude_rect is not None and w.rect == exclude_rect:
            continue
        nuc = canonical_nuclide(w.norm)
        if nuc is not None:
            return nuc, w.norm, w.rect

    for w in line.words[:2]:
        if exclude_rect is not None and w.rect == exclude_rect:
            continue
        if w.num is not None:
            break
        if len(w.norm) >= 2:
            return w.norm, w.norm, w.rect

    w0 = line.words[0]
    if (exclude_rect is None or w0.rect != exclude_rect) and w0.num is not None and row_num_count >= 2:
        return w0.norm, w0.norm, w0.rect

    for prev_idx in range(line_idx - 1, max(-1, line_idx - 4), -1):
        prev = lines[prev_idx]
        if not prev.words:
            continue
        for w in prev.words[:3]:
            nuc = canonical_nuclide(w.norm)
            if nuc is not None:
                return nuc, w.norm, w.rect
        pw0 = prev.words[0]
        if pw0.num is None and len(pw0.norm) >= 2:
            return pw0.norm, pw0.norm, pw0.rect

    return "", "", None


def _scales_for_unit_text(u_raw: str) -> list[tuple[float, str]]:
    scales = list(BASE_NUMERIC_SCALES)
    if re.search(r"(?:^|[^A-Za-z])(?:M|mega)[A-Za-z]", u_raw) or "百万" in u_raw:
        scales.extend([(1e-6, "base→M"), (1e6, "M→base")])
    if re.search(r"(?:^|[^A-Za-z])(?:G|giga)[A-Za-z]", u_raw) or "十億" in u_raw:
        scales.extend([(1e-9, "base→G"), (1e9, "G→base")])
    return scales


class PdfCorpusIndex:
    """Fast in-memory index across one or more reference PDFs and optional curated libraries."""

    def __init__(
        self,
        pdf_paths: Sequence[str | Path],
        *,
        libraries: Mapping[str, SourceLibraryDoc] | None = None,
        ocr_client: YomitokuOcrClient | None = None,
        enable_ocr: bool = True,
    ) -> None:
        self.enable_ocr = enable_ocr
        self.ocr_client = ocr_client if ocr_client is not None else (YomitokuOcrClient() if enable_ocr else None)
        self.pages_by_pdf: dict[str, list[IndexedPage]] = {}
        self.path_by_name: dict[str, Path] = {}
        self.doc_meta_by_pdf: dict[str, str] = {}
        for p in pdf_paths:
            path = Path(p).resolve()
            self.path_by_name[path.name] = path
            pages, meta = self._index_pdf(path)
            self.pages_by_pdf[path.name] = pages
            self.doc_meta_by_pdf[path.name] = meta
        if libraries:
            self.libraries: dict[str, SourceLibraryDoc] = {
                k: v for k, v in libraries.items() if not self.path_by_name or k in self.path_by_name
            }
        else:
            self.libraries = {}

    def _index_pdf(self, path: Path) -> tuple[list[IndexedPage], str]:
        indexed: list[IndexedPage] = []
        carry_section = ""
        meta_parts: list[str] = [path.stem]

        with fitz.open(path) as doc:
            if self.enable_ocr and self.ocr_client is not None:
                textless_indices = [i for i in range(len(doc)) if not doc[i].get_text("words")]
                if textless_indices:
                    self.ocr_client.prefetch_pages(doc, textless_indices, label=path.name)

            with progress_task(f"Indexing {path.name}", total=len(doc)) as task:
                for p_idx in range(len(doc)):
                    page = doc[p_idx]
                    lines = extract_page_lines(
                        page,
                        ocr_client=self.ocr_client,
                        enable_ocr=self.enable_ocr,
                    )
                    num_spans = _extract_num_spans(lines)

                    if p_idx < 3 or len(meta_parts) < 6:
                        for ln in lines[:6]:
                            nt = normalize_text(ln.text)
                            if 4 <= len(nt) <= 80 and parse_pdf_number(nt) is None and nt not in meta_parts:
                                meta_parts.append(nt)

                    doc_page = self._detect_doc_page(lines, page.rect.height)
                    section_hint = self._detect_section(lines)
                    if section_hint and any(section_hint.startswith(p) for p in ("別表", "付表", "表", "Table")):
                        carry_section = section_hint
                    elif not section_hint and carry_section and lines:
                        section_hint = f"{carry_section}（続）"

                    indexed.append(
                        IndexedPage(
                            pdf_page=p_idx + 1,
                            doc_page=doc_page,
                            section_hint=section_hint,
                            lines=lines,
                            num_spans=num_spans,
                        )
                    )
                    task.advance(1)
        return indexed, " ".join(meta_parts)

    @staticmethod
    def _detect_doc_page(lines: list[LineEntry], page_height: float) -> str:
        for line in lines[:3]:
            if line.y0 > page_height * 0.14:
                break
            non_empty = [ws for ws in line.words if ws.norm]
            if not non_empty:
                continue
            for ws in (non_empty[0], non_empty[-1]):
                if _ROMAN_OR_INT_RE.match(ws.norm):
                    return ws.norm
        return ""

    @staticmethod
    def _detect_section(lines: list[LineEntry]) -> str:
        sections: list[str] = []
        for idx, line in enumerate(lines):
            norm = normalize_text(line.text)
            m = _SECTION_RE.match(norm)
            if not m:
                continue
            s = re.sub(r"（続）|\(続\)", "", m.group(1)).strip()
            if idx + 1 < len(lines):
                nxt_line = lines[idx + 1]
                nxt = normalize_text(nxt_line.text)
                if (
                    nxt
                    and len(nxt) <= 45
                    and len(nxt_line.words) <= 4
                    and not _SECTION_RE.match(nxt)
                    and parse_pdf_number(nxt.split()[0]) is None
                    and any(k in nxt for k in ("単位", "一覧", "定数", "係数", "基準", "仕様", "(", "（"))
                ):
                    s = f"{s} {nxt}"
            if s not in sections:
                sections.append(s)
        return " / ".join(sections[:2])

    def _source_alignment_bonus(self, cell_ctx: str, cell_unit: str, pdf_name: str, pg: IndexedPage) -> float:
        """Boost candidates from the PDF / table matching source metadata, section, or unit hints in the sheet."""
        ctx = normalize_compact(cell_ctx)
        u_norm = normalize_compact(cell_unit)
        doc_meta = normalize_text(self.doc_meta_by_pdf.get(pdf_name, pdf_name))
        sec = normalize_compact(pg.section_hint)
        bonus = 0.0

        stem_cmp = normalize_compact(Path(pdf_name).stem)
        if len(stem_cmp) >= 3 and stem_cmp in ctx:
            bonus += 60.0

        meta_hits = 0
        for tok in dict.fromkeys(_META_TOKEN_RE.findall(doc_meta)):
            tok_cmp = normalize_compact(tok)
            if len(tok_cmp) >= 3 and tok_cmp in ctx:
                meta_hits += 1
        if meta_hits:
            bonus += min(meta_hits * 20.0, 55.0)

        sec_hits = 0
        for tok in dict.fromkeys(_META_TOKEN_RE.findall(pg.section_hint)):
            tok_cmp = normalize_compact(tok)
            if len(tok_cmp) >= 2 and tok_cmp in ctx:
                sec_hits += 1
        if sec_hits:
            bonus += min(sec_hits * 18.0, 45.0)

        if u_norm and len(u_norm) >= 2:
            header_cmp = normalize_compact(" ".join(ln.text for ln in pg.lines[:8]))
            if u_norm in sec or u_norm in header_cmp:
                bonus += 30.0

        return bonus

    @staticmethod
    def _find_column_x(pg: IndexedPage, cell: SheetInputCell) -> float | None:
        """Locate the X center of a header column matching cell.col_label or cell.unit."""
        col_tokens = [
            normalize_compact(t)
            for t in re.split(r"[\s/|｜・,，、()（）\[\]［］]+", normalize_text(f"{cell.col_label} {cell.unit}"))
            if len(normalize_compact(t)) >= 2
        ]
        if not col_tokens:
            return None

        best_x: float | None = None
        best_len = 0
        for hdr_ln in pg.lines[:8]:
            for hw in hdr_ln.words:
                hw_cmp = normalize_compact(hw.norm).strip("()（）[]［］")
                if not hw_cmp:
                    continue
                for tok in col_tokens:
                    if hw_cmp == tok and len(tok) > best_len:
                        best_len = len(tok)
                        best_x = (hw.rect.x0 + hw.rect.x1) * 0.5
        return best_x

    @staticmethod
    def _find_anchor_lines(
        pg: IndexedPage,
        anchor_specs: list[tuple[str, str, str | None, float | None]],
    ) -> dict[int, tuple[str, fitz.Rect]]:
        anchor_lines: dict[int, tuple[str, fitz.Rect]] = {}
        for l_idx, line in enumerate(pg.lines):
            if not line.words:
                continue
            for a_raw, a_cmp, a_nuc, a_num in anchor_specs:
                matched_page_tok = ""
                matched_rect: fitz.Rect | None = None
                if a_nuc is not None:
                    for w in line.words:
                        if canonical_nuclide(w.norm) == a_nuc:
                            matched_page_tok = w.norm
                            matched_rect = w.rect
                            break
                    if not matched_page_tok and a_cmp in line.norm_compact and not re.search(
                        rf"{re.escape(a_cmp)}[mnqp0-9]", line.norm_compact
                    ):
                        matched_page_tok = a_raw
                        for w in line.words:
                            if a_cmp in normalize_compact(w.norm):
                                matched_rect = w.rect
                                break
                        if matched_rect is None:
                            matched_rect = line.words[0].rect
                elif a_num is not None:
                    w0 = line.words[0]
                    if w0.num is not None and abs(w0.num - a_num) <= max(abs(a_num) * 1e-6, 1e-12):
                        matched_page_tok = w0.norm
                        matched_rect = w0.rect
                else:
                    for w in line.words:
                        if normalize_compact(w.norm) == a_cmp:
                            matched_page_tok = w.norm
                            matched_rect = w.rect
                            break
                if matched_page_tok and matched_rect is not None:
                    anchor_lines[l_idx] = (matched_page_tok, matched_rect)
                    break
        return anchor_lines

    def _score_numeric_candidates(
        self,
        *,
        cell: SheetInputCell,
        pdf_name: str,
        pdf_path: str,
        pg: IndexedPage,
        src_bonus: float,
        anchor_lines: dict[int, tuple[str, fitz.Rect]],
        has_anchors: bool,
        scales: list[tuple[float, str]],
        col_x: float | None,
        seen_keys: set[tuple[str, int, int, str]],
    ) -> list[tuple[float, PdfCandidate]]:
        target_num = cell.numeric_value
        if target_num is None:
            return []

        scored: list[tuple[float, PdfCandidate]] = []

        for ws in pg.num_spans:
            assert ws.num is not None
            # Do not match the row's own numeric anchor token (e.g. energy or size key) as a value
            if (
                ws.line_idx in anchor_lines
                and pg.lines[ws.line_idx].words
                and ws.rect == pg.lines[ws.line_idx].words[0].rect
                and canonical_nuclide(anchor_lines[ws.line_idx][0]) is None
            ):
                continue

            matched = match_numeric_with_scales(ws.num, target_num, scales=scales)
            if matched is None:
                continue
            best_rel, scale_tag = matched

            # Check if an anchor is on the same line or within 3 lines below (for multi-line / sub-item blocks)
            matched_anchor = ""
            matched_anchor_rect: fitz.Rect | None = None
            anchor_dist = 999
            for al_idx, (a_str, a_rect) in anchor_lines.items():
                max_d = 3 if canonical_nuclide(a_str) is not None else 1
                dist = ws.line_idx - al_idx
                if 0 <= dist <= max_d and dist < anchor_dist:
                    anchor_dist = dist
                    matched_anchor = a_str
                    matched_anchor_rect = a_rect

            if not matched_anchor and has_anchors and ws.num in COMMON_UNANCHORED_NUMBERS:
                continue

            key = (pdf_name, pg.pdf_page, ws.line_idx, ws.norm)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            lo = max(0, ws.line_idx - 1)
            hi = min(len(pg.lines), ws.line_idx + 2)
            snippet = " / ".join(normalize_text(pg.lines[k].text) for k in range(lo, hi))

            is_exact = best_rel <= 1e-4
            kind = "exact_num" if is_exact else "approx_num"
            if scale_tag:
                kind = f"{kind}({scale_tag})"
            if matched_anchor:
                kind = f"anchor+{kind}"

            score = (125.0 if is_exact else 100.0) - best_rel * 500.0 + src_bonus
            if matched_anchor:
                score += 200.0 - anchor_dist * 6.0
            if scale_tag:
                score -= 25.0
            if any(k in pg.section_hint for k in ("表", "別表", "付表", "Table")):
                score += 10.0

            if col_x is not None and abs((ws.rect.x0 + ws.rect.x1) * 0.5 - col_x) <= 32.0:
                score += 24.0

            inferred_anchor = matched_anchor
            anchor_rect = matched_anchor_rect
            if not inferred_anchor:
                row_num_cnt = sum(1 for s in pg.num_spans if s.line_idx == ws.line_idx)
                inferred_anchor, _, anchor_rect = detect_line_anchor(
                    pg.lines,
                    ws.line_idx,
                    row_num_count=row_num_cnt,
                    exclude_rect=ws.rect,
                )
                if not inferred_anchor and pg.lines[ws.line_idx].words:
                    w_first = pg.lines[ws.line_idx].words[0]
                    if w_first.rect != ws.rect:
                        inferred_anchor = w_first.norm
                        anchor_rect = w_first.rect

            scored.append(
                (
                    score,
                    PdfCandidate(
                        cand_id="",
                        pdf_name=pdf_name,
                        pdf_path=pdf_path,
                        pdf_page=pg.pdf_page,
                        doc_page=pg.doc_page,
                        section_hint=pg.section_hint,
                        anchor_text=inferred_anchor,
                        matched_token=ws.norm,
                        line_snippet=snippet[:240],
                        numeric_value=ws.num,
                        match_kind=kind,
                        rel_error=round(best_rel, 6),
                        anchor_bbox=rect_to_bbox(anchor_rect),
                        value_bbox=rect_to_bbox(ws.rect),
                    ),
                )
            )
        return scored

    @staticmethod
    def _score_anchor_row_candidates(
        *,
        pdf_name: str,
        pdf_path: str,
        pg: IndexedPage,
        src_bonus: float,
        anchor_lines: dict[int, tuple[str, fitz.Rect]],
        seen_keys: set[tuple[str, int, int, str]],
    ) -> list[tuple[float, PdfCandidate]]:
        scored: list[tuple[float, PdfCandidate]] = []
        col_header = ""
        for hdr_ln in pg.lines[:8]:
            ht = normalize_text(hdr_ln.text)
            text_words = [w for w in hdr_ln.words if w.num is None and len(w.norm) >= 2]
            if len(text_words) >= 3 and len(ht) <= 120:
                col_header = f"[列: {ht}] "
                break

        for al_idx, (a_str, a_rect) in anchor_lines.items():
            key = (pdf_name, pg.pdf_page, al_idx, f"ANCHOR:{a_str}")
            if key in seen_keys:
                continue
            seen_keys.add(key)
            is_nuc = canonical_nuclide(a_str) is not None
            hi = min(len(pg.lines), al_idx + (3 if is_nuc else 1))
            snippet = col_header + " / ".join(normalize_text(pg.lines[k].text) for k in range(al_idx, hi))
            block_nums = [
                ws
                for ws in pg.num_spans
                if al_idx <= ws.line_idx < hi and (is_nuc or ws.rect != pg.lines[al_idx].words[0].rect)
            ]
            rep_tok = block_nums[0].norm if block_nums else a_str
            rep_val = block_nums[0].num if block_nums else None
            rep_rect = block_nums[0].rect if block_nums else a_rect
            score = 140.0 + (15.0 if any(k in pg.section_hint for k in ("表", "別表", "付表", "Table")) else 0.0) + src_bonus
            scored.append(
                (
                    score,
                    PdfCandidate(
                        cand_id="",
                        pdf_name=pdf_name,
                        pdf_path=pdf_path,
                        pdf_page=pg.pdf_page,
                        doc_page=pg.doc_page,
                        section_hint=pg.section_hint,
                        anchor_text=a_str,
                        matched_token=rep_tok,
                        line_snippet=snippet[:260],
                        numeric_value=rep_val,
                        match_kind="anchor_row",
                        rel_error=None,
                        anchor_bbox=rect_to_bbox(a_rect),
                        value_bbox=rect_to_bbox(rep_rect),
                    ),
                )
            )
        return scored

    def extract_draft_records(self, pdf_name: str) -> list[CuratedRecord]:
        """Extract mechanical draft CuratedRecords across all indexed pages of a PDF."""
        pages = self.pages_by_pdf.get(pdf_name, [])
        records: list[CuratedRecord] = []
        for pg in pages:
            for l_idx, line in enumerate(pg.lines):
                if not line.words:
                    continue
                row_spans = [ws for ws in pg.num_spans if ws.line_idx == l_idx]
                if not row_spans:
                    continue
                row_anchor, raw_anchor, anchor_rect = detect_line_anchor(
                    pg.lines,
                    l_idx,
                    row_num_count=len(row_spans),
                )
                for ws in row_spans:
                    if anchor_rect is not None and ws.rect == anchor_rect:
                        continue
                    records.append(
                        CuratedRecord(
                            id=f"rec_{len(records) + 1:05d}",
                            pdf_page=pg.pdf_page,
                            doc_page=pg.doc_page,
                            section=pg.section_hint,
                            anchor_text=row_anchor,
                            raw_anchor=raw_anchor,
                            source_token=ws.norm,
                            numeric_value=ws.num,
                            anchor_bbox=rect_to_bbox(anchor_rect),
                            value_bbox=rect_to_bbox(ws.rect),
                            origin="auto",
                            verified=False,
                        )
                    )
        return records

    def resolve_record_line_context(
        self,
        pdf_name: str,
        rec: CuratedRecord,
    ) -> tuple[tuple[int, int], str, str, str, str] | None:
        """Match a CuratedRecord's value_bbox back to its indexed page line and surrounding text."""
        pages = self.pages_by_pdf.get(pdf_name, [])
        pg = pages[rec.pdf_page - 1] if 1 <= rec.pdf_page <= len(pages) else None
        if pg is None or pg.pdf_page != rec.pdf_page:
            pg = next((p for p in pages if p.pdf_page == rec.pdf_page), None)
        if pg is None or not rec.value_bbox or len(rec.value_bbox) != 4:
            return None

        y0 = rec.value_bbox[1]
        best: tuple[float, int, LineEntry] | None = None
        for idx, line in enumerate(pg.lines):
            dist = abs(line.y0 - y0)
            if dist <= 6.0 and (best is None or dist < best[0]):
                best = (dist, idx, line)
        if best is None:
            return None

        l_idx, line = best[1], best[2]
        prev_txt = pg.lines[l_idx - 1].text if l_idx > 0 else ""
        next_txt = pg.lines[l_idx + 1].text if l_idx + 1 < len(pg.lines) else ""
        sec_hint = rec.section or pg.section_hint
        return (rec.pdf_page, l_idx), prev_txt, line.text, next_txt, sec_hint

    def _score_library_candidates(
        self,
        *,
        cell: SheetInputCell,
        cell_ctx: str,
        ctx_cmp: str,
        u_raw: str,
        u_cmp: str,
        anchor_specs: list[tuple[str, str, str | None, float | None]],
        base_scales: list[tuple[float, str]],
    ) -> list[tuple[float, PdfCandidate]]:
        if not self.libraries:
            return []

        anchor_nucs = {a_nuc for _, _, a_nuc, _ in anchor_specs if a_nuc is not None}
        anchor_cmps = {a_cmp for _, a_cmp, _, _ in anchor_specs if a_cmp}
        anchor_nums = [a_num for _, _, _, a_num in anchor_specs if a_num is not None]
        has_anchors = bool(anchor_specs)
        target_num = cell.numeric_value

        scored: list[tuple[float, PdfCandidate]] = []
        for pdf_name, doc in self.libraries.items():
            pdf_path = (
                str(self.path_by_name[pdf_name])
                if pdf_name in self.path_by_name
                else (doc.pdf_path or str(Path(pdf_name).resolve()))
            )
            pages = self.pages_by_pdf.get(pdf_name, [])
            stem_cmp = normalize_compact(Path(pdf_name).stem)
            cat_cmp = normalize_compact(doc.category)
            cat_bonus = 20.0 if len(cat_cmp) >= 3 and cat_cmp != stem_cmp and cat_cmp in ctx_cmp else 0.0

            col_x_by_page: dict[int, float | None] = {}
            src_bonus_by_page: dict[int, float] = {}

            for rec in doc.records:
                pg = pages[rec.pdf_page - 1] if 1 <= rec.pdf_page <= len(pages) else None
                if pg is not None and pg.pdf_page != rec.pdf_page:
                    pg = next((p for p in pages if p.pdf_page == rec.pdf_page), None)

                rec_nuc = canonical_nuclide(rec.anchor_text) or canonical_nuclide(rec.raw_anchor)
                rec_anc_cmp = normalize_compact(rec.anchor_text)
                rec_raw_cmp = normalize_compact(rec.raw_anchor)
                rec_anc_num = parse_pdf_number(rec.anchor_text) if rec_nuc is None and rec.anchor_text else None
                anchor_hit = bool(
                    (rec_nuc and rec_nuc in anchor_nucs)
                    or (rec_anc_cmp and rec_anc_cmp in anchor_cmps)
                    or (rec_raw_cmp and rec_raw_cmp in anchor_cmps)
                    or (
                        rec_anc_num is not None
                        and any(abs(rec_anc_num - an) <= max(abs(an) * 1e-6, 1e-12) for an in anchor_nums)
                    )
                )

                scales = _scales_for_unit_text(f"{u_raw} {rec.unit}") if rec.unit else base_scales
                matched = (
                    match_numeric_with_scales(rec.numeric_value, target_num, scales=scales)
                    if target_num is not None and rec.numeric_value is not None
                    else None
                )
                best_rel, scale_tag = matched if matched is not None else (None, "")

                if not anchor_hit and best_rel is None:
                    continue
                if not anchor_hit and has_anchors and rec.numeric_value in COMMON_UNANCHORED_NUMBERS:
                    continue
                if (
                    best_rel is None
                    and target_num is not None
                    and pg is not None
                    and not rec.verified
                    and rec.origin == "auto"
                    and not rec.quantity
                    and not rec.notes
                ):
                    continue

                if pg is not None:
                    if pg.pdf_page not in src_bonus_by_page:
                        src_bonus_by_page[pg.pdf_page] = self._source_alignment_bonus(
                            cell_ctx, cell.unit, pdf_name, pg
                        )
                        col_x_by_page[pg.pdf_page] = self._find_column_x(pg, cell)
                    src_bonus = src_bonus_by_page[pg.pdf_page] + cat_bonus
                    col_x = col_x_by_page[pg.pdf_page]
                else:
                    src_bonus = (60.0 if len(stem_cmp) >= 3 and stem_cmp in ctx_cmp else 0.0) + cat_bonus
                    sec_hits = sum(
                        1
                        for tok in dict.fromkeys(_META_TOKEN_RE.findall(rec.section))
                        if len(normalize_compact(tok)) >= 2 and normalize_compact(tok) in ctx_cmp
                    )
                    if sec_hits:
                        src_bonus += min(sec_hits * 18.0, 45.0)
                    col_x = None

                sec_str = rec.section or (pg.section_hint if pg is not None else "")
                is_table = any(k in sec_str for k in ("表", "別表", "付表", "Table"))

                if best_rel is not None:
                    is_exact = best_rel <= 1e-4
                    score = (125.0 if is_exact else 100.0) - best_rel * 500.0 + src_bonus
                    if anchor_hit:
                        score += 200.0
                    if scale_tag:
                        score -= 25.0
                    if is_table:
                        score += 10.0
                    if (
                        col_x is not None
                        and rec.value_bbox
                        and len(rec.value_bbox) == 4
                        and abs((rec.value_bbox[0] + rec.value_bbox[2]) * 0.5 - col_x) <= 32.0
                    ):
                        score += 24.0
                    kind = ("anchor+" if anchor_hit else "") + ("exact_num" if is_exact else "approx_num")
                    if scale_tag:
                        kind = f"{kind}({scale_tag})"
                else:
                    kind = "curated_anchor_row"
                    score = 140.0 + (15.0 if is_table else 0.0) + src_bonus

                # Curation priority bonuses on top of the unified baseline
                score += 10.0
                if rec.verified:
                    score += 45.0
                if rec.origin != "auto":
                    score += 15.0
                if rec.quantity and normalize_compact(rec.quantity) in ctx_cmp:
                    score += 35.0
                if rec.unit and normalize_compact(rec.unit) in u_cmp:
                    score += 20.0
                if rec.notes:
                    score += 10.0

                anc_disp = rec.anchor_text or rec.raw_anchor
                val_disp = f"{rec.source_token} {rec.unit}".strip()
                parts = [
                    f"[{anc_disp}]" if anc_disp else "",
                    f"{rec.quantity}: {val_disp}" if rec.quantity else val_disp,
                ]
                if not rec.quantity and not rec.notes and pg is not None:
                    line_ctx = self.resolve_record_line_context(pdf_name, rec)
                    if line_ctx is not None:
                        _, prev_t, target_t, next_t, _ = line_ctx
                        row_ctx = " / ".join(normalize_text(t) for t in (prev_t, target_t, next_t) if t)
                        if row_ctx:
                            parts.append(row_ctx)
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
                            pdf_path=pdf_path,
                            pdf_page=rec.pdf_page,
                            doc_page=rec.doc_page or (pg.doc_page if pg is not None else ""),
                            section_hint=sec_str,
                            anchor_text=anc_disp,
                            matched_token=rec.source_token,
                            line_snippet=" | ".join(p for p in parts if p)[:280],
                            numeric_value=rec.numeric_value,
                            match_kind=kind,
                            rel_error=round(best_rel, 6) if best_rel is not None else None,
                            anchor_bbox=rec.anchor_bbox,
                            value_bbox=rec.value_bbox,
                        ),
                    )
                )
        return scored

    def find_candidates_for_cell(self, cell: SheetInputCell, max_results: int = 6) -> list[PdfCandidate]:
        """Combine curated library lookup + anchor/numeric reverse lookup across reference PDFs."""
        cell_ctx = f"{cell.row_label} {cell.col_label} {cell.context_note}"
        ctx_cmp = normalize_compact(cell_ctx)
        anchor_src = cell.row_label.strip() or cell.col_label.strip()
        anchors = extract_anchors_from_label(anchor_src)
        anchor_specs = [
            (a, normalize_compact(a), nuc := canonical_nuclide(a), parse_pdf_number(a) if nuc is None else None)
            for a in anchors
        ]

        u_raw = f"{cell.unit} {cell.col_label}"
        u_cmp = normalize_compact(u_raw)
        scales = _scales_for_unit_text(u_raw)

        scored: list[tuple[float, PdfCandidate]] = self._score_library_candidates(
            cell=cell,
            cell_ctx=cell_ctx,
            ctx_cmp=ctx_cmp,
            u_raw=u_raw,
            u_cmp=u_cmp,
            anchor_specs=anchor_specs,
            base_scales=scales,
        )
        seen_keys: set[tuple[str, int, int, str]] = set()

        for pdf_name, pages in self.pages_by_pdf.items():
            pdf_path = str(self.path_by_name[pdf_name])
            for pg in pages:
                src_bonus = self._source_alignment_bonus(cell_ctx, cell.unit, pdf_name, pg)
                col_x = self._find_column_x(pg, cell)
                anchor_lines = self._find_anchor_lines(pg, anchor_specs)

                scored.extend(
                    self._score_numeric_candidates(
                        cell=cell,
                        pdf_name=pdf_name,
                        pdf_path=pdf_path,
                        pg=pg,
                        src_bonus=src_bonus,
                        anchor_lines=anchor_lines,
                        has_anchors=bool(anchors),
                        scales=scales,
                        col_x=col_x,
                        seen_keys=seen_keys,
                    )
                )
                scored.extend(
                    self._score_anchor_row_candidates(
                        pdf_name=pdf_name,
                        pdf_path=pdf_path,
                        pg=pg,
                        src_bonus=src_bonus,
                        anchor_lines=anchor_lines,
                        seen_keys=seen_keys,
                    )
                )

        scored.sort(key=lambda item: item[0], reverse=True)
        return dedupe_candidates([cand for _, cand in scored], max_results)

    def search_query(
        self,
        query: str = "",
        value: float | None = None,
        max_results: int = 10,
    ) -> list[PdfCandidate]:
        """Ad-hoc CLI search across PDFs by keyword/nuclide and/or numeric value."""
        dummy = SheetInputCell(
            item_id="#Q",
            sheet_name="",
            cell_ref="",
            row_label=query,
            col_label="",
            raw_value=value if value is not None else query,
            numeric_value=value,
        )
        cands = self.find_candidates_for_cell(dummy, max_results=max_results)
        if cands or not query:
            return cands

        q_cmp = normalize_compact(query)
        out: list[PdfCandidate] = []
        for pdf_name, pages in self.pages_by_pdf.items():
            pdf_path = str(self.path_by_name[pdf_name])
            for pg in pages:
                for l_idx, line in enumerate(pg.lines):
                    if q_cmp not in line.norm_compact:
                        continue
                    lo = max(0, l_idx - 1)
                    hi = min(len(pg.lines), l_idx + 2)
                    snippet = " / ".join(normalize_text(pg.lines[k].text) for k in range(lo, hi))
                    hit_rect: fitz.Rect | None = None
                    for w in line.words:
                        if q_cmp in normalize_compact(w.norm):
                            hit_rect = w.rect
                            break
                    if hit_rect is None and line.words:
                        hit_rect = _union_rects(line.words)
                    out.append(
                        PdfCandidate(
                            cand_id=f"C{len(out) + 1}",
                            pdf_name=pdf_name,
                            pdf_path=pdf_path,
                            pdf_page=pg.pdf_page,
                            doc_page=pg.doc_page,
                            section_hint=pg.section_hint,
                            anchor_text=query,
                            matched_token=query,
                            line_snippet=snippet[:240],
                            match_kind="text_hit",
                            value_bbox=rect_to_bbox(hit_rect),
                        )
                    )
                    if len(out) >= max_results:
                        return out
        return out


def _locate_anchor_rects(lines: list[LineEntry], anchor_text: str) -> list[fitz.Rect]:
    anchor_rects: list[fitz.Rect] = []
    anchor_clean = re.sub(r"\s*(MeV|keV)\s*$", "", anchor_text.strip(), flags=re.IGNORECASE)
    if not anchor_clean:
        return anchor_rects

    a_cmp = normalize_compact(anchor_clean)
    a_nuc = canonical_nuclide(anchor_clean)
    a_num = parse_pdf_number(anchor_clean) if a_nuc is None else None

    for line in lines:
        if not line.words:
            continue
        if a_num is not None:
            w0 = line.words[0]
            if normalize_compact(w0.norm) == a_cmp or (
                w0.num is not None and abs(w0.num - a_num) <= max(abs(a_num) * 1e-6, 1e-12)
            ):
                anchor_rects.append(w0.rect)
                continue
        for w in line.words:
            if normalize_compact(w.norm) == a_cmp or (a_nuc is not None and canonical_nuclide(w.norm) == a_nuc):
                anchor_rects.append(w.rect)
        n = len(line.words)
        for i in range(n):
            acc = ""
            for j in range(i, min(n, i + 5)):
                acc += normalize_compact(line.words[j].norm)
                if acc == a_cmp:
                    anchor_rects.append(_union_rects(line.words[i : j + 1]))
                    break
    return anchor_rects


def _locate_value_candidates(lines: list[LineEntry], source_value_text: str) -> list[tuple[fitz.Rect, int]]:
    target_raw = normalize_text(source_value_text)
    target_variants = [target_raw]
    first_tok = target_raw.split()[0] if target_raw.split() else ""
    if first_tok and first_tok not in target_variants:
        target_variants.append(first_tok)
    target_num = parse_pdf_number(first_tok or target_raw)

    # (rect, match_tier: 0=exact full, 1=exact first tok, 2=numeric eq)
    val_candidates: list[tuple[fitz.Rect, int]] = []
    for tier, variant in enumerate(target_variants):
        v_cmp = normalize_compact(strip_trailing_footnote(variant))
        if not v_cmp:
            continue
        for line in lines:
            n = len(line.words)
            for i in range(n):
                acc = ""
                for j in range(i, min(n, i + 4)):
                    acc += normalize_compact(strip_trailing_footnote(line.words[j].norm))
                    if acc == v_cmp:
                        val_candidates.append((_union_rects(line.words[i : j + 1]), tier))
                        break

    if not val_candidates and target_num is not None:
        tol = max(abs(target_num) * 1e-4, 1e-12)
        for line in lines:
            n = len(line.words)
            for i in range(n):
                for span_len in (1, 2, 3, 4):
                    if i + span_len <= n:
                        joined = "".join(w.norm for w in line.words[i : i + span_len])
                        v = parse_pdf_number(joined)
                        if v is not None and abs(v - target_num) <= tol:
                            val_candidates.append((_union_rects(line.words[i : i + span_len]), 2))
                            break
    return val_candidates


def locate_evidence_rect(
    page: fitz.Page,
    anchor_text: str,
    source_value_text: str,
    *,
    ocr_client: YomitokuOcrClient | None = None,
    enable_ocr: bool = True,
) -> tuple[fitz.Rect | None, fitz.Rect | None]:
    """Deterministically find (value_rect, anchor_rect) on a PyMuPDF page.

    Uses the anchor's Y-coordinate band to disambiguate repeated numbers in dense tables.
    """
    lines = extract_page_lines(page, ocr_client=ocr_client, enable_ocr=enable_ocr)
    anchor_rects = _locate_anchor_rects(lines, anchor_text)
    val_candidates = _locate_value_candidates(lines, source_value_text)

    if not val_candidates:
        return (None, anchor_rects[0] if anchor_rects else None)

    if not anchor_rects:
        val_candidates.sort(key=lambda item: item[1])
        return (val_candidates[0][0], None)

    best_pair: tuple[fitz.Rect, fitz.Rect] | None = None
    best_cost = float("inf")
    for a_r in anchor_rects:
        for v_r, tier in val_candidates:
            if len(val_candidates) > 1 and v_r == a_r:
                continue
            dy = v_r.y0 - a_r.y0
            if -8.0 <= dy <= 55.0:
                cost = abs(dy) + tier * 6.0 + (0.0 if v_r.x0 >= a_r.x0 - 5 else 20.0)
            else:
                cost = 500.0 + abs(dy) + tier * 6.0
            if cost < best_cost:
                best_cost = cost
                best_pair = (v_r, a_r)

    assert best_pair is not None
    return best_pair
