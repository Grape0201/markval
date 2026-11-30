"""Vendor-neutral System One (/v1/systemone) decision model client using httpx."""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

import httpx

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


class SystemOneFilter:
    """Client for `/v1/systemone` endpoints to filter noisy extracted lines."""

    def __init__(
        self,
        model: str,
        base_url: str = DEFAULT_SYSTEMONE_BASE_URL,
        threshold: float = 0.5,
        timeout: float = 30.0,
        concurrency: int = 4,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.threshold = threshold
        self.timeout = timeout
        self.concurrency = max(1, concurrency)
        self._transport = transport

    def _endpoint(self) -> str:
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/systemone"
        return f"{self.base_url}/v1/systemone"

    def score_line(self, client: httpx.Client, item: LineContextItem) -> float:
        """Return P(keep) in [0.0, 1.0] for a single line; falls back to 1.0 on transient errors."""
        payload = {
            "model": self.model,
            "state": item.format_state(),
            "questions": _KEEP_QUESTION,
        }
        try:
            resp = client.post(self._endpoint(), json=payload)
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
