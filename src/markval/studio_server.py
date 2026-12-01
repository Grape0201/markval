"""Local FastAPI server backend for `markval studio`."""

from __future__ import annotations

import webbrowser
from collections.abc import Sequence
from pathlib import Path

import pymupdf as fitz
import uvicorn
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

from .library import (
    build_library_draft,
    cache_source_pdf,
    library_json_path,
    load_library_doc,
    resolve_docs_dir,
    save_library_doc,
)
from .local_llm import DEFAULT_BASE_URL, DEFAULT_MODEL, suggest_curated_record_with_llm
from .models import SourceLibraryDoc
from .pdf_search import (
    PdfCorpusIndex,
    detect_line_anchor,
    extract_page_lines,
    rect_to_bbox,
)
from .systemone import (
    DEFAULT_SYSTEMONE_BASE_URL,
    DEFAULT_SYSTEMONE_MODEL,
    SystemOneFilter,
)
from .text_utils import canonical_nuclide, normalize_text, parse_pdf_number
from .yomitoku_ocr import YomitokuOcrClient


class _LoadDocRequest(BaseModel):
    pdf_name: str
    rebuild: bool = False


class _SaveDocRequest(BaseModel):
    doc: SourceLibraryDoc


class _ExtractRegionRequest(BaseModel):
    pdf_name: str
    pdf_page: int = 1
    bbox: list[float]


class _SuggestRegionRequest(_ExtractRegionRequest):
    use_llm: bool = True


class StudioState:
    """In-process state holding registered reference PDFs and unified cache directory."""

    def __init__(
        self,
        pdf_paths: Sequence[str | Path],
        lib_dir: str | Path | None = None,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str | None = None,
        systemone_model: str = DEFAULT_SYSTEMONE_MODEL,
        systemone_base_url: str = DEFAULT_SYSTEMONE_BASE_URL,
        systemone_api_key: str | None = None,
        systemone_threshold: float = 0.5,
        ocr_client: YomitokuOcrClient | None = None,
        enable_ocr: bool = True,
        cache_dir: str | Path | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir).expanduser().resolve() if cache_dir is not None else None
        self.docs_dir = resolve_docs_dir(cache_dir=self.cache_dir, lib_dir=lib_dir).resolve()
        self.docs_dir.mkdir(parents=True, exist_ok=True)
        self.lib_dir = self.docs_dir
        self.model = model
        self.base_url = base_url
        self.api_key = api_key
        self.systemone_model = systemone_model
        self.systemone_base_url = systemone_base_url
        self.systemone_api_key = systemone_api_key
        self.systemone_threshold = systemone_threshold
        self.enable_ocr = enable_ocr
        if ocr_client is not None:
            self.ocr_client = ocr_client
        elif enable_ocr:
            self.ocr_client = YomitokuOcrClient(
                cache_dir=(self.cache_dir / "ocr") if self.cache_dir is not None else None
            )
        else:
            self.ocr_client = None
        self.pdf_by_name: dict[str, Path] = {}
        self.original_pdf_by_name: dict[str, str] = {}
        for p in pdf_paths:
            path = Path(p).resolve()
            if path.is_file() and path.suffix.lower() == ".pdf":
                cached_pdf, _ = cache_source_pdf(path, lib_dir=self.docs_dir)
                self.pdf_by_name[cached_pdf.name] = cached_pdf
                self.original_pdf_by_name[cached_pdf.name] = str(path) if path != cached_pdf else ""

    def _get_pdf_path(self, pdf_name: str) -> Path:
        pdf_path = self.pdf_by_name.get(pdf_name)
        if pdf_path is None:
            raise FileNotFoundError(f"Unknown PDF: {pdf_name}")
        return pdf_path

    def list_docs(self) -> list[dict]:
        items: list[dict] = []
        for name, pdf_path in sorted(self.pdf_by_name.items()):
            jp = library_json_path(pdf_path, self.docs_dir)
            has_json = False
            rec_count = 0
            verified_count = 0
            total_pages = 0
            category = ""
            try:
                doc = load_library_doc(pdf_path, self.docs_dir)
                if doc is not None:
                    has_json = True
                    rec_count = len(doc.records)
                    verified_count = sum(1 for r in doc.records if r.verified)
                    total_pages = doc.total_pages
                    category = doc.category
            except (OSError, ValueError):
                has_json = False
            if total_pages == 0:
                with fitz.open(pdf_path) as d:
                    total_pages = len(d)
            items.append(
                {
                    "source_pdf": name,
                    "pdf_path": str(pdf_path),
                    "json_path": str(jp),
                    "has_json": has_json,
                    "record_count": rec_count,
                    "verified_count": verified_count,
                    "total_pages": total_pages,
                    "category": category,
                }
            )
        return items

    def load_doc(self, pdf_name: str, rebuild: bool = False) -> dict:
        pdf_path = self._get_pdf_path(pdf_name)
        doc = None if rebuild else load_library_doc(pdf_path, self.docs_dir)
        if doc is None:
            index = PdfCorpusIndex([pdf_path], ocr_client=self.ocr_client, enable_ocr=self.enable_ocr)
            s1_filter = (
                SystemOneFilter(
                    model=self.systemone_model.strip(),
                    base_url=self.systemone_base_url,
                    api_key=self.systemone_api_key,
                    threshold=self.systemone_threshold,
                )
                if self.systemone_model.strip()
                else None
            )
            doc = build_library_draft(
                pdf_path,
                index=index,
                systemone_filter=s1_filter,
                original_pdf_path=self.original_pdf_by_name.get(pdf_name) or None,
            )
            save_library_doc(doc, self.docs_dir, source_pdf_path=pdf_path)

        with fitz.open(pdf_path) as pdf_doc:
            page_sizes = [[round(p.rect.width, 2), round(p.rect.height, 2)] for p in pdf_doc]

        payload = doc.model_dump()
        payload["page_sizes"] = page_sizes
        payload["json_path"] = str(library_json_path(pdf_path, self.docs_dir))
        return payload

    def save_doc(self, doc: SourceLibraryDoc) -> dict:
        source_pdf = self.pdf_by_name.get(doc.source_pdf)
        if source_pdf is not None:
            doc.pdf_path = str(source_pdf)
        if not doc.original_pdf_path:
            doc.original_pdf_path = self.original_pdf_by_name.get(doc.source_pdf, "")
        out_path = save_library_doc(doc, self.docs_dir, source_pdf_path=source_pdf)
        return {
            "ok": True,
            "json_path": str(out_path),
            "record_count": len(doc.records),
            "verified_count": sum(1 for r in doc.records if r.verified),
        }

    def render_page_png(self, pdf_name: str, pdf_page: int, dpi: int = 150) -> bytes:
        pdf_path = self._get_pdf_path(pdf_name)
        with fitz.open(pdf_path) as pdf_doc:
            if pdf_page < 1 or pdf_page > len(pdf_doc):
                raise ValueError(f"Page {pdf_page} out of range 1..{len(pdf_doc)}")
            return pdf_doc[pdf_page - 1].get_pixmap(dpi=dpi).tobytes("png")

    def extract_region(self, pdf_name: str, pdf_page: int, bbox: list[float]) -> dict:
        pdf_path = self._get_pdf_path(pdf_name)
        if len(bbox) != 4:
            raise ValueError("bbox must have 4 coordinates [x0, y0, x1, y1]")
        x0, y0, x1, y1 = min(bbox[0], bbox[2]), min(bbox[1], bbox[3]), max(bbox[0], bbox[2]), max(bbox[1], bbox[3])
        rect = fitz.Rect(x0, y0, x1, y1)

        with fitz.open(pdf_path) as pdf_doc:
            if pdf_page < 1 or pdf_page > len(pdf_doc):
                raise ValueError(f"Page {pdf_page} out of range")
            page = pdf_doc[pdf_page - 1]
            words = page.get_text("words", clip=rect)
            if words:
                words_sorted = sorted(words, key=lambda w: (round(w[1] / 3.5), w[0]))
                word_texts = [str(w[4]) for w in words_sorted]
            else:
                word_texts = []
                if not page.get_text("words") and self.enable_ocr and self.ocr_client is not None:
                    ocr_words = self.ocr_client.extract_page_words(page)
                    matched = [
                        w
                        for w in ocr_words
                        if rect.contains(fitz.Point((w.x0 + w.x1) * 0.5, (w.y0 + w.y1) * 0.5))
                    ]
                    if not matched:
                        matched = [w for w in ocr_words if w.to_rect().intersects(rect)]
                    matched.sort(key=lambda w: (round(w.y0 / 3.5), w.x0))
                    word_texts = [w.text for w in matched]

            raw_spaced = " ".join(word_texts).strip()
            raw_joined = "".join(word_texts).strip()
            if not raw_spaced:
                raw_spaced = page.get_textbox(rect).strip()
                raw_joined = raw_spaced.replace(" ", "")

        norm_spaced = normalize_text(raw_spaced)
        norm_joined = normalize_text(raw_joined)
        num = parse_pdf_number(norm_joined)
        if num is None:
            num = parse_pdf_number(norm_spaced)

        token = norm_joined if (num is not None and len(word_texts) > 1) else norm_spaced
        nuc = canonical_nuclide(norm_spaced) or canonical_nuclide(norm_joined)

        return {
            "bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "raw_text": norm_spaced,
            "token": token,
            "numeric_value": num,
            "normalized_anchor": nuc or norm_spaced,
            "canonical_nuclide": nuc,
        }

    def suggest_from_region(
        self,
        pdf_name: str,
        pdf_page: int,
        bbox: list[float],
        use_llm: bool = True,
    ) -> dict:
        """Extract region + surrounding table context and ask local LLM for record field suggestions."""
        extracted = self.extract_region(pdf_name, pdf_page, bbox)
        pdf_path = self._get_pdf_path(pdf_name)
        _x0, y0, _x1, y1 = extracted["bbox"]
        center_y = (y0 + y1) * 0.5

        with fitz.open(pdf_path) as pdf_doc:
            lines = extract_page_lines(
                pdf_doc[pdf_page - 1],
                ocr_client=self.ocr_client,
                enable_ocr=self.enable_ocr,
            )

        line_texts = [normalize_text(ln.text) for ln in lines]
        best_idx = min(
            range(len(lines)),
            key=lambda i: abs((lines[i].y0 + lines[i].y1) * 0.5 - center_y),
            default=0,
        )

        same_line_text = line_texts[best_idx] if lines else extracted["raw_text"]
        nearby_lines_text = "\n".join(line_texts[max(0, best_idx - 2) : min(len(lines), best_idx + 3)])
        header_lines_text = "\n".join(line_texts[:8])

        det_anchor, det_raw_anchor, det_anchor_rect = detect_line_anchor(lines, best_idx)
        det_anchor_bbox = rect_to_bbox(det_anchor_rect)

        if use_llm:
            suggestion = suggest_curated_record_with_llm(
                pdf_name=pdf_name,
                pdf_page=pdf_page,
                selected_text=extracted["raw_text"],
                selected_token=extracted["token"],
                numeric_value=extracted["numeric_value"],
                same_line_text=same_line_text,
                nearby_lines_text=nearby_lines_text,
                header_lines_text=header_lines_text,
                detected_anchor=det_anchor,
                detected_raw_anchor=det_raw_anchor,
                model=self.model,
                base_url=self.base_url,
                api_key=self.api_key,
            )
        else:
            suggestion = {
                "anchor_text": det_anchor,
                "raw_anchor": det_raw_anchor,
                "quantity": "",
                "unit": "",
                "doc_page": "",
                "section": "",
                "notes": "",
                "llm_used": False,
                "llm_error": "",
            }

        return {
            "value_bbox": extracted["bbox"],
            "source_token": extracted["token"],
            "numeric_value": extracted["numeric_value"],
            "anchor_bbox": det_anchor_bbox,
            **suggestion,
        }


def _ui_html_path() -> Path:
    return Path(__file__).resolve().with_name("studio_ui.html")


def create_studio_app(state: StudioState) -> FastAPI:
    """Create the FastAPI application backing `markval studio`."""
    app = FastAPI(title="markval studio")

    @app.exception_handler(FileNotFoundError)
    @app.exception_handler(ValueError)
    @app.exception_handler(OSError)
    def _handle_client_error(_request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.get("/", response_class=HTMLResponse)
    @app.get("/index.html", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(_ui_html_path().read_text(encoding="utf-8"))

    @app.get("/api/docs")
    def list_docs() -> dict:
        return {"docs": state.list_docs(), "lib_dir": str(state.lib_dir)}

    @app.get("/api/page-image")
    def page_image(
        pdf: str = Query(...),
        page: int = Query(1, ge=1),
        dpi: int = Query(150, ge=36, le=300),
    ) -> Response:
        return Response(content=state.render_page_png(pdf, page, dpi=dpi), media_type="image/png")

    @app.post("/api/docs/load")
    def load_doc(req: _LoadDocRequest) -> dict:
        return state.load_doc(req.pdf_name, rebuild=req.rebuild)

    @app.post("/api/docs/save")
    def save_doc(req: _SaveDocRequest) -> dict:
        return state.save_doc(req.doc)

    @app.post("/api/extract-region")
    def extract_region(req: _ExtractRegionRequest) -> dict:
        return state.extract_region(req.pdf_name, req.pdf_page, req.bbox)

    @app.post("/api/suggest-from-region")
    def suggest_from_region(req: _SuggestRegionRequest) -> dict:
        return state.suggest_from_region(req.pdf_name, req.pdf_page, req.bbox, use_llm=req.use_llm)

    return app


def run_studio_server(
    pdf_paths: Sequence[str | Path],
    lib_dir: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    api_key: str | None = None,
    systemone_model: str = DEFAULT_SYSTEMONE_MODEL,
    systemone_base_url: str = DEFAULT_SYSTEMONE_BASE_URL,
    systemone_api_key: str | None = None,
    systemone_threshold: float = 0.5,
    ocr_client: YomitokuOcrClient | None = None,
    enable_ocr: bool = True,
    cache_dir: str | Path | None = None,
) -> None:
    state = StudioState(
        pdf_paths=pdf_paths,
        lib_dir=lib_dir,
        model=model,
        base_url=base_url,
        api_key=api_key,
        systemone_model=systemone_model,
        systemone_base_url=systemone_base_url,
        systemone_api_key=systemone_api_key,
        systemone_threshold=systemone_threshold,
        ocr_client=ocr_client,
        enable_ocr=enable_ocr,
        cache_dir=cache_dir,
    )
    url = f"http://{host}:{port}"
    print(f"markval studio running at {url}")
    print(f"  Docs cache dir   : {state.docs_dir}")
    print(f"  Registered PDFs  : {len(state.pdf_by_name)} ({', '.join(sorted(state.pdf_by_name))})")
    print("Press Ctrl+C to stop.")
    if open_browser:
        webbrowser.open(url)
    uvicorn.run(create_studio_app(state), host=host, port=port, log_level="warning")
