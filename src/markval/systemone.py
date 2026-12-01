"""Vendor-neutral System One (/v1/systemone) decision model client using httpx."""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

import httpx

from .local_llm import deterministic_fallback_row
from .models import (
    EvidenceRow,
    MatchStatus,
    PdfCandidate,
    SheetInputCell,
    format_doc_location,
)
from .progress import progress_task

DEFAULT_SYSTEMONE_MODEL = os.environ.get("MARKVAL_SYSTEMONE_MODEL", "").strip()
DEFAULT_SYSTEMONE_BASE_URL = (
    os.environ.get("MARKVAL_SYSTEMONE_BASE_URL", "").strip() or "http://localhost:11434"
)

_logger = logging.getLogger(__name__)

_KEEP_QUESTION = {
    "keep_record": {
        "type": "choice",
        "instructions": (
            "Should numeric values on the target line be kept as reference constants, "
            "parameters, limits, or table data for engineering calculations, or dropped as noise "
            "(page numbers, publication/chapter/section numbers, years, copyright, or incidental prose)?"
        ),
        "criteria": {
            "keep": "Technical constant, coefficient, limit, conversion factor, or table/specification value.",
            "drop": "Page number, publication ID, section/clause number, year/date, copyright, or incidental prose number.",
        },
    }
}


@dataclass(frozen=True)
class LineContextItem:
    """Context for a single candidate line to be judged by a System One model."""

    key: tuple[int, int]
    pdf_name: str
    pdf_page: int
    section_hint: str
    prev_line: str
    target_line: str
    next_line: str
    anchor_text: str
    sample_tokens: Sequence[str]

    def format_state(self) -> str:
        tokens = ", ".join(self.sample_tokens[:8])
        lines = [
            f"PDF: {self.pdf_name} (p.{self.pdf_page})",
            f"Section: {self.section_hint or '(none)'}",
            f"Prev line: {self.prev_line or '(none)'}",
            f"Target line: {self.target_line}",
            f"Next line: {self.next_line or '(none)'}",
            f"Detected anchor: {self.anchor_text or '(none)'} | Numeric tokens: {tokens}",
        ]
        return "\n".join(lines)


def resolve_systemone_api_key(api_key: str | None = None) -> str:
    """Resolve System One API key from explicit argument or MARKVAL_SYSTEMONE_API_KEY."""
    if api_key is not None:
        return api_key.strip()
    return os.environ.get("MARKVAL_SYSTEMONE_API_KEY", "").strip()


def _build_systemone_headers(api_key: str) -> dict[str, str]:
    if not api_key:
        return {}
    return {"Authorization": f"Bearer {api_key}"}


def _build_systemone_endpoint(base_url: str) -> str:
    cleaned = base_url.rstrip("/")
    if cleaned.endswith("/v1"):
        return f"{cleaned}/systemone"
    return f"{cleaned}/v1/systemone"


class SystemOneFilter:
    """Client for `/v1/systemone` endpoints to filter noisy extracted lines."""

    def __init__(
        self,
        model: str,
        base_url: str = DEFAULT_SYSTEMONE_BASE_URL,
        api_key: str | None = None,
        threshold: float = 0.5,
        timeout: float = 30.0,
        concurrency: int = 4,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = resolve_systemone_api_key(api_key)
        self.threshold = threshold
        self.timeout = timeout
        self.concurrency = max(1, concurrency)
        self._transport = transport

    def _endpoint(self) -> str:
        return _build_systemone_endpoint(self.base_url)

    def score_line(self, client: httpx.Client, item: LineContextItem) -> float:
        """Return P(keep) in [0.0, 1.0] for a single line; falls back to 1.0 on transient errors."""
        payload = {
            "model": self.model,
            "state": item.format_state(),
            "questions": _KEEP_QUESTION,
        }
        try:
            resp = client.post(
                self._endpoint(),
                json=payload,
                headers=_build_systemone_headers(self.api_key),
            )
            resp.raise_for_status()
            data = resp.json()
            ans = data.get("answers", {}).get("keep_record", {})
            probs = ans.get("probabilities", {})
            if "keep" in probs:
                return float(probs["keep"])
            return 1.0 if ans.get("choice", "keep") == "keep" else 0.0
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            _logger.warning("System One call failed for %s p.%d: %s", item.pdf_name, item.pdf_page, exc)
            return 1.0

    def filter_keys(self, items: Sequence[LineContextItem]) -> set[tuple[int, int]]:
        """Return the set of `item.key` whose P(keep) >= threshold."""
        if not items:
            return set()
        limits = httpx.Limits(
            max_connections=self.concurrency + 2,
            max_keepalive_connections=self.concurrency,
        )
        kept: set[tuple[int, int]] = set()
        with (
            progress_task(f"System One filtering ({self.model})", total=len(items)) as task,
            httpx.Client(timeout=self.timeout, limits=limits, transport=self._transport) as client,
        ):
            if self.concurrency == 1 or len(items) == 1:
                for item in items:
                    if self.score_line(client, item) >= self.threshold:
                        kept.add(item.key)
                    task.advance(1)
            else:
                with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
                    future_to_key = {
                        pool.submit(self.score_line, client, item): item.key
                        for item in items
                    }
                    for fut in as_completed(future_to_key):
                        if fut.result() >= self.threshold:
                            kept.add(future_to_key[fut])
                        task.advance(1)
        return kept


def _format_match_state(cell: SheetInputCell, cands: Sequence[PdfCandidate]) -> str:
    lines = [
        (
            f'[{cell.item_id}] シート={cell.sheet_name}!{cell.cell_ref} | 行見出し="{cell.row_label}" | '
            f'列見出し="{cell.col_label}" | 入力値={cell.raw_value} | 単位="{cell.unit}" | 備考="{cell.context_note}"'
        )
    ]
    for c in cands:
        doc_p = f"記載p.{c.doc_page}" if c.doc_page else ""
        lines.append(
            f'  - {c.cand_id}: {c.pdf_name} PDF_p.{c.pdf_page} ({doc_p} {c.section_hint}) '
            f'[{c.match_kind}] anchor="{c.anchor_text}" token="{c.matched_token}" | 行抜粋: {c.line_snippet}'
        )
    return "\n".join(lines)


def _build_candidate_question(cands: Sequence[PdfCandidate]) -> dict:
    criteria: dict[str, str] = {
        c.cand_id: (
            f'{c.pdf_name} p.{c.pdf_page} [{c.match_kind}] '
            f'anchor="{c.anchor_text}" token="{c.matched_token}"'
        )
        for c in cands
    }
    criteria["none"] = "候補の中に対応する根拠が見当たらない"
    return {
        "candidate": {
            "type": "choice",
            "instructions": (
                "Choose the single best PDF candidate (C1..Ck) that serves as the evidence source "
                "for the target input cell based on item name, condition, unit, and numeric value, "
                "or choose 'none' if no candidate matches."
            ),
            "criteria": criteria,
        }
    }


def _unresolved_evidence_row(cell: SheetInputCell, notes: str) -> EvidenceRow:
    return EvidenceRow(
        item_id=cell.item_id,
        sheet_name=cell.sheet_name,
        cell_ref=cell.cell_ref,
        item_label=cell.combined_label,
        sheet_value=cell.raw_value,
        unit=cell.unit,
        status="UNRESOLVED",
        notes=notes,
    )


class SystemOneMatcher:
    """Client for `/v1/systemone` endpoints to match input cells against PDF candidates."""

    def __init__(
        self,
        model: str,
        base_url: str = DEFAULT_SYSTEMONE_BASE_URL,
        api_key: str | None = None,
        ok_threshold: float = 0.8,
        warn_threshold: float = 0.5,
        timeout: float = 30.0,
        concurrency: int = 4,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = resolve_systemone_api_key(api_key)
        self.ok_threshold = ok_threshold
        self.warn_threshold = warn_threshold
        self.timeout = timeout
        self.concurrency = max(1, concurrency)
        self._transport = transport

    def _endpoint(self) -> str:
        return _build_systemone_endpoint(self.base_url)

    def _score_to_status(self, score: float) -> MatchStatus:
        if score >= self.ok_threshold:
            return "OK"
        if score >= self.warn_threshold:
            return "WARN"
        return "UNRESOLVED"

    def match_cell(
        self,
        client: httpx.Client,
        cell: SheetInputCell,
        cands: list[PdfCandidate],
    ) -> EvidenceRow:
        """Select the best candidate for a single cell via `/v1/systemone` using returned probability."""
        if not cands:
            return _unresolved_evidence_row(cell, "一致する候補が見つかりませんでした")

        cand_lookup = {c.cand_id: c for c in cands}
        payload = {
            "model": self.model,
            "state": _format_match_state(cell, cands),
            "questions": _build_candidate_question(cands),
        }
        try:
            resp = client.post(
                self._endpoint(),
                json=payload,
                headers=_build_systemone_headers(self.api_key),
            )
            resp.raise_for_status()
            data = resp.json()
            ans = data.get("answers", {}).get("candidate", {})
            probs_raw = ans.get("probabilities", {})
            probs: dict[str, float] = (
                {str(k): float(v) for k, v in probs_raw.items()}
                if isinstance(probs_raw, dict)
                else {}
            )
            choice = str(ans.get("choice") or "").strip()
            if not choice and probs:
                choice = max(probs, key=lambda k: probs[k])
            if not choice:
                choice = "none"
            score = probs.get(choice, 1.0 if choice != "none" else 0.0)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            _logger.warning("System One match failed for %s (%s!%s): %s", cell.item_id, cell.sheet_name, cell.cell_ref, exc)
            fb = deterministic_fallback_row(cell, cands)
            fb.notes = f"[SystemOneフォールバック: {exc}] {fb.notes}"
            return fb

        if choice == "none" or choice not in cand_lookup:
            return _unresolved_evidence_row(cell, f"SystemOne: 該当根拠なし ({choice} p={score:.2f})")

        chosen = cand_lookup[choice]
        status = self._score_to_status(score)
        if status == "UNRESOLVED":
            return _unresolved_evidence_row(
                cell,
                f"SystemOne: {choice} の一致度不足 (p={score:.2f} < {self.warn_threshold:.2f})",
            )

        return EvidenceRow(
            item_id=cell.item_id,
            sheet_name=cell.sheet_name,
            cell_ref=cell.cell_ref,
            item_label=cell.combined_label,
            sheet_value=cell.raw_value,
            unit=cell.unit,
            source_pdf=chosen.pdf_name,
            pdf_page=chosen.pdf_page,
            doc_page=format_doc_location(chosen.doc_page, chosen.section_hint),
            anchor_text=chosen.anchor_text,
            source_value_text=chosen.matched_token,
            status=status,
            notes=f"SystemOne: {choice} (一致度={score:.2f})",
            anchor_bbox=chosen.anchor_bbox,
            value_bbox=chosen.value_bbox,
        )

    def match_all(
        self,
        cell_candidates: Sequence[tuple[SheetInputCell, list[PdfCandidate]]],
    ) -> list[EvidenceRow]:
        """Match all input cells against their PDF candidates, preserving input order."""
        if not cell_candidates:
            return []
        results: list[EvidenceRow | None] = [None] * len(cell_candidates)
        limits = httpx.Limits(
            max_connections=self.concurrency + 2,
            max_keepalive_connections=self.concurrency,
        )
        with (
            progress_task(f"System One matching ({self.model})", total=len(cell_candidates)) as task,
            httpx.Client(timeout=self.timeout, limits=limits, transport=self._transport) as client,
        ):
            if self.concurrency == 1 or len(cell_candidates) == 1:
                for idx, (cell, cands) in enumerate(cell_candidates):
                    task.update(description=f"Matching {cell.item_id} ({cell.sheet_name}!{cell.cell_ref})")
                    results[idx] = self.match_cell(client, cell, cands)
                    task.advance(1)
            else:
                with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
                    future_to_idx = {
                        pool.submit(self.match_cell, client, cell, cands): idx
                        for idx, (cell, cands) in enumerate(cell_candidates)
                    }
                    for fut in as_completed(future_to_idx):
                        idx = future_to_idx[fut]
                        results[idx] = fut.result()
                        task.advance(1)
        return [r for r in results if r is not None]


def match_cells_with_systemone(
    cell_candidates: Sequence[tuple[SheetInputCell, list[PdfCandidate]]],
    model: str = DEFAULT_SYSTEMONE_MODEL or "kev:latest",
    base_url: str = DEFAULT_SYSTEMONE_BASE_URL,
    api_key: str | None = None,
    ok_threshold: float = 0.8,
    warn_threshold: float = 0.5,
    concurrency: int = 4,
    transport: httpx.BaseTransport | None = None,
) -> list[EvidenceRow]:
    """Match input cells against PDF candidates using a `/v1/systemone` decision model."""
    matcher = SystemOneMatcher(
        model=model,
        base_url=base_url,
        api_key=api_key,
        ok_threshold=ok_threshold,
        warn_threshold=warn_threshold,
        concurrency=concurrency,
        transport=transport,
    )
    return matcher.match_all(cell_candidates)
