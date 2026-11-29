"""Deterministic PDF indexing, numeric/anchor reverse lookup, and exact bounding-box location."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf as fitz

from .models import PdfCandidate, SheetInputCell, dedupe_candidates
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

__all__ = [
    "IndexedPage",
    "LineEntry",
    "PdfCorpusIndex",
    "WordSpan",
    "canonical_nuclide",
    "extract_anchors_from_label",
    "extract_page_lines",
    "locate_evidence_rect",
    "normalize_compact",
    "normalize_text",
    "parse_pdf_number",
]

_SECTION_RE = re.compile(
    r"^(別表第\s*[一二三四五六七八九十0-9]+[^\n]*|表\s*[A-Z0-9.．]+[^\n]*|\d+(?:\.\d+)+\s+[^\n]+)"
)
_ROMAN_OR_INT_RE = re.compile(r"^([ivxlcdm]+|\d{1,4})$", re.IGNORECASE)
_GEOM_RE = re.compile(r"\b(AP|PA|LLAT|RLAT|ROT|ISO)\b")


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


def extract_page_lines(page: fitz.Page) -> list[LineEntry]:
    """Cluster PyMuPDF page words into top-to-bottom, left-to-right lines."""
    raw_words = page.get_text("words")
    words_sorted = sorted(raw_words, key=lambda w: (round(w[1] / 3.5), w[0]))

    lines: list[LineEntry] = []
    for w in words_sorted:
        rect = fitz.Rect(w[0], w[1], w[2], w[3])
        txt = w[4]
        if lines and abs(rect.y0 - lines[-1].y0) <= 4.0:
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


class PdfCorpusIndex:
    """Fast in-memory index across one or more reference PDFs."""

    def __init__(self, pdf_paths: list[str | Path]) -> None:
        self.pages_by_pdf: dict[str, list[IndexedPage]] = {}
        self.path_by_name: dict[str, Path] = {}
        self.doc_meta_by_pdf: dict[str, str] = {}
        for p in pdf_paths:
            path = Path(p).resolve()
            self.path_by_name[path.name] = path
            pages, meta = self._index_pdf(path)
            self.pages_by_pdf[path.name] = pages
            self.doc_meta_by_pdf[path.name] = meta

    def _index_pdf(self, path: Path) -> tuple[list[IndexedPage], str]:
        indexed: list[IndexedPage] = []
        carry_section = ""
        meta_parts: list[str] = [path.stem]

        with fitz.open(path) as doc:
            for p_idx in range(len(doc)):
                page = doc[p_idx]
                lines = extract_page_lines(page)
                num_spans = _extract_num_spans(lines)

                if p_idx < 5 or len(meta_parts) < 6:
                    for ln in lines[:6]:
                        nt = normalize_text(ln.text)
                        if (
                            any(k in nt for k in ("ICRP Publication", "数量等を定める", "実効線量換算係数", "核壊変"))
                            and nt not in meta_parts
                        ):
                            meta_parts.append(nt[:80])

                doc_page = self._detect_doc_page(lines, page.rect.height)
                section_hint = self._detect_section(lines)
                if section_hint.startswith("別表第"):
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
        return indexed, " ".join(meta_parts)

    @staticmethod
    def _detect_doc_page(lines: list[LineEntry], page_height: float) -> str:
        for line in lines[:3]:
            if line.y0 > page_height * 0.14:
                break
            if "ICRP Publication" in line.text and len(line.words) <= 4:
                continue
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
                nxt = normalize_text(lines[idx + 1].text)
                if (
                    nxt
                    and len(nxt) <= 50
                    and not _SECTION_RE.match(nxt)
                    and parse_pdf_number(nxt.split()[0]) is None
                    and any(k in nxt for k in ("単位", "実効線量", "数量", "濃度", "空気カーマ", "表面密度"))
                ):
                    s = f"{s} {nxt}"
            if s not in sections:
                sections.append(s)
        return " / ".join(sections[:2])

    def _source_alignment_bonus(self, cell_ctx: str, cell_unit: str, pdf_name: str, pg: IndexedPage) -> float:
        """Boost candidates from the PDF / table matching source, physical quantity, or unit hints in the sheet."""
        ctx = normalize_compact(cell_ctx)
        u_norm = normalize_compact(cell_unit)
        doc_meta = normalize_compact(self.doc_meta_by_pdf.get(pdf_name, pdf_name))
        sec = normalize_compact(pg.section_hint)
        bonus = 0.0

        stem_cmp = normalize_compact(Path(pdf_name).stem)
        if len(stem_cmp) >= 4 and stem_cmp in ctx:
            bonus += 60.0

        for pub_num in ("107", "116", "74"):
            if (
                any(f"{p}{pub_num}" in ctx for p in ("pub.", "pub", "p", "publication"))
                and pub_num in doc_meta
            ):
                bonus += 55.0
        if any(k in ctx for k in ("数量告示", "告示", "下限数量", "下限濃度", "別表第")) and (
            "数量等を定める" in doc_meta or "別表第" in sec
        ):
            bonus += 50.0
        if any(k in ctx for k in ("半減期", "分岐比", "壊変", "放出率")) and ("107" in doc_meta or "壊変" in doc_meta):
            bonus += 30.0
        if any(k in ctx for k in ("換算係数", "フルエンス", "ジオメトリ")) and ("116" in doc_meta or "実効線量換算係数" in doc_meta):
            bonus += 35.0

        if "psv" in u_norm or "psv" in ctx:
            bonus += 45.0 if "psv" in sec else (-25.0 if "sv/gy" in sec else 0.0)
        if "sv/gy" in u_norm or "空気カーマ" in ctx:
            bonus += 45.0 if ("sv/gy" in sec or "空気カーマ" in sec) else (-25.0 if "psv" in sec else 0.0)
        if any(k in ctx for k in ("下限数量", "下限濃度", "別表第一", "別表第1")) or u_norm in ("bq", "kbq", "mbq", "gbq", "bq/g"):
            if "別表第一" in sec or "数量及び濃度" in sec:
                bonus += 35.0
            elif "別表第2" in sec or "空気中" in sec:
                bonus -= 15.0

        return bonus

    @staticmethod
    def _find_geometry_x(pg: IndexedPage, target_geom: str) -> float | None:
        if not target_geom:
            return None
        for hdr_ln in pg.lines[:8]:
            for hw in hdr_ln.words:
                if hw.norm == target_geom:
                    return (hw.rect.x0 + hw.rect.x1) * 0.5
        return None

    @staticmethod
    def _find_anchor_lines(
        pg: IndexedPage,
        anchor_specs: list[tuple[str, str, str | None, float | None]],
    ) -> dict[int, str]:
        anchor_lines: dict[int, str] = {}
        for l_idx, line in enumerate(pg.lines):
            if not line.words:
                continue
            for a_raw, a_cmp, a_nuc, a_num in anchor_specs:
                matched_page_tok = ""
                if a_nuc is not None:
                    for w in line.words:
                        if canonical_nuclide(w.norm) == a_nuc:
                            matched_page_tok = w.norm
                            break
                    if not matched_page_tok and a_cmp in line.norm_compact and not re.search(
                        rf"{re.escape(a_cmp)}[mnqp0-9]", line.norm_compact
                    ):
                        matched_page_tok = a_raw
                elif a_num is not None:
                    w0 = line.words[0]
                    if w0.num is not None and abs(w0.num - a_num) <= max(abs(a_num) * 1e-6, 1e-12):
                        matched_page_tok = w0.norm
                else:
                    for w in line.words:
                        if normalize_compact(w.norm) == a_cmp:
                            matched_page_tok = w.norm
                            break
                if matched_page_tok:
                    anchor_lines[l_idx] = matched_page_tok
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
        anchor_lines: dict[int, str],
        has_anchors: bool,
        scales: list[tuple[float, str]],
        geom_x: float | None,
        wants_qty: bool,
        wants_conc: bool,
        seen_keys: set[tuple[str, int, int, str]],
    ) -> list[tuple[float, PdfCandidate]]:
        target_num = cell.numeric_value
        if target_num is None:
            return []

        scored: list[tuple[float, PdfCandidate]] = []
        is_beppyo1 = "別表第一" in pg.section_hint or "数量及び濃度" in pg.section_hint
        unit_l = cell.unit.strip().lower()

        for ws in pg.num_spans:
            assert ws.num is not None
            # Do not match the row's own energy anchor token as a value
            if (
                ws.line_idx in anchor_lines
                and pg.lines[ws.line_idx].words
                and ws.rect == pg.lines[ws.line_idx].words[0].rect
                and canonical_nuclide(anchor_lines[ws.line_idx]) is None
            ):
                continue

            matched = match_numeric_with_scales(ws.num, target_num, scales=scales)
            if matched is None:
                continue
            best_rel, scale_tag = matched

            # Check if an anchor is on the same line or within 3 lines below (for daughter rows)
            matched_anchor = ""
            anchor_dist = 999
            for al_idx, a_str in anchor_lines.items():
                max_d = 3 if canonical_nuclide(a_str) is not None else 0
                dist = ws.line_idx - al_idx
                if 0 <= dist <= max_d and dist < anchor_dist:
                    anchor_dist = dist
                    matched_anchor = a_str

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
                if is_beppyo1 and (
                    (unit_l == "kbq" and "base→k" in scale_tag)
                    or (unit_l == "mbq" and "base→M" in scale_tag)
                    or (unit_l == "gbq" and "base→G" in scale_tag)
                ):
                    score += 5.0
                else:
                    score -= 25.0
            if "表" in pg.section_hint:
                score += 10.0

            if is_beppyo1 and (wants_qty or wants_conc):
                row_nums = [s for s in pg.num_spans if s.line_idx == ws.line_idx]
                if len(row_nums) >= 2:
                    if wants_qty:
                        score += 22.0 if ws.rect == row_nums[0].rect else -15.0
                    elif wants_conc:
                        score += 22.0 if ws.rect == row_nums[-1].rect else -15.0
            if geom_x is not None and abs((ws.rect.x0 + ws.rect.x1) * 0.5 - geom_x) <= 28.0:
                score += 22.0

            inferred_anchor = matched_anchor
            if not inferred_anchor:
                for w0 in pg.lines[ws.line_idx].words[:3]:
                    if w0.num is None and len(w0.norm) >= 2:
                        inferred_anchor = w0.norm
                        break
                if not inferred_anchor and pg.lines[ws.line_idx].words:
                    w_first = pg.lines[ws.line_idx].words[0]
                    if w_first.rect != ws.rect:
                        inferred_anchor = w_first.norm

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
        anchor_lines: dict[int, str],
        seen_keys: set[tuple[str, int, int, str]],
    ) -> list[tuple[float, PdfCandidate]]:
        scored: list[tuple[float, PdfCandidate]] = []
        col_header = ""
        for hdr_ln in pg.lines[:8]:
            ht = normalize_text(hdr_ln.text)
            if ("AP" in ht and "ISO" in ht) or ("数量(Bq)" in ht and "濃度" in ht):
                col_header = f"[列: {ht}] "
                break

        for al_idx, a_str in anchor_lines.items():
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
            score = 140.0 + (15.0 if "表" in pg.section_hint else 0.0) + src_bonus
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
                    ),
                )
            )
        return scored

    def find_candidates_for_cell(self, cell: SheetInputCell, max_results: int = 6) -> list[PdfCandidate]:
        """Combine anchor lookup + numeric reverse lookup across one or more reference PDFs."""
        cell_ctx = f"{cell.row_label} {cell.col_label} {cell.context_note}"
        anchors = extract_anchors_from_label(cell_ctx)
        anchor_specs = [
            (a, normalize_compact(a), nuc := canonical_nuclide(a), parse_pdf_number(a) if nuc is None else None)
            for a in anchors
        ]

        u_cmp = normalize_compact(f"{cell.unit} {cell.col_label}")
        geom_m = _GEOM_RE.search(cell_ctx)
        target_geom = geom_m.group(1) if geom_m else ""
        wants_conc = "濃度" in cell.col_label or "bq/g" in u_cmp
        wants_qty = "数量" in cell.col_label and not wants_conc

        scales = list(BASE_NUMERIC_SCALES)
        if any(k in u_cmp for k in ("mbq", "msv")):
            scales.extend([(1e-6, "base→M"), (1e6, "M→base")])
        if "gbq" in u_cmp:
            scales.extend([(1e-9, "base→G"), (1e9, "G→base")])

        scored: list[tuple[float, PdfCandidate]] = []
        seen_keys: set[tuple[str, int, int, str]] = set()

        for pdf_name, pages in self.pages_by_pdf.items():
            pdf_path = str(self.path_by_name[pdf_name])
            for pg in pages:
                src_bonus = self._source_alignment_bonus(cell_ctx, cell.unit, pdf_name, pg)
                geom_x = self._find_geometry_x(pg, target_geom)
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
                        geom_x=geom_x,
                        wants_qty=wants_qty,
                        wants_conc=wants_conc,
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
) -> tuple[fitz.Rect | None, fitz.Rect | None]:
    """Deterministically find (value_rect, anchor_rect) on a PyMuPDF page.

    Uses the anchor's Y-coordinate band to disambiguate repeated numbers in dense tables.
    """
    lines = extract_page_lines(page)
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
