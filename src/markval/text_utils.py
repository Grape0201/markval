"""Pure text normalization, numeric/unit-scale parsing, and generic anchor extraction."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Sequence

_SUPERSCRIPT_MAP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
_SUP_EXP_AFTER_10_RE = re.compile(r"10([⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)")
_DASH_RE = re.compile(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212\uff0d]")
_TRAIL_FOOTNOTE_RE = re.compile(r"[*＊†‡§,，。)）\]］]+$")
_LEAD_PUNCT_RE = re.compile(r"^[(（\[［<＜≈~∼]+")
_PLAIN_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$")
_TIMES10_RE = re.compile(
    r"^([+-]?\d+(?:\.\d+)?)\s*[×xX✕]\s*10(?:\^([+-]?\d{1,2})|([+-]\d{1,2})|(\d{1,2}))$"
)
_UNIT_NUM_ANCHOR_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(\d+(?:\.\d+)?)\s*(MeV|keV|GeV|mm|cm|km|m|kg|mg|g|MPa|kPa|GPa|Pa|kN|N|kHz|MHz|GHz|Hz|kW|MW|W|mV|kV|V|mA|A|℃|°C|K)\b",
    re.IGNORECASE,
)
_LABEL_SPLIT_RE = re.compile(r"[\s/|｜・,，、()（）\[\]［］:：;；]+")
_PURE_UNIT_TOKENS: frozenset[str] = frozenset({
    "mm", "cm", "m", "km", "mg", "g", "kg", "t", "pa", "kpa", "mpa", "gpa",
    "n", "kn", "mn", "hz", "khz", "mhz", "ghz", "w", "kw", "mw", "v", "mv", "kv",
    "a", "ma", "s", "ms", "min", "h", "hr", "d", "y", "yr", "bq", "kbq", "mbq", "gbq",
    "sv", "msv", "usv", "gy", "psv", "mev", "kev", "gev", "c", "k", "j", "kj", "mj",
    "%", "％", "円", "千円", "万円", "億円", "個", "本", "枚", "回", "件",
})

COMMON_UNANCHORED_NUMBERS: frozenset[float] = frozenset(
    {0.0, 1.0, 2.0, 10.0, 100.0, 1e3, 1e4, 1e5, 1e6, 1e7}
)

BASE_NUMERIC_SCALES: tuple[tuple[float, str], ...] = (
    (1.0, ""),
    (0.01, "%→ratio"),
    (100.0, "ratio→%"),
    (1000.0, "k→base"),
    (0.001, "base→k"),
)

EXTENDED_NUMERIC_SCALES: tuple[tuple[float, str], ...] = (
    *BASE_NUMERIC_SCALES,
    (1e-6, "base→M"),
    (1e6, "M→base"),
    (1e-9, "base→G"),
    (1e9, "G→base"),
)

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
    """Normalize superscripts, dashes, PUA glyphs, and whitespace for PDF/sheet comparison."""
    # Preserve superscript powers of 10 before NFKC collapses '10⁴' -> '104'
    s = _SUP_EXP_AFTER_10_RE.sub(lambda m: f"10^{m.group(1).translate(_SUPERSCRIPT_MAP)}", s)
    s = s.replace("\ue43c", "/")  # Morisawa PUA slash glyph seen in some Japanese PDFs
    s = unicodedata.normalize("NFKC", s)
    s = _DASH_RE.sub("-", s)
    s = s.replace("\ufeff", "").replace("\u00a0", " ").replace("\u2009", " ").replace("\u3000", " ")
    return s.strip()


def normalize_compact(s: str) -> str:
    """Return lowercased, whitespace-stripped normalized text."""
    return re.sub(r"\s+", "", normalize_text(s)).lower()


def strip_trailing_footnote(s: str) -> str:
    """Remove trailing footnote/punctuation markers such as '*', '＊', '†', or commas."""
    return _TRAIL_FOOTNOTE_RE.sub("", s)


def parse_cell_float(val: object) -> float | None:
    """Convert a spreadsheet cell value to float, ignoring booleans and non-numeric text."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(val) else None
    s = _DASH_RE.sub("-", str(val).strip().replace(",", ""))
    try:
        num = float(s)
        return num if math.isfinite(num) else None
    except ValueError:
        return None


def parse_pdf_number(token: str) -> float | None:
    """Parse plain, E-scientific, or 'a×10b' / 'a×10^b' numbers from PDF tokens."""
    s = strip_trailing_footnote(normalize_text(token))
    if not s or s.startswith("<"):
        return None
    s_clean = _LEAD_PUNCT_RE.sub("", s).replace(",", "")
    if _PLAIN_NUM_RE.match(s_clean):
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


def match_numeric_with_scales(
    source_val: float,
    target_val: float,
    scales: Sequence[tuple[float, str]] = EXTENDED_NUMERIC_SCALES,
    max_rel_error: float = 0.015,
) -> tuple[float, str] | None:
    """Return (best_rel_error, scale_tag) if source_val matches target_val within max_rel_error."""
    denom = max(abs(target_val), 1e-30)
    best_rel: float | None = None
    best_tag = ""
    for mult, tag in scales:
        rel = abs(source_val * mult - target_val) / denom
        if rel <= max_rel_error and (best_rel is None or rel < best_rel):
            best_rel = rel
            best_tag = tag
    return (best_rel, best_tag) if best_rel is not None else None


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
    """Extract domain-agnostic anchors (identifiers, unit-qualified values, keywords, and optional nuclide IDs)."""
    norm = normalize_text(text)
    anchors: list[str] = []

    def _add(a: str) -> None:
        if a and a not in anchors:
            anchors.append(a)

    # 1. Nuclide IDs (domain-specific convenience when radiation sheets are checked)
    for m in re.finditer(r"(?<![A-Za-z])([A-Z][a-z]?)\s*-\s*(\d{1,3}[mnqp]?)(?![A-Za-z0-9])", norm):
        if m.group(1) in _ELEMENT_SYMBOLS:
            _add(f"{m.group(1)}-{m.group(2)}")
    for m in re.finditer(r"(?<![A-Za-z0-9.])(\d{1,3})([mnqp]?)(\s*)([A-Z][a-z]?)(?![A-Za-z0-9])", norm):
        mass, iso, sp, sym = m.group(1), m.group(2), m.group(3), m.group(4)
        if sym in _ELEMENT_SYMBOLS and (not sp or len(sym) == 2):
            _add(f"{sym}-{mass}{iso}")
    for m in re.finditer(r"(?<![A-Za-z])([A-Z][a-z]?)(\d{1,3}[mnqp]?)(?![A-Za-z0-9])", norm):
        if m.group(1) in _ELEMENT_SYMBOLS:
            _add(f"{m.group(1)}-{m.group(2)}")
    if "トリチウム" in norm:
        _add("H-3")
    for jp_name, sym in _JP_ELEMENT_MAP.items():
        if "-" not in sym and jp_name in norm:
            for m in re.finditer(rf"{re.escape(jp_name)}\s*-?\s*(\d{{1,3}}[mnqp]?)", norm):
                _add(f"{sym}-{m.group(1)}")

    # 2. Unit-qualified numeric anchors (e.g. '0.662 MeV', '511 keV', '20 ℃', '100 mm')
    for m in _UNIT_NUM_ANCHOR_RE.finditer(norm):
        raw_num, unit = m.group(1), m.group(2).lower()
        if unit == "kev":
            val = float(raw_num) * 0.001
            _add(f"{val:g}")
        _add(raw_num)

    # 3. General alphanumeric codes, material grades, standards, and descriptive tokens
    for tok in _LABEL_SPLIT_RE.split(norm):
        t = tok.strip(".-_*＊†‡§")
        if len(t) < 2:
            continue
        if t.lower() in _PURE_UNIT_TOKENS:
            continue
        if parse_pdf_number(t) is not None:
            continue
        _add(t)

    return anchors
