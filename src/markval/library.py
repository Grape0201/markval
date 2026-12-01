"""Per-literature curated JSON library and PDF cache management."""

from __future__ import annotations

import hashlib
import logging
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from .models import CuratedRecord, SourceLibraryDoc, default_cache_dir
from .pdf_search import PdfCorpusIndex
from .systemone import LineContextItem, SystemOneFilter

if TYPE_CHECKING:
    from .yomitoku_ocr import YomitokuOcrClient

DEFAULT_DOCS_SUBDIR = "docs"
DEFAULT_LIB_DIR = default_cache_dir() / DEFAULT_DOCS_SUBDIR
_logger = logging.getLogger(__name__)


def default_docs_dir(cache_dir: str | Path | None = None) -> Path:
    """Return the root directory holding per-literature cached PDFs and library JSONs."""
    root = Path(cache_dir).expanduser() if cache_dir is not None else default_cache_dir()
    return root / DEFAULT_DOCS_SUBDIR


def resolve_docs_dir(
    *,
    cache_dir: str | Path | None = None,
    lib_dir: str | Path | None = None,
) -> Path:
    """Resolve the active per-literature directory from explicit overrides or the unified cache."""
    if lib_dir is not None:
        return Path(lib_dir).expanduser()
    return default_docs_dir(cache_dir)


def _safe_stem(pdf_name_or_path: str | Path) -> str:
    stem = Path(pdf_name_or_path).stem
    cleaned = "".join("_" if ch in {"/", "\\", "\x00"} else ch for ch in stem).strip(". ")
    return cleaned or "doc"


def compute_pdf_sha256(pdf_path: Path) -> str:
    h = hashlib.sha256()
    with pdf_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _legacy_json_path(pdf_name_or_path: str | Path, docs_dir: Path) -> Path:
    return docs_dir / f"{Path(pdf_name_or_path).stem}.json"


def _find_matching_doc_dirs(pdf_name_or_path: str | Path, docs_dir: Path) -> list[Path]:
    if not docs_dir.exists():
        return []
    target_name = Path(pdf_name_or_path).name
    stem = _safe_stem(pdf_name_or_path)
    matches: list[tuple[float, Path]] = []
    for entry in docs_dir.iterdir():
        if not entry.is_dir():
            continue
        lib_file = entry / "library.json"
        pdf_file = entry / target_name
        if lib_file.is_file():
            try:
                doc = SourceLibraryDoc.model_validate_json(lib_file.read_text(encoding="utf-8"))
                if doc.source_pdf == target_name:
                    matches.append((lib_file.stat().st_mtime, entry))
                    continue
            except (OSError, ValueError):
                pass
        if pdf_file.is_file() or entry.name == stem or entry.name.startswith(f"{stem}_"):
            mtime = lib_file.stat().st_mtime if lib_file.is_file() else entry.stat().st_mtime
            matches.append((mtime, entry))
    matches.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in matches]


def doc_cache_dir(
    pdf_name_or_path: str | Path,
    lib_dir: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
    pdf_sha256: str | None = None,
) -> Path:
    """Resolve the per-literature folder `<docs_dir>/<stem>_<sha8>`."""
    docs_dir = resolve_docs_dir(cache_dir=cache_dir, lib_dir=lib_dir)
    p = Path(pdf_name_or_path)
    sha = (pdf_sha256 or "").strip()
    if not sha and p.is_file():
        sha = compute_pdf_sha256(p)
    stem = _safe_stem(p)
    if sha:
        return docs_dir / f"{stem}_{sha[:8]}"
    existing = _find_matching_doc_dirs(p, docs_dir)
    if existing:
        return existing[0]
    return docs_dir / stem


def cached_pdf_path(
    pdf_name_or_path: str | Path,
    lib_dir: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
    pdf_sha256: str | None = None,
) -> Path:
    """Return the expected cached PDF path inside the per-literature directory."""
    return doc_cache_dir(
        pdf_name_or_path,
        lib_dir=lib_dir,
        cache_dir=cache_dir,
        pdf_sha256=pdf_sha256,
    ) / Path(pdf_name_or_path).name


def library_json_path(
    pdf_name_or_path: str | Path,
    lib_dir: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
    pdf_sha256: str | None = None,
) -> Path:
    """Return the `library.json` path inside the per-literature directory."""
    return (
        doc_cache_dir(
            pdf_name_or_path,
            lib_dir=lib_dir,
            cache_dir=cache_dir,
            pdf_sha256=pdf_sha256,
        )
        / "library.json"
    )


def cache_source_pdf(
    pdf_path: str | Path,
    lib_dir: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
) -> tuple[Path, str]:
    """Copy a reference PDF into the per-literature cache directory and return `(cached_path, sha256)`."""
    src = Path(pdf_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    sha = compute_pdf_sha256(src)
    dest_dir = doc_cache_dir(src, lib_dir=lib_dir, cache_dir=cache_dir, pdf_sha256=sha)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = (dest_dir / src.name).resolve()
    if dest != src and (not dest.is_file() or compute_pdf_sha256(dest) != sha):
        shutil.copy2(src, dest)
    return dest, sha


def save_library_doc(
    doc: SourceLibraryDoc,
    lib_dir: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
    source_pdf_path: str | Path | None = None,
) -> Path:
    """Persist `SourceLibraryDoc` as `library.json` and copy its source PDF into the cache directory."""
    candidate_pdf: Path | None = None
    for raw in (source_pdf_path, doc.pdf_path, doc.original_pdf_path):
        if raw:
            p = Path(raw)
            if p.is_file():
                candidate_pdf = p.resolve()
                break

    if candidate_pdf is not None:
        cached_pdf, sha = cache_source_pdf(candidate_pdf, lib_dir=lib_dir, cache_dir=cache_dir)
        orig_path = doc.original_pdf_path
        if not orig_path and candidate_pdf != cached_pdf:
            orig_path = str(candidate_pdf)
        doc = doc.model_copy(
            update={
                "source_pdf": cached_pdf.name,
                "pdf_path": str(cached_pdf),
                "original_pdf_path": orig_path,
                "pdf_sha256": sha,
            }
        )
        out_path = cached_pdf.parent / "library.json"
    else:
        out_path = library_json_path(
            doc.source_pdf,
            lib_dir=lib_dir,
            cache_dir=cache_dir,
            pdf_sha256=doc.pdf_sha256 or None,
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
    return out_path


def load_library_doc(
    pdf_name_or_path: str | Path,
    lib_dir: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
    pdf_sha256: str | None = None,
) -> SourceLibraryDoc | None:
    """Load a cached `SourceLibraryDoc`, falling back to legacy `<stem>.json` files if present."""
    docs_dir = resolve_docs_dir(cache_dir=cache_dir, lib_dir=lib_dir)
    p = Path(pdf_name_or_path)
    sha = (pdf_sha256 or "").strip()
    if not sha and p.is_file():
        sha = compute_pdf_sha256(p)

    json_path = library_json_path(
        p,
        lib_dir=lib_dir,
        cache_dir=cache_dir,
        pdf_sha256=sha or None,
    )
    if json_path.is_file():
        return SourceLibraryDoc.model_validate_json(json_path.read_text(encoding="utf-8"))

    legacy = _legacy_json_path(p, docs_dir)
    if legacy.is_file():
        doc = SourceLibraryDoc.model_validate_json(legacy.read_text(encoding="utf-8"))
        if not sha or not doc.pdf_sha256 or doc.pdf_sha256 == sha:
            return doc
    return None


def load_all_libraries(
    lib_dir: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
) -> dict[str, SourceLibraryDoc]:
    """Load all cached `SourceLibraryDoc` entries keyed by `source_pdf` (newest first on duplicates)."""
    d = resolve_docs_dir(cache_dir=cache_dir, lib_dir=lib_dir)
    if not d.exists():
        return {}
    candidates: list[tuple[float, int, SourceLibraryDoc]] = []

    for sub in sorted(d.iterdir()):
        if sub.is_dir():
            lib_file = sub / "library.json"
            if lib_file.is_file():
                try:
                    doc = SourceLibraryDoc.model_validate_json(lib_file.read_text(encoding="utf-8"))
                    candidates.append((lib_file.stat().st_mtime, 1, doc))
                except (OSError, ValueError) as exc:
                    _logger.warning("Skipping invalid library file %s: %s", lib_file, exc)

    for p in sorted(d.glob("*.json")):
        try:
            doc = SourceLibraryDoc.model_validate_json(p.read_text(encoding="utf-8"))
            candidates.append((p.stat().st_mtime, 0, doc))
        except (OSError, ValueError) as exc:
            _logger.warning("Skipping invalid library file %s: %s", p, exc)

    candidates.sort(key=lambda item: (item[0], item[1]))
    out: dict[str, SourceLibraryDoc] = {}
    for _, _, doc in candidates:
        out[doc.source_pdf] = doc
    return out


def list_cached_pdfs(
    lib_dir: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
) -> list[Path]:
    """Return cached PDF paths under the docs cache directory, newest per filename."""
    d = resolve_docs_dir(cache_dir=cache_dir, lib_dir=lib_dir)
    if not d.exists():
        return []

    found: dict[str, tuple[float, Path]] = {}
    for sub in sorted(d.iterdir()):
        if not sub.is_dir():
            continue
        lib_file = sub / "library.json"
        pdf_candidate: Path | None = None
        mtime = sub.stat().st_mtime

        if lib_file.is_file():
            mtime = lib_file.stat().st_mtime
            try:
                doc = SourceLibraryDoc.model_validate_json(lib_file.read_text(encoding="utf-8"))
                named = sub / doc.source_pdf
                if named.is_file():
                    pdf_candidate = named
                elif doc.pdf_path and Path(doc.pdf_path).is_file():
                    pdf_candidate = Path(doc.pdf_path)
            except (OSError, ValueError):
                pass

        if pdf_candidate is None:
            pdfs_in_dir = sorted(sub.glob("*.pdf"))
            if pdfs_in_dir:
                pdf_candidate = pdfs_in_dir[0]
                mtime = pdf_candidate.stat().st_mtime

        if pdf_candidate is not None and pdf_candidate.is_file():
            resolved = pdf_candidate.resolve()
            prev = found.get(resolved.name)
            if prev is None or mtime >= prev[0]:
                found[resolved.name] = (mtime, resolved)

    return [found[name][1] for name in sorted(found)]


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
    original_pdf_path: str | Path | None = None,
) -> SourceLibraryDoc:
    """Mechanically extract an initial curated library draft, optionally filtered by a System One model."""
    path = Path(pdf_path).resolve()
    active_index = index if index is not None and path.name in index.pages_by_pdf else PdfCorpusIndex([path])
    pages = active_index.pages_by_pdf.get(path.name, [])
    records = active_index.extract_draft_records(path.name)

    orig_str = str(Path(original_pdf_path).resolve()) if original_pdf_path else ""
    if orig_str == str(path):
        orig_str = ""

    doc = SourceLibraryDoc(
        schema_version=1,
        source_pdf=path.name,
        pdf_path=str(path),
        original_pdf_path=orig_str,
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


def ensure_cached_libraries(
    pdf_paths: Sequence[str | Path],
    *,
    cache_dir: str | Path | None = None,
    lib_dir: str | Path | None = None,
    systemone_filter: SystemOneFilter | None = None,
    ocr_client: YomitokuOcrClient | None = None,
    enable_ocr: bool = True,
    index: PdfCorpusIndex | None = None,
) -> tuple[list[Path], dict[str, SourceLibraryDoc], PdfCorpusIndex]:
    """Ensure PDFs and library JSONs exist in the cache directory without overwriting existing edits.

    For uncached PDFs, builds a draft library (filtered by `systemone_filter` if provided)
    and persists both the PDF copy and `library.json`. Existing cached libraries retain all
    curated/verified records.
    """
    cached_pdfs: list[Path] = []
    sha_by_name: dict[str, str] = {}
    orig_by_name: dict[str, str] = {}
    for raw_pdf in pdf_paths:
        src = Path(raw_pdf).resolve()
        cached_pdf, sha = cache_source_pdf(src, lib_dir=lib_dir, cache_dir=cache_dir)
        cached_pdfs.append(cached_pdf)
        sha_by_name[cached_pdf.name] = sha
        orig_by_name[cached_pdf.name] = str(src) if src != cached_pdf else ""

    libs: dict[str, SourceLibraryDoc] = {}
    missing: list[Path] = []
    for cached_pdf in cached_pdfs:
        sha = sha_by_name[cached_pdf.name]
        existing = load_library_doc(cached_pdf, lib_dir=lib_dir, cache_dir=cache_dir, pdf_sha256=sha)
        if existing is not None:
            orig = existing.original_pdf_path or orig_by_name.get(cached_pdf.name, "")
            if existing.pdf_path != str(cached_pdf) or existing.pdf_sha256 != sha or (orig and orig != existing.original_pdf_path):
                updated = existing.model_copy(
                    update={
                        "pdf_path": str(cached_pdf),
                        "pdf_sha256": sha,
                        "original_pdf_path": orig,
                    }
                )
                save_library_doc(updated, lib_dir=lib_dir, cache_dir=cache_dir, source_pdf_path=cached_pdf)
                existing = updated
            libs[cached_pdf.name] = existing
        else:
            missing.append(cached_pdf)

    active_index = index
    if active_index is None or any(p.name not in active_index.pages_by_pdf for p in cached_pdfs):
        active_index = PdfCorpusIndex(
            cached_pdfs,
            libraries=libs,
            ocr_client=ocr_client,
            enable_ocr=enable_ocr,
        )

    for cached_pdf in missing:
        doc = build_library_draft(
            cached_pdf,
            index=active_index,
            systemone_filter=systemone_filter,
            original_pdf_path=orig_by_name.get(cached_pdf.name) or None,
        )
        save_library_doc(doc, lib_dir=lib_dir, cache_dir=cache_dir, source_pdf_path=cached_pdf)
        libs[cached_pdf.name] = doc

    active_index.libraries = {
        k: v for k, v in libs.items() if not active_index.path_by_name or k in active_index.path_by_name
    }
    return cached_pdfs, libs, active_index
