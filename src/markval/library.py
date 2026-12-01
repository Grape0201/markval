"""Per-literature curated JSON library: persistence, draft creation, and System One filtering."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from .models import CuratedRecord, SourceLibraryDoc
from .pdf_search import PdfCorpusIndex
from .systemone import LineContextItem, SystemOneFilter

DEFAULT_LIB_DIR = Path("library")
_logger = logging.getLogger(__name__)


def library_json_path(pdf_name_or_path: str | Path, lib_dir: str | Path = DEFAULT_LIB_DIR) -> Path:
    stem = Path(pdf_name_or_path).stem
    return Path(lib_dir) / f"{stem}.json"


def compute_pdf_sha256(pdf_path: Path) -> str:
    h = hashlib.sha256()
    with pdf_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def save_library_doc(doc: SourceLibraryDoc, lib_dir: str | Path = DEFAULT_LIB_DIR) -> Path:
    out_path = library_json_path(doc.source_pdf, lib_dir)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
    return out_path


def load_library_doc(
    pdf_name_or_path: str | Path,
    lib_dir: str | Path = DEFAULT_LIB_DIR,
) -> SourceLibraryDoc | None:
    json_path = library_json_path(pdf_name_or_path, lib_dir)
    if not json_path.exists():
        return None
    return SourceLibraryDoc.model_validate_json(json_path.read_text(encoding="utf-8"))


def load_all_libraries(lib_dir: str | Path = DEFAULT_LIB_DIR) -> dict[str, SourceLibraryDoc]:
    d = Path(lib_dir)
    if not d.exists():
        return {}
    out: dict[str, SourceLibraryDoc] = {}
    for p in sorted(d.glob("*.json")):
        try:
            doc = SourceLibraryDoc.model_validate_json(p.read_text(encoding="utf-8"))
            out[doc.source_pdf] = doc
        except (OSError, ValueError) as exc:
            _logger.warning("Skipping invalid library file %s: %s", p, exc)
    return out


def filter_library_doc(
    doc: SourceLibraryDoc,
    *,
    systemone_filter: SystemOneFilter | None = None,
    index: PdfCorpusIndex | None = None,
    pdf_path: str | Path | None = None,
) -> SourceLibraryDoc:
    """Filter noisy auto-extracted records in an existing library doc using a System One model.

    Records with `verified=True` or `origin != "auto"` are always preserved.
    """
    if systemone_filter is None:
        return doc
    if all(rec.verified or rec.origin != "auto" for rec in doc.records):
        return doc

    resolved_pdf = Path(pdf_path).resolve() if pdf_path else (Path(doc.pdf_path) if doc.pdf_path else None)
    active_index = index
    if active_index is None and resolved_pdf is not None and resolved_pdf.exists():
        active_index = PdfCorpusIndex([resolved_pdf])

    lookup_name = doc.source_pdf
    if active_index is not None and lookup_name not in active_index.pages_by_pdf and resolved_pdf is not None:
        lookup_name = resolved_pdf.name

    groups: dict[tuple[int, int], list[CuratedRecord]] = {}
    line_items: dict[tuple[int, int], LineContextItem] = {}

    for rec_idx, rec in enumerate(doc.records):
        if rec.verified or rec.origin != "auto":
            continue
        line_ctx = active_index.resolve_record_line_context(lookup_name, rec) if active_index is not None else None
        if line_ctx is not None:
            key, prev_txt, target_txt, next_txt, sec_hint = line_ctx
        else:
            y_bucket = round(rec.value_bbox[1] * 2) if rec.value_bbox and len(rec.value_bbox) == 4 else -rec_idx - 1
            key = (rec.pdf_page, y_bucket)
            prev_txt = ""
            next_txt = ""
            target_txt = f"{rec.raw_anchor or rec.anchor_text} {rec.source_token}".strip()
            sec_hint = rec.section

        groups.setdefault(key, []).append(rec)
        if key not in line_items:
            line_items[key] = LineContextItem(
                key=key,
                pdf_name=doc.source_pdf,
                pdf_page=rec.pdf_page,
                section_hint=sec_hint,
                prev_line=prev_txt,
                target_line=target_txt,
                next_line=next_txt,
                anchor_text=rec.anchor_text or rec.raw_anchor,
                sample_tokens=[],
            )

    if not line_items:
        return doc

    enriched_items = [
        LineContextItem(
            key=it.key,
            pdf_name=it.pdf_name,
            pdf_page=it.pdf_page,
            section_hint=it.section_hint,
            prev_line=it.prev_line,
            target_line=it.target_line,
            next_line=it.next_line,
            anchor_text=it.anchor_text,
            sample_tokens=[r.source_token for r in groups[it.key]],
        )
        for it in line_items.values()
    ]
    kept_keys = systemone_filter.filter_keys(enriched_items)
    kept_auto_ids = {id(r) for k in kept_keys for r in groups[k]}

    filtered_records = [
        rec
        for rec in doc.records
        if rec.verified or rec.origin != "auto" or id(rec) in kept_auto_ids
    ]
    return doc.model_copy(update={"records": filtered_records})


def build_library_draft(
    pdf_path: str | Path,
    *,
    index: PdfCorpusIndex | None = None,
    systemone_filter: SystemOneFilter | None = None,
) -> SourceLibraryDoc:
    """Mechanically extract an initial curated library draft, optionally filtered by a System One model."""
    path = Path(pdf_path).resolve()
    active_index = index if index is not None and path.name in index.pages_by_pdf else PdfCorpusIndex([path])
    pages = active_index.pages_by_pdf.get(path.name, [])
    records = active_index.extract_draft_records(path.name)

    doc = SourceLibraryDoc(
        schema_version=1,
        source_pdf=path.name,
        pdf_path=str(path),
        pdf_sha256=compute_pdf_sha256(path),
        total_pages=len(pages),
        category=path.stem,
        records=records,
    )
    if systemone_filter is not None:
        filtered = filter_library_doc(doc, systemone_filter=systemone_filter, index=active_index)
        renumbered = [
            rec.model_copy(update={"id": f"rec_{idx:05d}"})
            for idx, rec in enumerate(filtered.records, start=1)
        ]
        return filtered.model_copy(update={"records": renumbered})
    return doc
