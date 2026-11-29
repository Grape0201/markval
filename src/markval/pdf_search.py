"""Deterministic PDF indexing, numeric/anchor reverse lookup, and exact bounding-box location."""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf as fitz

from .models import PdfCandidate, SheetInputCell

_SUPERSCRIPT_MAP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
_SUP_EXP_AFTER_10_RE = re.compile(r"10([⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)")
_DASH_RE = re.compile(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212\uff0d]")
_TRAIL_FOOTNOTE_RE = re.compile(r"[*＊†‡§,，。)）\]］]+$")
_LEAD_PUNCT_RE = re.compile(r"^[(（\[［<＜≈~∼]+")
_TIMES10_RE = re.compile(
    r"^([+-]?\d+(?:\.\d+)?)\s*[×xX✕]\s*10(?:\^([+-]?\d{1,2})|([+-]\d{1,2})|(\d{1,2}))$"
)
_SECTION_RE = re.compile(
    r"^(別表第\s*[一二三四五六七八九十0-9]+[^\n]*|表\s*[A-Z0-9.．]+[^\n]*|\d+(?:\.\d+)+\s+[^\n]+)"
)
_ROMAN_OR_INT_RE = re.compile(r"^([ivxlcdm]+|\d{1,4})$", re.IGNORECASE)
_ENERGY_ANCHOR_RE = re.compile(r"(?<![A-Za-z0-9.-])(\d+(?:\.\d+)?)\s*(MeV|keV)\b", re.IGNORECASE)

_ELEMENT_SYMBOLS: frozenset[str] = frozenset({
    "H", "He", "Li", "Be", "B", "C", "N", "O", "F", "Ne", "Na", "Mg", "Al", "Si", "P", "S", "Cl", "Ar",
    "K", "Ca", "Sc", "Ti", "V", "Cr", "Mn", "Fe", "Co", "Ni", "Cu", "Zn", "Ga", "Ge", "As", "Se", "Br", "Kr",
    "Rb", "Sr", "Y", "Zr", "Nb", "Mo", "Tc", "Ru", "Rh", "Pd", "Ag", "Cd", "In", "Sn", "Sb", "Te", "I", "Xe",
    "Cs", "Ba", "La", "Ce", "Pr", "Nd", "Pm", "Sm", "Eu", "Gd", "Tb", "Dy", "Ho", "Er", "Tm", "Yb", "Lu",
    "Hf", "Ta", "W", "Re", "Os", "Ir", "Pt", "Au", "Hg", "Tl", "Pb", "Bi", "Po", "At", "Rn",
    "Fr", "Ra", "Ac", "Th", "Pa", "U", "Np", "Pu", "Am", "Cm", "Bk", "Cf", "Es", "Fm", "Md", "No", "Lr",
    "Rf", "Db", "Sg", "Bh", "Hs", "Mt", "Ds", "Rg", "Cn", "Nh", "Fl", "Mc", "Lv", "Ts", "Og",
})

_JP_ELEMENT_MAP: dict[str, str] = {
    "トリチウム": "H-3",
    "水素": "H", "炭素": "C", "ナトリウム": "Na", "リン": "P", "硫黄": "S", "塩素": "Cl",
    "カリウム": "K", "カルシウム": "Ca", "クロム": "Cr", "マンガン": "Mn", "鉄": "Fe",
    "コバルト": "Co", "ニッケル": "Ni", "銅": "Cu", "亜鉛": "Zn", "ガリウム": "Ga",
    "セレン": "Se", "クリプトン": "Kr", "ストロンチウム": "Sr", "イットリウム": "Y",
    "ジルコニウム": "Zr", "モリブデン": "Mo", "テクネチウム": "Tc", "ルテニウム": "Ru",
    "銀": "Ag", "カドミウム": "Cd", "インジウム": "In", "アンチモン": "Sb", "ヨウ素": "I",
    "キセノン": "Xe", "セシウム": "Cs", "バリウム": "Ba", "セリウム": "Ce", "ユーロピウム": "Eu",
    "イリジウム": "Ir", "金": "Au", "水銀": "Hg", "タリウム": "Tl", "鉛": "Pb", "ビスマス": "Bi",
    "ポロニウム": "Po", "ラドン": "Rn", "ラジウム": "Ra", "トリウム": "Th", "ウラン": "U",
    "ネプツニウム": "Np", "プルトニウム": "Pu", "アメリシウム": "Am", "キュリウム": "Cm",
    "カリホルニウム": "Cf",
}


def normalize_text(s: str) -> str:
    # Preserve superscript powers of 10 before NFKC collapses '10⁴' -> '104'
    s = _SUP_EXP_AFTER_10_RE.sub(lambda m: f"10^{m.group(1).translate(_SUPERSCRIPT_MAP)}", s)
    s = s.replace("\ue43c", "/")  # Morisawa PUA slash in ICRP Japanese PDFs (e.g. 'Sv/Gy')
    s = unicodedata.normalize("NFKC", s)
    s = _DASH_RE.sub("-", s)
    s = s.replace("\ufeff", "").replace("\u00a0", " ").replace("\u2009", " ").replace("\u3000", " ")
    return s.strip()


def normalize_compact(s: str) -> str:
    return re.sub(r"\s+", "", normalize_text(s)).lower()


def parse_pdf_number(token: str) -> float | None:
    """Parse plain, E-scientific, or 'a×10b' / 'a×10^b' numbers from PDF tokens."""
    s = normalize_text(token)
    s = _TRAIL_FOOTNOTE_RE.sub("", s)
    if not s or s.startswith("<"):
        return None
    s_clean = _LEAD_PUNCT_RE.sub("", s).replace(",", "")
    if re.match(r"^[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$", s_clean):
        try:
            val = float(s_clean)
            return val if math.isfinite(val) else None
        except ValueError:
            return None
    m10 = _TIMES10_RE.match(s_clean)
    if m10:
        mantissa = float(m10.group(1))
        exp_str = m10.group(2) or m10.group(3) or m10.group(4)
        try:
            val = mantissa * (10.0 ** int(exp_str))
            return val if math.isfinite(val) else None
        except (ValueError, OverflowError):
            return None
    return None


def canonical_nuclide(token: str) -> str | None:
    """Return canonical 'Sym-Mass[m]' (e.g. 'Co-60', 'Ba-137m') if token is a single nuclide ID."""
    s = normalize_text(token).strip("()（）[]［］,，.。:：")
    if not s:
        return None
    if s in _JP_ELEMENT_MAP and "-" in _JP_ELEMENT_MAP[s]:
        return _JP_ELEMENT_MAP[s]
    # Sym-Mass[m] or SymMass[m] (e.g. 'Co-60', 'Ba-137m', 'Cs137')
    m = re.match(r"^([A-Z][a-z]?)\s*-?\s*(\d{1,3})([mnqp]?)$", s)
    if m and m.group(1) in _ELEMENT_SYMBOLS:
        return f"{m.group(1)}-{m.group(2)}{m.group(3)}"
    # Mass[m]Sym (Japanese regulatory style, e.g. '60Co', '137Cs', '137mBa', '241Am')
    m2 = re.match(r"^(\d{1,3})([mnqp]?)\s*([A-Z][a-z]?)$", s)
    if m2 and m2.group(3) in _ELEMENT_SYMBOLS:
        return f"{m2.group(3)}-{m2.group(1)}{m2.group(2)}"
    # Katakana + mass (e.g. 'コバルト60', 'コバルト-60', 'バリウム137m')
    m3 = re.match(r"^([ァ-ヶー]+)\s*-?\s*(\d{1,3})([mnqp]?)$", s)
    if m3 and m3.group(1) in _JP_ELEMENT_MAP:
        sym = _JP_ELEMENT_MAP[m3.group(1)]
        if "-" not in sym:
            return f"{sym}-{m3.group(2)}{m3.group(3)}"
    return None


def extract_anchors_from_label(text: str) -> list[str]:
    """Extract canonical nuclide IDs and photon/particle energy keys (e.g. '0.662' from '0.662 MeV')."""
    norm = normalize_text(text)
    anchors: list[str] = []

    def _add(a: str) -> None:
        if a and a not in anchors:
            anchors.append(a)

    # 1. Sym-Mass[m] (e.g. Co-60, Ba-137m)
    for m in re.finditer(r"(?<![A-Za-z])([A-Z][a-z]?)\s*-\s*(\d{1,3}[mnqp]?)(?![A-Za-z0-9])", norm):
        if m.group(1) in _ELEMENT_SYMBOLS:
            _add(f"{m.group(1)}-{m.group(2)}")
    # 2. Mass[m]Sym (e.g. 137Cs, 137mBa, 60Co — require no space when 1-letter symbol like U/H/C/I/K/V/W/Y/P/S/B/N/O/F to avoid '5 y' or '1 m')
    for m in re.finditer(r"(?<![A-Za-z0-9.])(\d{1,3})([mnqp]?)(\s*)([A-Z][a-z]?)(?![A-Za-z0-9])", norm):
        mass, iso, sp, sym = m.group(1), m.group(2), m.group(3), m.group(4)
        if sym in _ELEMENT_SYMBOLS and (not sp or len(sym) == 2):
            _add(f"{sym}-{mass}{iso}")
    # 3. Compact SymMass[m] (e.g. Cs137, Co60)
    for m in re.finditer(r"(?<![A-Za-z])([A-Z][a-z]?)(\d{1,3}[mnqp]?)(?![A-Za-z0-9])", norm):
        if m.group(1) in _ELEMENT_SYMBOLS:
            _add(f"{m.group(1)}-{m.group(2)}")
    # 4. Japanese nuclide names (e.g. コバルト60, セシウム-137, トリチウム)
    if "トリチウム" in norm:
        _add("H-3")
    for jp_name, sym in _JP_ELEMENT_MAP.items():
        if "-" not in sym and jp_name in norm:
            for m in re.finditer(rf"{re.escape(jp_name)}\s*-?\s*(\d{{1,3}}[mnqp]?)", norm):
                _add(f"{sym}-{m.group(1)}")
    # 5. Energy anchors (e.g. '0.662 MeV', '1.33 MeV', '511 keV' -> MeV string) for energy-indexed tables
    for m in _ENERGY_ANCHOR_RE.finditer(norm):
        raw_num, unit = m.group(1), m.group(2).lower()
        val = float(raw_num) * (0.001 if unit == "kev" else 1.0)
        _add(f"{val:g}" if unit == "kev" else raw_num)
        if unit == "kev":
            _add(raw_num)

    return anchors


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
        doc = fitz.open(path)
        indexed: list[IndexedPage] = []
        carry_section = ""
        meta_parts: list[str] = [path.stem]

        for p_idx in range(len(doc)):
            page = doc[p_idx]
            raw_words = page.get_text("words")  # (x0, y0, x1, y1, word, block, line, word_no)
            # Sort top-to-bottom, left-to-right (cluster lines within 3.5pt y0 tolerance)
            raw_words_sorted = sorted(raw_words, key=lambda w: (round(w[1] / 3.5), w[0]))

            lines: list[LineEntry] = []
            for w in raw_words_sorted:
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
                norm = normalize_text(txt)
                line.words.append(
                    WordSpan(rect=rect, text=txt, norm=norm, num=parse_pdf_number(txt), line_idx=l_idx)
                )

            num_spans: list[WordSpan] = []
            for l_idx, line in enumerate(lines):
                line.words.sort(key=lambda ws: ws.rect.x0)
                line.text = " ".join(ws.text for ws in line.words)
                line.norm_compact = normalize_compact(line.text)

                # Join split scientific or '×10' notation tokens on same line
                i = 0
                n_w = len(line.words)
                while i < n_w:
                    ws = line.words[i]
                    # Check multi-token '1 × 10 5' or '5.450E - 07' first if next token is '×'/'x' or exponent
                    merged_span: WordSpan | None = None
                    for span_len in (4, 3, 2):
                        if i + span_len <= n_w:
                            sub = line.words[i : i + span_len]
                            if all(sub[k + 1].rect.x0 - sub[k].rect.x1 < 8.0 for k in range(span_len - 1)):
                                joined = "".join(s.norm for s in sub)
                                if "e" in joined.lower() or "×10" in joined or "x10" in joined.lower():
                                    v = parse_pdf_number(joined)
                                    if v is not None:
                                        u_rect = sub[0].rect
                                        for s in sub[1:]:
                                            u_rect = u_rect | s.rect
                                        merged_span = WordSpan(
                                            rect=u_rect,
                                            text="".join(s.text for s in sub),
                                            norm=joined,
                                            num=v,
                                            line_idx=l_idx,
                                        )
                                        break
                    if merged_span is not None:
                        num_spans.append(merged_span)
                        i += span_len
                    elif ws.num is not None:
                        num_spans.append(ws)
                        i += 1
                    else:
                        i += 1

            if p_idx < 5 or len(meta_parts) < 6:
                for ln in lines[:6]:
                    nt = normalize_text(ln.text)
                    if any(k in nt for k in ("ICRP Publication", "数量等を定める", "実効線量換算係数", "核壊変")) and nt not in meta_parts:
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
        doc.close()
        return indexed, " ".join(meta_parts)

    @staticmethod
    def _detect_doc_page(lines: list[LineEntry], page_height: float) -> str:
        # Check header lines (top 14% of page) for standalone page number token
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
            if m:
                s = re.sub(r"（続）|\(続\)", "", m.group(1)).strip()
                # Append subtitle / unit line immediately below (e.g. '実効線量（単位：pSv･cm2)' or '放射線を放出する同位元素の数量及び濃度')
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
        if stem_cmp and len(stem_cmp) >= 4 and stem_cmp in ctx:
            bonus += 60.0

        # Publication / regulation hints
        for pub_num in ("107", "116", "74"):
            if (f"pub.{pub_num}" in ctx or f"pub{pub_num}" in ctx or f"p{pub_num}" in ctx or f"publication{pub_num}" in ctx) and pub_num in doc_meta:
                bonus += 55.0
        if any(k in ctx for k in ("数量告示", "告示", "下限数量", "下限濃度", "別表第")) and (
            "数量等を定める" in doc_meta or "別表第" in sec
        ):
            bonus += 50.0
        if any(k in ctx for k in ("半減期", "分岐比", "壊変", "放出率")) and ("107" in doc_meta or "壊変" in doc_meta):
            bonus += 30.0
        if any(k in ctx for k in ("換算係数", "フルエンス", "ジオメトリ")) and ("116" in doc_meta or "実効線量換算係数" in doc_meta):
            bonus += 35.0

        # Table / unit compatibility within multi-table PDFs (e.g. P116 表A.1 pSv·cm2 vs 表A.2 Sv/Gy; 数量告示 別表第一 vs 別表第二)
        if "psv" in u_norm or "psv" in ctx:
            if "psv" in sec:
                bonus += 45.0
            elif "sv/gy" in sec:
                bonus -= 25.0
        if "sv/gy" in u_norm or "空気カーマ" in ctx:
            if "sv/gy" in sec or "空気カーマ" in sec:
                bonus += 45.0
            elif "psv" in sec:
                bonus -= 25.0
        if any(k in ctx for k in ("下限数量", "下限濃度", "別表第一", "別表第1")) or u_norm in ("bq", "kbq", "mbq", "gbq", "bq/g"):
            if "別表第一" in sec or "数量及び濃度" in sec:
                bonus += 35.0
            elif "別表第2" in sec or "空気中" in sec:
                bonus -= 15.0

        return bonus

    def find_candidates_for_cell(self, cell: SheetInputCell, max_results: int = 6) -> list[PdfCandidate]:
        """Combine anchor lookup + numeric reverse lookup across one or more reference PDFs."""
        cell_ctx = f"{cell.row_label} {cell.col_label} {cell.context_note}"
        anchors = extract_anchors_from_label(cell_ctx)
        anchor_specs: list[tuple[str, str, str | None, float | None]] = []
        for a in anchors:
            a_nuc = canonical_nuclide(a)
            a_num = parse_pdf_number(a) if a_nuc is None else None
            anchor_specs.append((a, normalize_compact(a), a_nuc, a_num))

        target_num = cell.numeric_value
        u_cmp = normalize_compact(f"{cell.unit} {cell.col_label}")
        geom_m = re.search(r"\b(AP|PA|LLAT|RLAT|ROT|ISO)\b", cell_ctx)
        target_geom = geom_m.group(1) if geom_m else ""
        wants_conc = "濃度" in cell.col_label or "bq/g" in u_cmp
        wants_qty = "数量" in cell.col_label and not wants_conc
        scales: list[tuple[float, str]] = [
            (1.0, ""),
            (0.01, "%→ratio"),
            (100.0, "ratio→%"),
            (1000.0, "MeV→keV/k→base"),
            (0.001, "keV→MeV/base→k"),
        ]
        if any(k in u_cmp for k in ("mbq", "msv")):
            scales.extend([(1e-6, "base→M"), (1e6, "M→base")])
        if any(k in u_cmp for k in ("gbq",)):
            scales.extend([(1e-9, "base→G"), (1e9, "G→base")])

        scored: list[tuple[float, PdfCandidate]] = []
        seen_keys: set[tuple[str, int, int, str]] = set()

        for pdf_name, pages in self.pages_by_pdf.items():
            pdf_path = str(self.path_by_name[pdf_name])
            for pg in pages:
                src_bonus = self._source_alignment_bonus(cell_ctx, cell.unit, pdf_name, pg)
                geom_x: float | None = None
                if target_geom:
                    for hdr_ln in pg.lines[:8]:
                        for hw in hdr_ln.words:
                            if hw.norm == target_geom:
                                geom_x = (hw.rect.x0 + hw.rect.x1) * 0.5
                                break
                        if geom_x is not None:
                            break

                # Find line indices matching any anchor on this page (storing actual page token!)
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
                            # Energy row anchor: match leftmost row key token (e.g. '0.662' or '1.0' in P116 表A.1)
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

                # Channel 1: Numeric equivalence / scale check across page's numeric spans
                if target_num is not None:
                    for ws in pg.num_spans:
                        assert ws.num is not None
                        # Do not match the row's own energy anchor token as the conversion coefficient value!
                        if (
                            ws.line_idx in anchor_lines
                            and pg.lines[ws.line_idx].words
                            and ws.rect == pg.lines[ws.line_idx].words[0].rect
                            and canonical_nuclide(anchor_lines[ws.line_idx]) is None
                        ):
                            continue

                        best_rel: float | None = None
                        scale_tag = ""
                        for mult, s_tag in scales:
                            scaled_pdf_val = ws.num * mult
                            denom = max(abs(target_num), 1e-30)
                            rel = abs(scaled_pdf_val - target_num) / denom
                            if rel <= 0.015 and (best_rel is None or rel < best_rel):  # within 1.5% (covers rounding)
                                best_rel = rel
                                scale_tag = s_tag
                        if best_rel is None:
                            continue

                        # Check if an anchor is on the same line or within 3 lines below (for daughter rows; exact line for energy rows)
                        matched_anchor = ""
                        anchor_dist = 999
                        for al_idx, a_str in anchor_lines.items():
                            max_d = 3 if canonical_nuclide(a_str) is not None else 0
                            if 0 <= ws.line_idx - al_idx <= max_d:
                                dist = ws.line_idx - al_idx
                                if dist < anchor_dist:
                                    anchor_dist = dist
                                    matched_anchor = a_str

                        # Skip ultra-common numbers (like 1.0, 0.0, 10.0, 100.0, 1e4..1e7) unless anchored when cell has anchors!
                        if not matched_anchor and anchors and (
                            ws.num in (0.0, 1.0, 2.0, 10.0, 100.0, 1e3, 1e4, 1e5, 1e6, 1e7)
                        ):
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

                        # Score: higher is better
                        score = (125.0 if is_exact else 100.0) - best_rel * 500.0 + src_bonus
                        if matched_anchor:
                            score += 200.0 - anchor_dist * 6.0
                        if scale_tag:
                            # Cancel scale penalty when converting Bq table -> kBq/MBq/GBq cell unit
                            unit_l = cell.unit.strip().lower()
                            if ("別表第一" in pg.section_hint or "数量及び濃度" in pg.section_hint) and (
                                (unit_l == "kbq" and "base→k" in scale_tag)
                                or (unit_l == "mbq" and "base→M" in scale_tag)
                                or (unit_l == "gbq" and "base→G" in scale_tag)
                            ):
                                score += 5.0
                            else:
                                score -= 25.0
                        if "表" in pg.section_hint:
                            score += 10.0

                        # Column disambiguation on multi-column tables (数量 vs 濃度; AP/PA/ROT/ISO)
                        if ("別表第一" in pg.section_hint or "数量及び濃度" in pg.section_hint) and (wants_qty or wants_conc):
                            row_nums = [s for s in pg.num_spans if s.line_idx == ws.line_idx]
                            if len(row_nums) >= 2:
                                if wants_qty:
                                    score += 22.0 if ws.rect == row_nums[0].rect else -15.0
                                elif wants_conc:
                                    score += 22.0 if ws.rect == row_nums[-1].rect else -15.0
                        if geom_x is not None and abs((ws.rect.x0 + ws.rect.x1) * 0.5 - geom_x) <= 28.0:
                            score += 22.0

                        # Guess row anchor even if cell had no anchor in its label: leftmost non-num token on line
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

                # Channel 2: Anchor-based row extraction (crucial when spreadsheet has a TYPO / NG value!)
                for al_idx, a_str in anchor_lines.items():
                    key = (pdf_name, pg.pdf_page, al_idx, f"ANCHOR:{a_str}")
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    is_nuc = canonical_nuclide(a_str) is not None
                    lo = al_idx
                    hi = min(len(pg.lines), al_idx + (3 if is_nuc else 1))
                    snippet = " / ".join(normalize_text(pg.lines[k].text) for k in range(lo, hi))
                    # Include column header hint for multi-column tables (like AP/PA/LLAT/RLAT/ROT/ISO or 数量/濃度)
                    for hdr_ln in pg.lines[:8]:
                        ht = normalize_text(hdr_ln.text)
                        if ("AP" in ht and "ISO" in ht) or ("数量(Bq)" in ht and "濃度" in ht):
                            snippet = f"[列: {ht}] {snippet}"
                            break
                    block_nums = [
                        ws for ws in pg.num_spans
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

        scored.sort(key=lambda item: item[0], reverse=True)
        out: list[PdfCandidate] = []
        used_page_line: set[tuple[str, int, str]] = set()
        for _, cand in scored:
            dedup_k = (cand.pdf_name, cand.pdf_page, cand.matched_token + "|" + cand.anchor_text)
            if dedup_k in used_page_line:
                continue
            used_page_line.add(dedup_k)
            cand.cand_id = f"C{len(out) + 1}"
            out.append(cand)
            if len(out) >= max_results:
                break
        return out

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

        # Fallback substring search across lines if query wasn't a standard nuclide ID
        q_cmp = normalize_compact(query)
        out: list[PdfCandidate] = []
        for pdf_name, pages in self.pages_by_pdf.items():
            pdf_path = str(self.path_by_name[pdf_name])
            for pg in pages:
                for l_idx, line in enumerate(pg.lines):
                    if q_cmp in line.norm_compact:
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


def locate_evidence_rect(
    page: fitz.Page,
    anchor_text: str,
    source_value_text: str,
) -> tuple[fitz.Rect | None, fitz.Rect | None]:
    """Deterministically find (value_rect, anchor_rect) on a PyMuPDF page.

    Uses the anchor's Y-coordinate band to disambiguate repeated numbers in dense tables.
    """
    raw_words = page.get_text("words")
    words_sorted = sorted(raw_words, key=lambda w: (round(w[1] / 3.5), w[0]))

    # Group into lines
    lines: list[list[tuple[fitz.Rect, str, str]]] = []
    for w in words_sorted:
        r = fitz.Rect(w[0], w[1], w[2], w[3])
        norm = normalize_text(w[4])
        if lines and abs(r.y0 - lines[-1][0][0].y0) <= 4.0:
            lines[-1].append((r, w[4], norm))
        else:
            lines.append([(r, w[4], norm)])
    for ln in lines:
        ln.sort(key=lambda item: item[0].x0)

    # 1. Locate anchor_rect(s)
    anchor_rects: list[fitz.Rect] = []
    anchor_clean = re.sub(r"\s*(MeV|keV)\s*$", "", anchor_text.strip(), flags=re.IGNORECASE)
    if anchor_clean:
        a_cmp = normalize_compact(anchor_clean)
        a_nuc = canonical_nuclide(anchor_clean)
        a_num = parse_pdf_number(anchor_clean) if a_nuc is None else None
        for ln in lines:
            if not ln:
                continue
            # Numeric energy anchor: prefer leftmost row-key column on the line
            if a_num is not None:
                r0, _, norm0 = ln[0]
                v0 = parse_pdf_number(norm0)
                if normalize_compact(norm0) == a_cmp or (
                    v0 is not None and abs(v0 - a_num) <= max(abs(a_num) * 1e-6, 1e-12)
                ):
                    anchor_rects.append(r0)
                    continue
            # Exact word or canonical nuclide match ('Co-60' <-> '60Co', 'Ba-137m' <-> '137mBa')
            for r, _, norm in ln:
                if normalize_compact(norm) == a_cmp or (a_nuc is not None and canonical_nuclide(norm) == a_nuc):
                    anchor_rects.append(r)
            # Multi-word span match (e.g. 'Cs - 137' or '遅発 γ 線')
            n = len(ln)
            for i in range(n):
                acc = ""
                u_rect = ln[i][0]
                for j in range(i, min(n, i + 5)):
                    acc += normalize_compact(ln[j][2])
                    u_rect = u_rect | ln[j][0]
                    if acc == a_cmp:
                        anchor_rects.append(u_rect)
                        break

    # 2. Locate candidate value_rects
    target_raw = normalize_text(source_value_text)
    # Extract primary numeric/value token if unit is attached (e.g. '30.1671 y' -> also try '30.1671')
    target_variants = [target_raw]
    first_tok = target_raw.split()[0] if target_raw.split() else ""
    if first_tok and first_tok not in target_variants:
        target_variants.append(first_tok)
    target_num = parse_pdf_number(first_tok) if first_tok else parse_pdf_number(target_raw)

    val_candidates: list[tuple[fitz.Rect, int]] = []  # (rect, match_tier: 0=exact full, 1=exact first tok, 2=numeric eq)
    for tier, variant in enumerate(target_variants):
        v_cmp = normalize_compact(_TRAIL_FOOTNOTE_RE.sub("", variant))
        if not v_cmp:
            continue
        for ln in lines:
            n = len(ln)
            for i in range(n):
                acc = ""
                u_rect = ln[i][0]
                for j in range(i, min(n, i + 4)):
                    tok_clean = _TRAIL_FOOTNOTE_RE.sub("", ln[j][2])
                    acc += normalize_compact(tok_clean)
                    u_rect = u_rect | ln[j][0]
                    if acc == v_cmp:
                        val_candidates.append((u_rect, tier))
                        break

    # Numeric fallback on the same page if formatting differed (e.g. '1e5' vs '1×105', '9.4399e-01' vs '9.4399E‒01')
    if not val_candidates and target_num is not None:
        for ln in lines:
            n = len(ln)
            for i in range(n):
                for span_len in (1, 2, 3, 4):
                    if i + span_len <= n:
                        joined = "".join(ln[k][2] for k in range(i, i + span_len))
                        v = parse_pdf_number(joined)
                        if v is not None and abs(v - target_num) <= max(abs(target_num) * 1e-4, 1e-12):
                            u_rect = ln[i][0]
                            for k in range(i + 1, i + span_len):
                                u_rect = u_rect | ln[k][0]
                            val_candidates.append((u_rect, 2))
                            break

    if not val_candidates:
        return (None, anchor_rects[0] if anchor_rects else None)

    if not anchor_rects:
        val_candidates.sort(key=lambda item: item[1])
        return (val_candidates[0][0], None)

    # 3. Pair (anchor_rect, val_rect) minimizing vertical offset (avoiding pairing an anchor rect with itself!)
    best_pair: tuple[fitz.Rect, fitz.Rect] | None = None
    best_cost = float("inf")
    for a_r in anchor_rects:
        for v_r, tier in val_candidates:
            if len(val_candidates) > 1 and v_r == a_r:
                continue
            dy = v_r.y0 - a_r.y0
            # In tables like Table A.1, row values are at dy ~ 0, daughter nuclides at 0 <= dy <= 48pt
            if -8.0 <= dy <= 55.0:
                cost = abs(dy) + tier * 6.0 + (0.0 if v_r.x0 >= a_r.x0 - 5 else 20.0)
            else:
                cost = 500.0 + abs(dy) + tier * 6.0
            if cost < best_cost:
                best_cost = cost
                best_pair = (v_r, a_r)

    assert best_pair is not None
    return best_pair
