"""Local HTTP server backend for `markval studio`."""

from __future__ import annotations

import json
import webbrowser
from collections.abc import Sequence
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pymupdf as fitz

from .library import (
    DEFAULT_LIB_DIR,
    build_library_draft,
    library_json_path,
    load_library_doc,
    save_library_doc,
)
from .local_llm import DEFAULT_BASE_URL, DEFAULT_MODEL, suggest_curated_record_with_llm
from .models import SourceLibraryDoc
from .pdf_search import (
    canonical_nuclide,
    normalize_text,
    parse_pdf_number,
)


class StudioState:
    """In-process state holding registered reference PDFs and library directory."""

    def __init__(
        self,
        pdf_paths: Sequence[str | Path],
        lib_dir: str | Path = DEFAULT_LIB_DIR,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
    ) -> None:
        self.lib_dir = Path(lib_dir).resolve()
        self.lib_dir.mkdir(parents=True, exist_ok=True)
        self.model = model
        self.base_url = base_url
        self.pdf_by_name: dict[str, Path] = {}
        for p in pdf_paths:
            path = Path(p).resolve()
            if path.exists() and path.suffix.lower() == ".pdf":
                self.pdf_by_name[path.name] = path

    def list_docs(self) -> list[dict]:
        items: list[dict] = []
        for name, pdf_path in sorted(self.pdf_by_name.items()):
            jp = library_json_path(pdf_path, self.lib_dir)
            has_json = jp.exists()
            rec_count = 0
            verified_count = 0
            total_pages = 0
            category = ""
            if has_json:
                try:
                    doc = SourceLibraryDoc.model_validate_json(jp.read_text(encoding="utf-8"))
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
        pdf_path = self.pdf_by_name.get(pdf_name)
        if pdf_path is None:
            raise FileNotFoundError(f"Unknown PDF: {pdf_name}")

        if rebuild:
            doc = build_library_draft(pdf_path)
            save_library_doc(doc, self.lib_dir)
        else:
            loaded = load_library_doc(pdf_path, self.lib_dir, auto_create=True)
            assert loaded is not None
            doc = loaded

        with fitz.open(pdf_path) as pdf_doc:
            page_sizes = [[round(p.rect.width, 2), round(p.rect.height, 2)] for p in pdf_doc]

        payload = doc.model_dump()
        payload["page_sizes"] = page_sizes
        payload["json_path"] = str(library_json_path(pdf_path, self.lib_dir))
        return payload

    def save_doc(self, raw_doc: dict) -> dict:
        doc = SourceLibraryDoc.model_validate(raw_doc)
        if doc.source_pdf in self.pdf_by_name:
            doc.pdf_path = str(self.pdf_by_name[doc.source_pdf])
        out_path = save_library_doc(doc, self.lib_dir)
        return {
            "ok": True,
            "json_path": str(out_path),
            "record_count": len(doc.records),
            "verified_count": sum(1 for r in doc.records if r.verified),
        }

    def render_page_png(self, pdf_name: str, pdf_page: int, dpi: int = 150) -> bytes:
        pdf_path = self.pdf_by_name.get(pdf_name)
        if pdf_path is None:
            raise FileNotFoundError(f"Unknown PDF: {pdf_name}")
        with fitz.open(pdf_path) as pdf_doc:
            if pdf_page < 1 or pdf_page > len(pdf_doc):
                raise ValueError(f"Page {pdf_page} out of range 1..{len(pdf_doc)}")
            page = pdf_doc[pdf_page - 1]
            pix = page.get_pixmap(dpi=dpi)
            return pix.tobytes("png")

    def extract_region(self, pdf_name: str, pdf_page: int, bbox: list[float]) -> dict:
        pdf_path = self.pdf_by_name.get(pdf_name)
        if pdf_path is None:
            raise FileNotFoundError(f"Unknown PDF: {pdf_name}")
        if len(bbox) != 4:
            raise ValueError("bbox must have 4 coordinates [x0, y0, x1, y1]")
        x0, y0, x1, y1 = min(bbox[0], bbox[2]), min(bbox[1], bbox[3]), max(bbox[0], bbox[2]), max(bbox[1], bbox[3])
        rect = fitz.Rect(x0, y0, x1, y1)

        with fitz.open(pdf_path) as pdf_doc:
            if pdf_page < 1 or pdf_page > len(pdf_doc):
                raise ValueError(f"Page {pdf_page} out of range")
            page = pdf_doc[pdf_page - 1]
            words = page.get_text("words", clip=rect)
            words_sorted = sorted(words, key=lambda w: (round(w[1] / 3.5), w[0]))
            raw_spaced = " ".join(w[4] for w in words_sorted).strip()
            raw_joined = "".join(w[4] for w in words_sorted).strip()
            if not raw_spaced:
                raw_spaced = page.get_textbox(rect).strip()
                raw_joined = raw_spaced.replace(" ", "")

        norm_spaced = normalize_text(raw_spaced)
        norm_joined = normalize_text(raw_joined)
        num = parse_pdf_number(norm_joined)
        if num is None:
            num = parse_pdf_number(norm_spaced)

        token = norm_joined if (num is not None and len(words_sorted) > 1) else norm_spaced
        nuc = canonical_nuclide(norm_spaced) or canonical_nuclide(norm_joined)

        return {
            "bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "raw_text": norm_spaced,
            "token": token,
            "numeric_value": num,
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
        pdf_path = self.pdf_by_name[pdf_name]
        _x0, y0, _x1, y1 = extracted["bbox"]
        center_y = (y0 + y1) * 0.5

        with fitz.open(pdf_path) as pdf_doc:
            page = pdf_doc[pdf_page - 1]
            raw_words = page.get_text("words")
            words_sorted = sorted(raw_words, key=lambda w: (round(w[1] / 3.5), w[0]))
            lines: list[list[tuple[fitz.Rect, str]]] = []
            for w in words_sorted:
                r = fitz.Rect(w[0], w[1], w[2], w[3])
                if lines and abs(r.y0 - lines[-1][0][0].y0) <= 4.0:
                    lines[-1].append((r, w[4]))
                else:
                    lines.append([(r, w[4])])
            for ln in lines:
                ln.sort(key=lambda item: item[0].x0)

        line_texts = [normalize_text(" ".join(t for _, t in ln)) for ln in lines]
        best_idx = 0
        best_dy = float("inf")
        for idx, ln in enumerate(lines):
            ly = (ln[0][0].y0 + ln[0][0].y1) * 0.5
            dy = abs(ly - center_y)
            if dy < best_dy:
                best_dy = dy
                best_idx = idx

        same_line_text = line_texts[best_idx] if lines else extracted["raw_text"]
        lo = max(0, best_idx - 2)
        hi = min(len(lines), best_idx + 3)
        nearby_lines_text = "\n".join(line_texts[lo:hi])
        header_lines_text = "\n".join(line_texts[:8])

        # Detect row anchor & its bbox from same line or up to 3 lines above
        det_anchor = ""
        det_raw_anchor = ""
        det_anchor_bbox: list[float] | None = None
        for idx in range(best_idx, max(-1, best_idx - 4), -1):
            if idx < 0 or idx >= len(lines):
                continue
            for r, tok in lines[idx][:3]:
                nt = normalize_text(tok)
                nuc = canonical_nuclide(nt)
                if nuc is not None:
                    det_anchor = nuc
                    det_raw_anchor = nt
                    det_anchor_bbox = [round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)]
                    break
            if det_anchor:
                break
        if not det_anchor and lines and best_idx < len(lines):
            for r, tok in lines[best_idx][:2]:
                nt = normalize_text(tok)
                if parse_pdf_number(nt) is None and len(nt) >= 2:
                    det_anchor = nt
                    det_raw_anchor = nt
                    det_anchor_bbox = [round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)]
                    break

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


def make_studio_handler(state: StudioState) -> type[BaseHTTPRequestHandler]:
    class StudioHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            # Keep terminal output quiet unless debugging
            pass

        def _send_json(self, data: object, status: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, data: bytes, content_type: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            try:
                if path == "/" or path == "/index.html":
                    html_file = _ui_html_path()
                    self._send_bytes(html_file.read_bytes(), "text/html; charset=utf-8")
                    return

                if path == "/api/docs":
                    self._send_json({"docs": state.list_docs(), "lib_dir": str(state.lib_dir)})
                    return

                if path == "/api/page-image":
                    pdf_name = (qs.get("pdf") or [""])[0]
                    page_num = int((qs.get("page") or ["1"])[0])
                    dpi = int((qs.get("dpi") or ["150"])[0])
                    png = state.render_page_png(pdf_name, page_num, dpi=dpi)
                    self._send_bytes(png, "image/png")
                    return

                self._send_json({"error": f"Not found: {path}"}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()
                if path == "/api/docs/load":
                    pdf_name = str(body.get("pdf_name") or "")
                    rebuild = bool(body.get("rebuild", False))
                    self._send_json(state.load_doc(pdf_name, rebuild=rebuild))
                    return

                if path == "/api/docs/save":
                    doc_payload = body.get("doc")
                    if not isinstance(doc_payload, dict):
                        raise ValueError("Missing 'doc' object")
                    self._send_json(state.save_doc(doc_payload))
                    return

                if path == "/api/extract-region":
                    pdf_name = str(body.get("pdf_name") or "")
                    pdf_page = int(body.get("pdf_page") or 1)
                    bbox = body.get("bbox") or []
                    self._send_json(state.extract_region(pdf_name, pdf_page, bbox))
                    return

                if path == "/api/suggest-from-region":
                    pdf_name = str(body.get("pdf_name") or "")
                    pdf_page = int(body.get("pdf_page") or 1)
                    bbox = body.get("bbox") or []
                    use_llm = bool(body.get("use_llm", True))
                    self._send_json(state.suggest_from_region(pdf_name, pdf_page, bbox, use_llm=use_llm))
                    return

                self._send_json({"error": f"Not found: {path}"}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    return StudioHandler


def run_studio_server(
    pdf_paths: Sequence[str | Path],
    lib_dir: str | Path = DEFAULT_LIB_DIR,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
) -> None:
    state = StudioState(pdf_paths=pdf_paths, lib_dir=lib_dir, model=model, base_url=base_url)
    server = ThreadingHTTPServer((host, port), make_studio_handler(state))
    url = f"http://{host}:{port}"
    print(f"markval studio running at {url}")
    print(f"  Library directory: {state.lib_dir}")
    print(f"  Registered PDFs  : {len(state.pdf_by_name)} ({', '.join(sorted(state.pdf_by_name))})")
    print("Press Ctrl+C to stop.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down markval studio.")
    finally:
        server.server_close()
