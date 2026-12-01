"""Yomitoku OCR API client, coordinate mapping, and disk/memory page cache."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import httpx
import pymupdf as fitz
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field

from .models import default_cache_dir
from .progress import progress_task

load_dotenv()

DEFAULT_OCR_BASE_URL = (
    os.environ.get("MARKVAL_OCR_BASE_URL")
    or os.environ.get("YOMITOKU_BASE_URL")
    or "http://127.0.0.1:8000"
).strip()
DEFAULT_OCR_DPI = 200
DEFAULT_OCR_CONCURRENCY = 2
DEFAULT_OCR_TIMEOUT = 120.0

_logger = logging.getLogger(__name__)


class MissingOcrApiKeyError(ValueError):
    """Raised when Yomitoku OCR API is invoked in strict mode without an API key."""


@dataclass(frozen=True)
class OcrWordBox:
    """A single recognized word token mapped into PyMuPDF page-point coordinates."""

    x0: float
    y0: float
    x1: float
    y1: float
    text: str

    def to_rect(self) -> fitz.Rect:
        return fitz.Rect(self.x0, self.y0, self.x1, self.y1)


class OcrWordPrediction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    points: list[list[float]] = Field(default_factory=list)
    polygon: list[list[float]] | None = None
    content: str = ""
    direction: str = "horizontal"
    rec_score: float = 1.0
    det_score: float = 1.0


class OcrDocumentResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    words: list[OcrWordPrediction] = Field(default_factory=list)


class OcrAnalyzeResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    analysis_id: str = ""
    rotation: int | None = None
    result: OcrDocumentResult = Field(default_factory=OcrDocumentResult)


@dataclass(frozen=True)
class _RenderPayload:
    pdf_page: int
    page_rect: fitz.Rect
    img_width: int
    img_height: int
    png_bytes: bytes


def default_ocr_cache_dir() -> Path:
    env_dir = (os.environ.get("MARKVAL_OCR_CACHE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return default_cache_dir() / "ocr"


def resolve_ocr_base_url(base_url: str | None = None) -> str:
    if base_url is not None and base_url.strip():
        return base_url.strip().rstrip("/")
    env_url = (os.environ.get("MARKVAL_OCR_BASE_URL") or os.environ.get("YOMITOKU_BASE_URL") or "").strip()
    return (env_url or DEFAULT_OCR_BASE_URL).rstrip("/")


def resolve_ocr_api_key(api_key: str | None = None) -> str:
    if api_key is not None:
        return api_key.strip()
    return (os.environ.get("MARKVAL_OCR_API_KEY") or os.environ.get("YOMITOKU_API_KEY") or "").strip()


def resolve_ocr_dpi(dpi: int | None = None) -> int:
    if dpi is not None:
        return max(72, dpi)
    raw = (os.environ.get("MARKVAL_OCR_DPI") or "").strip()
    if raw.isdigit():
        return max(72, int(raw))
    return DEFAULT_OCR_DPI


def _build_ocr_endpoint(base_url: str) -> str:
    cleaned = base_url.rstrip("/")
    if cleaned.endswith("/document/analyze"):
        return cleaned
    if cleaned.endswith("/studio/v1"):
        return f"{cleaned}/document/analyze"
    return f"{cleaned}/studio/v1/document/analyze"


def page_has_visual_content(page: fitz.Page) -> bool:
    """Return True if a PDF page contains images, vector drawings, or Form XObjects."""
    return bool(page.get_images(full=True) or page.get_drawings() or page.get_xobjects())


def _predictions_to_word_boxes(
    words: Sequence[OcrWordPrediction],
    page_rect: fitz.Rect,
    img_width: int,
    img_height: int,
) -> list[OcrWordBox]:
    """Convert Yomitoku pixel-space word predictions into PDF-point OcrWordBox items."""
    if img_width <= 0 or img_height <= 0:
        return []

    sx = page_rect.width / float(img_width)
    sy = page_rect.height / float(img_height)
    out: list[OcrWordBox] = []

    for wp in words:
        if not wp.content or not wp.content.strip():
            continue
        pts = wp.polygon if wp.polygon else wp.points
        if not pts:
            continue
        xs = [float(p[0]) for p in pts if len(p) >= 2]
        ys = [float(p[1]) for p in pts if len(p) >= 2]
        if not xs or not ys:
            continue

        x0 = page_rect.x0 + min(xs) * sx
        y0 = page_rect.y0 + min(ys) * sy
        x1 = page_rect.x0 + max(xs) * sx
        y1 = page_rect.y0 + max(ys) * sy
        if x1 <= x0:
            x1 = x0 + 1.0
        if y1 <= y0:
            y1 = y0 + 1.0

        matches = list(re.finditer(r"\S+", wp.content))
        if len(matches) <= 1:
            out.append(OcrWordBox(x0=x0, y0=y0, x1=x1, y1=y1, text=matches[0].group(0)))
            continue

        total_len = max(len(wp.content), 1)
        if wp.direction == "vertical":
            span_h = y1 - y0
            for m in matches:
                wy0 = y0 + span_h * (m.start() / total_len)
                wy1 = y0 + span_h * (m.end() / total_len)
                out.append(OcrWordBox(x0=x0, y0=wy0, x1=x1, y1=wy1, text=m.group(0)))
        else:
            span_w = x1 - x0
            for m in matches:
                wx0 = x0 + span_w * (m.start() / total_len)
                wx1 = x0 + span_w * (m.end() / total_len)
                out.append(OcrWordBox(x0=wx0, y0=y0, x1=wx1, y1=y1, text=m.group(0)))

    return out


class YomitokuOcrClient:
    """Client for Yomitoku `/studio/v1/document/analyze` with memory & disk caching."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        dpi: int | None = None,
        concurrency: int = DEFAULT_OCR_CONCURRENCY,
        timeout: float = DEFAULT_OCR_TIMEOUT,
        cache_dir: str | Path | None = None,
        strict: bool = False,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = resolve_ocr_base_url(base_url)
        self.api_key = resolve_ocr_api_key(api_key)
        self.dpi = resolve_ocr_dpi(dpi)
        self.concurrency = max(1, concurrency)
        self.timeout = timeout
        self.cache_dir = Path(cache_dir).expanduser() if cache_dir is not None else default_ocr_cache_dir()
        self.strict = strict
        self._transport = transport

        self._lock = threading.Lock()
        self._mem_cache: dict[tuple[str, int, int], list[OcrWordBox]] = {}
        self._doc_hash_cache: dict[str, str] = {}
        self._warned_missing_key = False
        self._warned_unreachable = False

    def _endpoint(self) -> str:
        return _build_ocr_endpoint(self.base_url)

    def _doc_sha256(self, doc: fitz.Document) -> str:
        doc_name = getattr(doc, "name", None) or ""
        if doc_name:
            path = Path(doc_name)
            if path.is_file():
                stat = path.stat()
                cache_key = f"{path.resolve()}:{stat.st_mtime_ns}:{stat.st_size}"
                with self._lock:
                    cached = self._doc_hash_cache.get(cache_key)
                if cached is not None:
                    return cached
                h = hashlib.sha256()
                with path.open("rb") as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(chunk)
                digest = h.hexdigest()
                with self._lock:
                    self._doc_hash_cache[cache_key] = digest
                return digest

        mem_key = f"mem:{id(doc)}:{len(doc)}"
        with self._lock:
            cached = self._doc_hash_cache.get(mem_key)
        if cached is not None:
            return cached
        digest = hashlib.sha256(doc.tobytes()).hexdigest()
        with self._lock:
            self._doc_hash_cache[mem_key] = digest
        return digest

    def _cache_path(self, doc_sha256: str, pdf_page: int) -> Path:
        return self.cache_dir / f"{doc_sha256}_p{pdf_page}_dpi{self.dpi}.json"

    def _load_cached_words(self, doc_sha256: str, pdf_page: int) -> list[OcrWordBox] | None:
        mem_key = (doc_sha256, pdf_page, self.dpi)
        with self._lock:
            if mem_key in self._mem_cache:
                return self._mem_cache[mem_key]

        path = self._cache_path(doc_sha256, pdf_page)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            words = [
                OcrWordBox(
                    x0=float(w["x0"]),
                    y0=float(w["y0"]),
                    x1=float(w["x1"]),
                    y1=float(w["y1"]),
                    text=str(w["text"]),
                )
                for w in raw.get("words", [])
            ]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            _logger.warning("Ignoring corrupt OCR cache %s: %s", path, exc)
            return None

        with self._lock:
            self._mem_cache[mem_key] = words
        return words

    def _save_cached_words(
        self,
        doc_sha256: str,
        pdf_page: int,
        words: Sequence[OcrWordBox],
        analysis_id: str = "",
    ) -> None:
        mem_key = (doc_sha256, pdf_page, self.dpi)
        word_list = list(words)
        with self._lock:
            self._mem_cache[mem_key] = word_list

        path = self._cache_path(doc_sha256, pdf_page)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "doc_sha256": doc_sha256,
                "pdf_page": pdf_page,
                "dpi": self.dpi,
                "analysis_id": analysis_id,
                "words": [
                    {"x0": w.x0, "y0": w.y0, "x1": w.x1, "y1": w.y1, "text": w.text}
                    for w in word_list
                ],
            }
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            _logger.warning("Failed to write OCR cache %s: %s", path, exc)

    def _check_api_key(self) -> bool:
        if self.api_key:
            return True
        if self.strict:
            raise MissingOcrApiKeyError(
                "Yomitoku OCR API key is required. Set MARKVAL_OCR_API_KEY / YOMITOKU_API_KEY or pass --ocr-api-key."
            )
        with self._lock:
            if not self._warned_missing_key:
                self._warned_missing_key = True
                _logger.warning(
                    "Yomitoku OCR API key is not set (MARKVAL_OCR_API_KEY / YOMITOKU_API_KEY); "
                    "skipping OCR for textless PDF pages."
                )
        return False

    def _analyze_payload(
        self,
        client: httpx.Client,
        doc_sha256: str,
        payload: _RenderPayload,
    ) -> list[OcrWordBox]:
        doc_id = f"markval-{doc_sha256[:24]}"
        page_id = f"page-{payload.pdf_page}"
        png_sha = hashlib.sha256(payload.png_bytes).hexdigest()
        op_id = hashlib.sha256(f"{doc_id}:{page_id}:{png_sha}".encode("ascii")).hexdigest()

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "image/png",
            "X-Yomitoku-Operation-ID": op_id,
            "X-Yomitoku-Document-ID": doc_id,
            "X-Yomitoku-Page-ID": page_id,
        }
        try:
            resp = client.post(self._endpoint(), content=payload.png_bytes, headers=headers)
            resp.raise_for_status()
            parsed = OcrAnalyzeResponse.model_validate(resp.json())
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            if self.strict:
                raise
            with self._lock:
                should_warn = not self._warned_unreachable or not isinstance(exc, httpx.ConnectError)
                if isinstance(exc, httpx.ConnectError):
                    self._warned_unreachable = True
            if should_warn:
                _logger.warning(
                    "Yomitoku OCR request failed for %s p.%d (%s): %s",
                    doc_id,
                    payload.pdf_page,
                    self._endpoint(),
                    exc,
                )
            return []

        words = _predictions_to_word_boxes(
            parsed.result.words,
            payload.page_rect,
            payload.img_width,
            payload.img_height,
        )
        self._save_cached_words(doc_sha256, payload.pdf_page, words, analysis_id=parsed.analysis_id)
        return words

    def extract_page_words(self, page: fitz.Page) -> list[OcrWordBox]:
        """Return OCR word boxes in PDF points for a single textless page."""
        if not page_has_visual_content(page):
            return []
        doc = page.parent
        page_num = page.number
        if doc is None or page_num is None:
            return []
        doc_sha256 = self._doc_sha256(doc)
        pdf_page = int(page_num) + 1

        cached = self._load_cached_words(doc_sha256, pdf_page)
        if cached is not None:
            return cached
        if not self._check_api_key():
            return []

        pix = page.get_pixmap(dpi=self.dpi)
        payload = _RenderPayload(
            pdf_page=pdf_page,
            page_rect=fitz.Rect(page.rect),
            img_width=pix.width,
            img_height=pix.height,
            png_bytes=pix.tobytes("png"),
        )
        with httpx.Client(timeout=self.timeout, transport=self._transport) as client:
            return self._analyze_payload(client, doc_sha256, payload)

    def prefetch_pages(self, doc: fitz.Document, page_indices: Sequence[int], label: str = "") -> None:
        """Render and OCR multiple uncached pages concurrently, populating the cache."""
        if not page_indices:
            return
        doc_sha256 = self._doc_sha256(doc)
        payloads: list[_RenderPayload] = []

        for p_idx in page_indices:
            pdf_page = p_idx + 1
            if self._load_cached_words(doc_sha256, pdf_page) is not None:
                continue
            page = doc[p_idx]
            if not page_has_visual_content(page):
                continue
            if not self._check_api_key():
                return
            pix = page.get_pixmap(dpi=self.dpi)
            payloads.append(
                _RenderPayload(
                    pdf_page=pdf_page,
                    page_rect=fitz.Rect(page.rect),
                    img_width=pix.width,
                    img_height=pix.height,
                    png_bytes=pix.tobytes("png"),
                )
            )

        if not payloads:
            return

        limits = httpx.Limits(
            max_connections=self.concurrency + 2,
            max_keepalive_connections=self.concurrency,
        )
        desc = f"OCR analyzing {label}".strip() if label else "OCR analyzing pages"
        with (
            progress_task(desc, total=len(payloads)) as task,
            httpx.Client(timeout=self.timeout, limits=limits, transport=self._transport) as client,
        ):
            if self.concurrency == 1 or len(payloads) == 1:
                for pl in payloads:
                    self._analyze_payload(client, doc_sha256, pl)
                    task.advance(1)
            else:
                with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
                    futs = [pool.submit(self._analyze_payload, client, doc_sha256, pl) for pl in payloads]
                    for fut in as_completed(futs):
                        fut.result()
                        task.advance(1)
