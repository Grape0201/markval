"""Data models for markval."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .text_utils import canonical_nuclide, normalize_compact

MatchStatus = Literal["OK", "WARN", "NG", "UNRESOLVED"]

_VALID_STATUSES: dict[str, MatchStatus] = {
    "OK": "OK",
    "WARN": "WARN",
    "NG": "NG",
    "UNRESOLVED": "UNRESOLVED",
}


def parse_match_status(raw: object) -> MatchStatus:
    """Normalize an arbitrary status value into a valid MatchStatus."""
    key = str(raw or "UNRESOLVED").strip().upper()
    return _VALID_STATUSES.get(key, "UNRESOLVED")


def format_doc_location(doc_page: str, section_hint: str) -> str:
    """Format a human-readable document page + section string."""
    parts = [p for p in (f"p.{doc_page}" if doc_page else "", section_hint) if p]
    return " ".join(parts)


def parse_bbox(raw: object) -> list[float] | None:
    """Parse a 4-element [x0, y0, x1, y1] bounding box from a sequence or comma/space-separated string."""
    if raw is None:
        return None
    if isinstance(raw, str):
        cleaned = raw.strip().strip("[]()")
        if not cleaned:
            return None
        parts: Sequence[object] = [p for p in re.split(r"[\s,]+", cleaned) if p]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        parts = raw
    else:
        return None

    if len(parts) != 4:
        return None
    vals: list[float] = []
    for p in parts:
        if isinstance(p, bool):
            return None
        try:
            v = float(str(p).strip())
        except ValueError:
            return None
        if not math.isfinite(v):
            return None
        vals.append(round(v, 2))
    if vals[2] <= vals[0] or vals[3] <= vals[1]:
        return None
    return vals


def format_bbox(bbox: Sequence[float] | None) -> str:
    """Format a 4-element bounding box as 'x0,y0,x1,y1', or '' if absent/invalid."""
    parsed = parse_bbox(bbox)
    if parsed is None:
        return ""
    return ",".join(f"{v:.2f}" for v in parsed)


def dedupe_candidates(candidates: Sequence[PdfCandidate], max_results: int) -> list[PdfCandidate]:
    """Deduplicate PDF candidates preserving order and assign sequential C1..Cn IDs."""
    out: list[PdfCandidate] = []
    seen_tokens: set[tuple[str, int, str, str]] = set()
    seen_bboxes: set[tuple[str, int, tuple[float, ...]]] = set()
    for cand in candidates:
        anc_key = canonical_nuclide(cand.anchor_text) or normalize_compact(cand.anchor_text)
        tok_key = (cand.pdf_name, cand.pdf_page, anc_key, cand.matched_token)
        bbox_key = (
            (cand.pdf_name, cand.pdf_page, tuple(cand.value_bbox))
            if cand.value_bbox and cand.match_kind not in ("anchor_row", "curated_anchor_row")
            else None
        )
        if tok_key in seen_tokens or (bbox_key is not None and bbox_key in seen_bboxes):
            continue
        seen_tokens.add(tok_key)
        if bbox_key is not None:
            seen_bboxes.add(bbox_key)
        out.append(cand.model_copy(update={"cand_id": f"C{len(out) + 1}"}))
        if len(out) >= max_results:
            break
    return out


class SheetInputCell(BaseModel):
    """A constant input cell extracted from a calculation spreadsheet."""

    item_id: str = Field(description="Marker ID such as #1, #2")
    sheet_name: str
    cell_ref: str = Field(description="Excel coordinate such as C5")
    row_label: str = ""
    col_label: str = ""
    unit: str = ""
    raw_value: float | int | str
    numeric_value: float | None = None
    display_text: str = ""
    context_note: str = ""
    fill_color: str = ""

    @property
    def combined_label(self) -> str:
        parts = [p for p in (self.row_label, self.col_label) if p]
        return " / ".join(parts) if parts else self.cell_ref


class ColorGroup(BaseModel):
    """A group of constant (data-only) cells sharing the same fill color."""

    color_key: str = Field(description="Normalized fill key such as '#FFF2CC' or 'none'")
    hex_rgb: str = ""
    label: str = ""
    count: int = 0
    samples: list[str] = Field(default_factory=list)


class PdfCandidate(BaseModel):
    """A candidate source location in a reference PDF."""

    cand_id: str
    pdf_name: str
    pdf_path: str
    pdf_page: int = Field(description="1-based PDF page number")
    doc_page: str = ""
    section_hint: str = ""
    anchor_text: str = ""
    matched_token: str = ""
    line_snippet: str = ""
    numeric_value: float | None = None
    match_kind: str = ""
    rel_error: float | None = None
    anchor_bbox: list[float] | None = None  # [x0, y0, x1, y1] in PDF pt
    value_bbox: list[float] | None = None  # [x0, y0, x1, y1] in PDF pt


class EvidenceRow(BaseModel):
    """One row of the evidence summary table (3_evidence_table.xlsx)."""

    item_id: str
    sheet_name: str
    cell_ref: str
    item_label: str
    sheet_value: float | int | str
    unit: str = ""
    source_pdf: str = ""
    pdf_page: int | None = None
    doc_page: str = ""
    anchor_text: str = ""
    source_value_text: str = ""
    status: MatchStatus = "UNRESOLVED"
    notes: str = ""
    anchor_bbox: list[float] | None = None  # [x0, y0, x1, y1] in PDF pt
    value_bbox: list[float] | None = None  # [x0, y0, x1, y1] in PDF pt


class CuratedRecord(BaseModel):
    """One curated reference entry stored in a per-literature JSON library."""

    id: str
    pdf_page: int = Field(description="1-based PDF page number")
    doc_page: str = ""
    section: str = ""
    anchor_text: str = ""
    raw_anchor: str = ""
    quantity: str = ""
    source_token: str = ""
    numeric_value: float | None = None
    unit: str = ""
    anchor_bbox: list[float] | None = None  # [x0, y0, x1, y1] in PDF pt
    value_bbox: list[float] | None = None  # [x0, y0, x1, y1] in PDF pt
    notes: str = ""  # Disambiguation / usage notes for LLM & human auditors
    origin: Literal["auto", "llm", "human"] = "auto"
    verified: bool = False


class SourceLibraryDoc(BaseModel):
    """Per-literature curated JSON library file."""

    schema_version: int = 1
    source_pdf: str
    pdf_path: str = ""
    original_pdf_path: str = ""
    pdf_sha256: str = ""
    total_pages: int = 0
    category: str = ""
    records: list[CuratedRecord] = Field(default_factory=list)


def default_cache_dir() -> Path:
    """Resolve the root markval cache directory from MARKVAL_CACHE_DIR or ~/.cache/markval."""
    env_dir = (os.environ.get("MARKVAL_CACHE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".cache" / "markval"

