"""Command-line interface for markval"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated

import typer

from .excel_table import read_evidence_table, write_evidence_table
from .highlighter import render_all_deliverables
from .library import (
    build_library_draft,
    ensure_cached_libraries,
    filter_library_doc,
    list_cached_pdfs,
    load_all_libraries,
    load_library_doc,
    save_library_doc,
)
from .local_llm import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    MissingApiKeyError,
    deterministic_fallback_row,
    extract_context_with_llm,
    resolve_api_key,
)
from .models import (
    ColorGroup,
    EvidenceRow,
    SheetInputCell,
    SourceLibraryDoc,
)
from .pdf_search import PdfCorpusIndex
from .progress import configure_logging, log_step, progress_task
from .sheet_inspector import (
    dump_workbook_context,
    group_dataonly_cells_by_color,
    inspect_workbook,
)
from .studio_server import run_studio_server
from .systemone import (
    DEFAULT_SYSTEMONE_BASE_URL,
    DEFAULT_SYSTEMONE_MODEL,
    SystemOneFilter,
    match_cells_with_systemone,
)
from .yomitoku_ocr import DEFAULT_OCR_CONCURRENCY, YomitokuOcrClient

app = typer.Typer(
    name="markval",
    help="Spreadsheet & Source PDF Verification Highlighter",
    no_args_is_help=True,
)

ColorOpt = Annotated[
    str | None,
    typer.Option(
        "--color",
        help="Target fill color key (e.g. '#FFF2CC', 'none') or sample cell ref (e.g. 'C5', 'Sheet1!C5').",
    ),
]
JsonOpt = Annotated[bool, typer.Option("--json", help="Output as JSON")]
CacheDirOpt = Annotated[
    str | None,
    typer.Option(
        "--cache-dir",
        envvar="MARKVAL_CACHE_DIR",
        help="Root cache directory for PDFs, libraries, and OCR (default: ~/.cache/markval)",
    ),
]
LibDirOpt = Annotated[
    str | None,
    typer.Option(
        "--lib-dir",
        help="Override directory for per-literature docs (defaults to <cache-dir>/docs)",
    ),
]
ApiKeyOpt = Annotated[
    str | None,
    typer.Option(
        "--api-key",
        envvar=["MARKVAL_API_KEY", "OPENAI_API_KEY"],
        help="OpenAI-compatible API key (required for LLM calls)",
    ),
]
SystemOneApiKeyOpt = Annotated[
    str | None,
    typer.Option(
        "--systemone-api-key",
        envvar="MARKVAL_SYSTEMONE_API_KEY",
        help="System One Bearer API key",
    ),
]
OcrOpt = Annotated[
    bool,
    typer.Option("--ocr/--no-ocr", help="Use Yomitoku OCR API when a PDF page has no embedded text"),
]
OcrBaseUrlOpt = Annotated[
    str | None,
    typer.Option(
        "--ocr-base-url",
        envvar=["MARKVAL_OCR_BASE_URL", "YOMITOKU_BASE_URL"],
        help="Yomitoku OCR API base URL (default: http://127.0.0.1:8000)",
    ),
]
OcrApiKeyOpt = Annotated[
    str | None,
    typer.Option(
        "--ocr-api-key",
        envvar=["MARKVAL_OCR_API_KEY", "YOMITOKU_API_KEY"],
        help="Yomitoku OCR Bearer API key",
    ),
]
OcrDpiOpt = Annotated[
    int | None,
    typer.Option(
        "--ocr-dpi",
        envvar="MARKVAL_OCR_DPI",
        help="PNG rendering DPI for Yomitoku OCR (default: 200)",
    ),
]
OcrConcurrencyOpt = Annotated[
    int,
    typer.Option("--ocr-concurrency", help="Parallel Yomitoku OCR API requests"),
]
OcrCacheDirOpt = Annotated[
    str | None,
    typer.Option(
        "--ocr-cache-dir",
        envvar="MARKVAL_OCR_CACHE_DIR",
        help="Directory for cached OCR page results (default: ~/.cache/markval/ocr)",
    ),
]


def _build_ocr_client(
    *,
    ocr: bool,
    ocr_base_url: str | None,
    ocr_api_key: str | None,
    ocr_dpi: int | None,
    ocr_concurrency: int,
    ocr_cache_dir: str | None,
    cache_dir: str | None = None,
) -> YomitokuOcrClient | None:
    if not ocr:
        return None
    effective_ocr_cache = ocr_cache_dir
    if effective_ocr_cache is None and cache_dir is not None:
        effective_ocr_cache = str(Path(cache_dir).expanduser() / "ocr")
    return YomitokuOcrClient(
        base_url=ocr_base_url,
        api_key=ocr_api_key,
        dpi=ocr_dpi,
        concurrency=ocr_concurrency,
        cache_dir=effective_ocr_cache,
    )


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_color_groups(groups: list[ColorGroup]) -> None:
    print("Data-only cells grouped by fill color:")
    for idx, g in enumerate(groups, start=1):
        sample_str = ", ".join(g.samples[:3])
        print(f"  [{idx}] {g.label:<22} ({g.count} cells)  e.g. {sample_str}")


def _select_color_interactively(groups: list[ColorGroup]) -> str:
    _print_color_groups(groups)
    while True:
        try:
            raw = input(
                f"対象とする色の番号（1-{len(groups)}）または色キー/セル参照を1つ入力: "
            ).strip()
        except (EOFError, KeyboardInterrupt) as exc:
            typer.echo("\nAborted color selection.", err=True)
            raise typer.Exit(code=1) from exc
        if not raw:
            print(f"1〜{len(groups)} の番号、または色キー/セル参照を1つ入力してください。")
            continue
        if raw.isdigit():
            idx = int(raw) - 1
            if 0 <= idx < len(groups):
                return groups[idx].color_key
            print(f"1〜{len(groups)} の範囲で番号を指定してください。")
            continue
        return raw


def _extract_target_cells(
    xlsx: str,
    *,
    color: str | None = None,
    json_out: bool = False,
) -> list[SheetInputCell]:
    chosen = color.strip() if color else ""
    if chosen:
        return inspect_workbook(xlsx, fill_color=chosen)

    groups = group_dataonly_cells_by_color(xlsx)
    if len(groups) <= 1:
        return inspect_workbook(xlsx)

    if sys.stdin.isatty() and sys.stdout.isatty() and not json_out:
        return inspect_workbook(xlsx, fill_color=_select_color_interactively(groups))

    available = ", ".join(f"{g.color_key} ({g.count})" for g in groups)
    typer.echo(
        f"Error: Multiple fill colors found in {xlsx} ({available}). "
        "Specify a single color with --color (e.g. --color '#FFF2CC' or --color C5).",
        err=True,
    )
    raise typer.Exit(code=1)


def _resolve_source_pdfs(
    rows: list[EvidenceRow],
    explicit_pdfs: list[str],
    search_dir: Path,
    *,
    cache_dir: str | None = None,
    lib_dir: str | None = None,
) -> list[Path]:
    found: list[Path] = [Path(p).resolve() for p in explicit_pdfs]
    known_names = {p.name for p in found}
    cached_by_name = {
        p.name: p for p in list_cached_pdfs(lib_dir=lib_dir, cache_dir=cache_dir)
    }
    for r in rows:
        if r.source_pdf and r.source_pdf not in known_names:
            for base in (search_dir, Path.cwd()):
                cand = (base / r.source_pdf).resolve()
                if cand.exists():
                    found.append(cand)
                    known_names.add(cand.name)
                    break
            else:
                cached = cached_by_name.get(r.source_pdf)
                if cached is not None and cached.exists():
                    found.append(cached)
                    known_names.add(cached.name)
    return found


def _resolve_input_pdfs(
    pdfs: list[str] | None,
    *,
    cache_dir: str | None = None,
    lib_dir: str | None = None,
    fallback_cwd: bool = False,
) -> list[Path]:
    if pdfs:
        resolved: list[Path] = []
        for raw in pdfs:
            p = Path(raw).resolve()
            if not p.is_file():
                typer.echo(f"Error: PDF not found: {raw}", err=True)
                raise typer.Exit(code=1)
            resolved.append(p)
        return resolved

    cached = list_cached_pdfs(lib_dir=lib_dir, cache_dir=cache_dir)
    if cached:
        return cached

    if fallback_cwd:
        cwd_pdfs = sorted(
            p.resolve()
            for p in Path.cwd().glob("*.pdf")
            if not p.name.startswith(("1_marked_", "2_marked_"))
        )
        if cwd_pdfs:
            return cwd_pdfs

    typer.echo(
        "No reference PDFs specified and none found in cache. Pass PDF paths explicitly.",
        err=True,
    )
    raise typer.Exit(code=1)


def _load_libraries_for_pdfs(
    pdf_paths: list[Path],
    *,
    cache_dir: str | None = None,
    lib_dir: str | None = None,
) -> dict[str, SourceLibraryDoc]:
    libs = load_all_libraries(lib_dir=lib_dir, cache_dir=cache_dir)
    for p in pdf_paths:
        doc = load_library_doc(p, lib_dir=lib_dir, cache_dir=cache_dir)
        if doc is not None:
            libs[p.name] = doc
    return libs


@app.command()
def colors(
    xlsx: Annotated[str, typer.Argument()],
    json_out: JsonOpt = False,
) -> None:
    """List data-only numeric cells grouped by fill color."""
    groups = group_dataonly_cells_by_color(xlsx)
    if json_out:
        _print_json([g.model_dump() for g in groups])
    else:
        _print_color_groups(groups)


@app.command()
def inspect(
    xlsx: Annotated[str, typer.Argument()],
    color: ColorOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Extract data-only numeric cells from .xlsx."""
    cells = _extract_target_cells(
        xlsx,
        color=color,
        json_out=json_out,
    )
    if json_out:
        _print_json([c.model_dump() for c in cells])
    else:
        print(f"Extracted {len(cells)} data-only numeric cells from {xlsx}:")
        for c in cells:
            color_tag = f"[{c.fill_color}]" if c.fill_color else ""
            print(f"  {c.item_id}\t{c.sheet_name}!{c.cell_ref}\t{color_tag}\t= {c.raw_value}")


@app.command()
def candidates(
    xlsx: Annotated[str, typer.Argument()],
    pdfs: Annotated[list[str] | None, typer.Argument(help="Reference PDFs (defaults to cached PDFs)")] = None,
    top_k: Annotated[int, typer.Option("--top-k")] = 5,
    cache_dir: CacheDirOpt = None,
    lib_dir: LibDirOpt = None,
    color: ColorOpt = None,
    ocr: OcrOpt = True,
    ocr_base_url: OcrBaseUrlOpt = None,
    ocr_api_key: OcrApiKeyOpt = None,
    ocr_dpi: OcrDpiOpt = None,
    ocr_concurrency: OcrConcurrencyOpt = DEFAULT_OCR_CONCURRENCY,
    ocr_cache_dir: OcrCacheDirOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """List sheet input cells with top PDF source candidates."""
    log_step(f"Extracting target cells from {xlsx}...")
    cells = _extract_target_cells(
        xlsx,
        color=color,
        json_out=json_out,
    )
    resolved_pdfs = _resolve_input_pdfs(pdfs, cache_dir=cache_dir, lib_dir=lib_dir)
    ocr_client = _build_ocr_client(
        ocr=ocr,
        ocr_base_url=ocr_base_url,
        ocr_api_key=ocr_api_key,
        ocr_dpi=ocr_dpi,
        ocr_concurrency=ocr_concurrency,
        ocr_cache_dir=ocr_cache_dir,
        cache_dir=cache_dir,
    )
    log_step(f"Indexing {len(resolved_pdfs)} PDF(s)...")
    libs = _load_libraries_for_pdfs(resolved_pdfs, cache_dir=cache_dir, lib_dir=lib_dir)
    index = PdfCorpusIndex(resolved_pdfs, libraries=libs, ocr_client=ocr_client, enable_ocr=ocr)
    log_step(f"Searching candidates for {len(cells)} cell(s)...")
    payload = []
    with progress_task("Searching candidates", total=len(cells)) as task:
        for cell in cells:
            cands = index.find_candidates_for_cell(cell, max_results=max(top_k, 1))
            if json_out:
                payload.append({"cell": cell.model_dump(), "candidates": [c.model_dump() for c in cands]})
            else:
                print(
                    f"{cell.item_id} | {cell.sheet_name}!{cell.cell_ref} | {cell.combined_label} | val={cell.raw_value} {cell.unit}"
                    + (f" | note={cell.context_note}" if cell.context_note else "")
                )
                if not cands:
                    print("    (no candidates)")
                for c in cands:
                    print(
                        f"    {c.cand_id}: {c.pdf_name} pdf_p={c.pdf_page} doc_p={c.doc_page} [{c.match_kind}] "
                        f"anchor={c.anchor_text!r} token={c.matched_token!r} :: {c.line_snippet}"
                    )
            task.advance(1)
    if json_out:
        _print_json(payload)


@app.command()
def search(
    pdfs: Annotated[list[str] | None, typer.Argument(help="Reference PDFs (defaults to cached PDFs)")] = None,
    query: Annotated[str, typer.Option("-q", "--query")] = "",
    value: Annotated[float | None, typer.Option("-v", "--value")] = None,
    top_k: Annotated[int, typer.Option("--top-k")] = 8,
    cache_dir: CacheDirOpt = None,
    lib_dir: LibDirOpt = None,
    ocr: OcrOpt = True,
    ocr_base_url: OcrBaseUrlOpt = None,
    ocr_api_key: OcrApiKeyOpt = None,
    ocr_dpi: OcrDpiOpt = None,
    ocr_concurrency: OcrConcurrencyOpt = DEFAULT_OCR_CONCURRENCY,
    ocr_cache_dir: OcrCacheDirOpt = None,
    json_out: JsonOpt = False,
) -> None:
    """Search source PDFs by nuclide/keyword and/or numeric value."""
    resolved_pdfs = _resolve_input_pdfs(pdfs, cache_dir=cache_dir, lib_dir=lib_dir)
    ocr_client = _build_ocr_client(
        ocr=ocr,
        ocr_base_url=ocr_base_url,
        ocr_api_key=ocr_api_key,
        ocr_dpi=ocr_dpi,
        ocr_concurrency=ocr_concurrency,
        ocr_cache_dir=ocr_cache_dir,
        cache_dir=cache_dir,
    )
    log_step(f"Indexing {len(resolved_pdfs)} PDF(s)...")
    index = PdfCorpusIndex(resolved_pdfs, ocr_client=ocr_client, enable_ocr=ocr)
    log_step("Searching indexed pages...")
    cands = index.search_query(query=query, value=value, max_results=top_k)
    if json_out:
        _print_json([c.model_dump() for c in cands])
    else:
        for c in cands:
            print(
                f"{c.cand_id}: {c.pdf_name} pdf_p={c.pdf_page} (doc_p={c.doc_page} {c.section_hint}) "
                f"[{c.match_kind}] anchor={c.anchor_text!r} token={c.matched_token!r}\n    {c.line_snippet}"
            )


@app.command("write-table")
def write_table(
    xlsx: Annotated[str, typer.Argument()],
    pdfs: Annotated[list[str] | None, typer.Argument(help="Reference PDFs (defaults to cached PDFs)")] = None,
    decisions_json: Annotated[str | None, typer.Option("-d", "--decisions-json", help="JSON file with agent overrides")] = None,
    out_table: Annotated[str, typer.Option("-o", "--out-table")] = "output/3_evidence_table.xlsx",
    cache_dir: CacheDirOpt = None,
    lib_dir: LibDirOpt = None,
    color: ColorOpt = None,
    ocr: OcrOpt = True,
    ocr_base_url: OcrBaseUrlOpt = None,
    ocr_api_key: OcrApiKeyOpt = None,
    ocr_dpi: OcrDpiOpt = None,
    ocr_concurrency: OcrConcurrencyOpt = DEFAULT_OCR_CONCURRENCY,
    ocr_cache_dir: OcrCacheDirOpt = None,
) -> None:
    """Build 3_evidence_table.xlsx deterministically + optional agent JSON overrides."""
    log_step(f"Extracting target cells from {xlsx}...")
    cells = _extract_target_cells(
        xlsx,
        color=color,
    )
    resolved_pdfs = _resolve_input_pdfs(pdfs, cache_dir=cache_dir, lib_dir=lib_dir)
    ocr_client = _build_ocr_client(
        ocr=ocr,
        ocr_base_url=ocr_base_url,
        ocr_api_key=ocr_api_key,
        ocr_dpi=ocr_dpi,
        ocr_concurrency=ocr_concurrency,
        ocr_cache_dir=ocr_cache_dir,
        cache_dir=cache_dir,
    )
    log_step(f"Indexing {len(resolved_pdfs)} PDF(s)...")
    libs = _load_libraries_for_pdfs(resolved_pdfs, cache_dir=cache_dir, lib_dir=lib_dir)
    index = PdfCorpusIndex(resolved_pdfs, libraries=libs, ocr_client=ocr_client, enable_ocr=ocr)
    log_step(f"Matching {len(cells)} cell(s) deterministically...")
    base_rows: dict[str, EvidenceRow] = {}
    with progress_task("Finding candidates", total=len(cells)) as task:
        for cell in cells:
            base_rows[cell.item_id] = deterministic_fallback_row(
                cell, index.find_candidates_for_cell(cell, max_results=5)
            )
            task.advance(1)

    if decisions_json:
        raw_data = json.loads(Path(decisions_json).read_text(encoding="utf-8"))
        items = raw_data["decisions"] if isinstance(raw_data, dict) and "decisions" in raw_data else raw_data
        for ov in items:
            iid = str(ov.get("item_id") or "").strip()
            if iid in base_rows:
                merged = base_rows[iid].model_dump()
                for k, v in ov.items():
                    if k in merged and v is not None:
                        merged[k] = v
                if "value_bbox" not in ov and any(
                    k in ov and ov[k] is not None and ov[k] != getattr(base_rows[iid], k)
                    for k in ("source_pdf", "pdf_page", "source_value_text")
                ):
                    merged["value_bbox"] = None
                if "anchor_bbox" not in ov and any(
                    k in ov and ov[k] is not None and ov[k] != getattr(base_rows[iid], k)
                    for k in ("source_pdf", "pdf_page", "anchor_text")
                ):
                    merged["anchor_bbox"] = None
                base_rows[iid] = EvidenceRow(**merged)
            else:
                base_rows[iid] = EvidenceRow(**ov)

    ordered = list(base_rows.values())
    out_path = write_evidence_table(ordered, out_table)
    print(f"Wrote {len(ordered)} evidence rows -> {out_path}")
    for r in ordered:
        print(
            f"  {r.item_id}\t[{r.status}]\t{r.sheet_name}!{r.cell_ref}\t{r.item_label}\t"
            f"<- {r.source_pdf} p.{r.pdf_page} ({r.anchor_text}: {r.source_value_text})"
        )


def _run_match(
    *,
    xlsx: str,
    pdfs: list[str] | None,
    out_dir: str,
    model: str,
    base_url: str,
    api_key: str | None,
    systemone_model: str,
    systemone_base_url: str,
    systemone_api_key: str | None,
    concurrency: int,
    top_k: int,
    cache_dir: str | None,
    lib_dir: str | None,
    color: str | None,
    ocr: bool,
    ocr_base_url: str | None,
    ocr_api_key: str | None,
    ocr_dpi: int | None,
    ocr_concurrency: int,
    ocr_cache_dir: str | None,
) -> list[Path]:
    try:
        resolved_key = resolve_api_key(api_key)
    except MissingApiKeyError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    resolved_pdfs = _resolve_input_pdfs(pdfs, cache_dir=cache_dir, lib_dir=lib_dir)

    log_step(f"Extracting target cells from {xlsx}...")
    cells = _extract_target_cells(
        xlsx,
        color=color,
    )
    if cells:
        log_step(f"Extracting workbook context for {len(cells)} cell(s) with {model}...")
        sheet_dump = dump_workbook_context(xlsx, cells)
        cells = extract_context_with_llm(
            sheet_dump,
            cells,
            model=model,
            base_url=base_url,
            api_key=resolved_key,
        )
    ocr_client = _build_ocr_client(
        ocr=ocr,
        ocr_base_url=ocr_base_url,
        ocr_api_key=ocr_api_key,
        ocr_dpi=ocr_dpi,
        ocr_concurrency=ocr_concurrency,
        ocr_cache_dir=ocr_cache_dir,
        cache_dir=cache_dir,
    )
    s1_filter = (
        SystemOneFilter(
            model=systemone_model.strip(),
            base_url=systemone_base_url,
            api_key=systemone_api_key,
            concurrency=concurrency,
        )
        if systemone_model.strip()
        else None
    )
    log_step(f"Syncing {len(resolved_pdfs)} PDF(s) and libraries with cache...")
    cached_pdfs, _libs, index = ensure_cached_libraries(
        resolved_pdfs,
        cache_dir=cache_dir,
        lib_dir=lib_dir,
        systemone_filter=s1_filter,
        ocr_client=ocr_client,
        enable_ocr=ocr,
    )
    log_step(f"Searching candidates for {len(cells)} cell(s)...")
    pairs = [(cell, index.find_candidates_for_cell(cell, max_results=top_k)) for cell in cells]
    log_step(f"Matching {len(pairs)} cell(s) with System One ({systemone_model})...")
    rows = match_cells_with_systemone(
        pairs,
        model=systemone_model,
        base_url=systemone_base_url,
        api_key=systemone_api_key,
        concurrency=concurrency,
    )
    table_path = write_evidence_table(rows, Path(out_dir) / "3_evidence_table.xlsx")
    print(f"Matched {len(rows)} items with System One '{systemone_model}' -> {table_path}")
    for r in rows:
        print(
            f"  {r.item_id}\t[{r.status}]\t{r.item_label} ({r.sheet_value}) -> "
            f"{r.source_pdf} p.{r.pdf_page} [{r.anchor_text}: {r.source_value_text}] {r.notes}"
        )
    return cached_pdfs


@app.command()
def match(
    xlsx: Annotated[str, typer.Argument()],
    pdfs: Annotated[list[str] | None, typer.Argument(help="Reference PDFs (defaults to cached PDFs)")] = None,
    out_dir: Annotated[str, typer.Option("-o", "--out-dir")] = "output",
    model: Annotated[str, typer.Option("--model")] = DEFAULT_MODEL,
    base_url: Annotated[str, typer.Option("--base-url", help="OpenAI-compatible API base URL")] = DEFAULT_BASE_URL,
    api_key: ApiKeyOpt = None,
    systemone_model: Annotated[
        str,
        typer.Option(
            "--systemone-model",
            envvar="MARKVAL_SYSTEMONE_MODEL",
            help="System One model name for candidate matching (e.g. 'kev:latest')",
        ),
    ] = DEFAULT_SYSTEMONE_MODEL or "kev:latest",
    systemone_base_url: Annotated[
        str,
        typer.Option(
            "--systemone-base-url",
            envvar="MARKVAL_SYSTEMONE_BASE_URL",
            help="System One endpoint base URL",
        ),
    ] = DEFAULT_SYSTEMONE_BASE_URL,
    systemone_api_key: SystemOneApiKeyOpt = None,
    concurrency: Annotated[
        int,
        typer.Option("--concurrency", help="Parallel /v1/systemone requests"),
    ] = 4,
    top_k: Annotated[int, typer.Option("--top-k")] = 5,
    cache_dir: CacheDirOpt = None,
    lib_dir: LibDirOpt = None,
    color: ColorOpt = None,
    ocr: OcrOpt = True,
    ocr_base_url: OcrBaseUrlOpt = None,
    ocr_api_key: OcrApiKeyOpt = None,
    ocr_dpi: OcrDpiOpt = None,
    ocr_concurrency: OcrConcurrencyOpt = DEFAULT_OCR_CONCURRENCY,
    ocr_cache_dir: OcrCacheDirOpt = None,
) -> None:
    """Extract sheet context & match against PDFs via System One -> 3_evidence_table.xlsx."""
    _run_match(
        xlsx=xlsx,
        pdfs=pdfs,
        out_dir=out_dir,
        model=model,
        base_url=base_url,
        api_key=api_key,
        systemone_model=systemone_model,
        systemone_base_url=systemone_base_url,
        systemone_api_key=systemone_api_key,
        concurrency=concurrency,
        top_k=top_k,
        cache_dir=cache_dir,
        lib_dir=lib_dir,
        color=color,
        ocr=ocr,
        ocr_base_url=ocr_base_url,
        ocr_api_key=ocr_api_key,
        ocr_dpi=ocr_dpi,
        ocr_concurrency=ocr_concurrency,
        ocr_cache_dir=ocr_cache_dir,
    )


@app.command()
def render(
    xlsx: Annotated[str, typer.Argument()],
    table: Annotated[str, typer.Argument(help="Path to 3_evidence_table.xlsx (auto-generated or human-edited)")],
    pdfs: Annotated[list[str] | None, typer.Argument(help="Optional explicit source PDF paths (defaults to cached PDFs)")] = None,
    out_dir: Annotated[str, typer.Option("-o", "--out-dir")] = "output",
    no_previews: Annotated[bool, typer.Option("--no-previews")] = False,
    cache_dir: CacheDirOpt = None,
    lib_dir: LibDirOpt = None,
    ocr: OcrOpt = True,
    ocr_base_url: OcrBaseUrlOpt = None,
    ocr_api_key: OcrApiKeyOpt = None,
    ocr_dpi: OcrDpiOpt = None,
    ocr_concurrency: OcrConcurrencyOpt = DEFAULT_OCR_CONCURRENCY,
    ocr_cache_dir: OcrCacheDirOpt = None,
) -> None:
    """Deterministically render marked sheet PDF & marked source PDFs from 3_evidence_table.xlsx."""
    rows = read_evidence_table(table)
    log_step(f"Rendering deliverables for {len(rows)} row(s) -> {out_dir}...")
    src_pdfs = _resolve_source_pdfs(
        rows,
        pdfs or [],
        Path(xlsx).resolve().parent,
        cache_dir=cache_dir,
        lib_dir=lib_dir,
    )
    ocr_client = _build_ocr_client(
        ocr=ocr,
        ocr_base_url=ocr_base_url,
        ocr_api_key=ocr_api_key,
        ocr_dpi=ocr_dpi,
        ocr_concurrency=ocr_concurrency,
        ocr_cache_dir=ocr_cache_dir,
        cache_dir=cache_dir,
    )
    summary = render_all_deliverables(
        xlsx_path=xlsx,
        rows=rows,
        source_pdfs=src_pdfs,
        out_dir=out_dir,
        with_previews=not no_previews,
        ocr_client=ocr_client,
        enable_ocr=ocr,
    )
    print(f"Deliverable 1 (Marked Sheet PDF): {summary.marked_sheet_pdf} ({summary.sheet_marks_placed} marks)")
    for p in summary.marked_source_pdfs:
        cnt = summary.marks_by_source_pdf.get(str(p), summary.source_marks_placed)
        print(f"Deliverable 2 (Marked Source PDF): {p} ({cnt} marks)")
    for p in summary.marked_excerpt_pdfs:
        print(f"Deliverable 2 Excerpt (Marked Pages Only): {p}")
    print(f"Deliverable 3 (Evidence Table): {Path(table).resolve()}")
    if summary.preview_images:
        print(f"Cropped Previews: {len(summary.preview_images)} PNGs in {Path(out_dir).resolve() / 'previews'}")
    for w in summary.warnings:
        print(f"  WARNING: {w}", file=sys.stderr)


@app.command()
def auto(
    xlsx: Annotated[str, typer.Argument()],
    pdfs: Annotated[list[str] | None, typer.Argument(help="Reference PDFs (defaults to cached PDFs)")] = None,
    out_dir: Annotated[str, typer.Option("-o", "--out-dir")] = "output",
    model: Annotated[str, typer.Option("--model")] = DEFAULT_MODEL,
    base_url: Annotated[str, typer.Option("--base-url", help="OpenAI-compatible API base URL")] = DEFAULT_BASE_URL,
    api_key: ApiKeyOpt = None,
    systemone_model: Annotated[
        str,
        typer.Option(
            "--systemone-model",
            envvar="MARKVAL_SYSTEMONE_MODEL",
            help="System One model name for candidate matching (e.g. 'kev:latest')",
        ),
    ] = DEFAULT_SYSTEMONE_MODEL or "kev:latest",
    systemone_base_url: Annotated[
        str,
        typer.Option(
            "--systemone-base-url",
            envvar="MARKVAL_SYSTEMONE_BASE_URL",
            help="System One endpoint base URL",
        ),
    ] = DEFAULT_SYSTEMONE_BASE_URL,
    systemone_api_key: SystemOneApiKeyOpt = None,
    concurrency: Annotated[
        int,
        typer.Option("--concurrency", help="Parallel /v1/systemone requests"),
    ] = 4,
    top_k: Annotated[int, typer.Option("--top-k")] = 5,
    cache_dir: CacheDirOpt = None,
    lib_dir: LibDirOpt = None,
    color: ColorOpt = None,
    no_previews: Annotated[bool, typer.Option("--no-previews")] = False,
    ocr: OcrOpt = True,
    ocr_base_url: OcrBaseUrlOpt = None,
    ocr_api_key: OcrApiKeyOpt = None,
    ocr_dpi: OcrDpiOpt = None,
    ocr_concurrency: OcrConcurrencyOpt = DEFAULT_OCR_CONCURRENCY,
    ocr_cache_dir: OcrCacheDirOpt = None,
) -> None:
    """Run LLM context extraction, System One matching & PDF highlighter rendering end-to-end."""
    cached_pdfs = _run_match(
        xlsx=xlsx,
        pdfs=pdfs,
        out_dir=out_dir,
        model=model,
        base_url=base_url,
        api_key=api_key,
        systemone_model=systemone_model,
        systemone_base_url=systemone_base_url,
        systemone_api_key=systemone_api_key,
        concurrency=concurrency,
        top_k=top_k,
        cache_dir=cache_dir,
        lib_dir=lib_dir,
        color=color,
        ocr=ocr,
        ocr_base_url=ocr_base_url,
        ocr_api_key=ocr_api_key,
        ocr_dpi=ocr_dpi,
        ocr_concurrency=ocr_concurrency,
        ocr_cache_dir=ocr_cache_dir,
    )
    render(
        xlsx=xlsx,
        table=str(Path(out_dir) / "3_evidence_table.xlsx"),
        pdfs=[str(p) for p in cached_pdfs],
        out_dir=out_dir,
        no_previews=no_previews,
        cache_dir=cache_dir,
        lib_dir=lib_dir,
        ocr=ocr,
        ocr_base_url=ocr_base_url,
        ocr_api_key=ocr_api_key,
        ocr_dpi=ocr_dpi,
        ocr_concurrency=ocr_concurrency,
        ocr_cache_dir=ocr_cache_dir,
    )


@app.command("build-library")
def build_library(
    pdfs: Annotated[list[str] | None, typer.Argument(help="Reference PDFs to extract and filter (defaults to cached PDFs)")] = None,
    cache_dir: CacheDirOpt = None,
    lib_dir: LibDirOpt = None,
    systemone_model: Annotated[
        str,
        typer.Option(
            "--systemone-model",
            envvar="MARKVAL_SYSTEMONE_MODEL",
            help="System One model name for noise filtering (e.g. 'kev:latest')",
        ),
    ] = DEFAULT_SYSTEMONE_MODEL or "kev:latest",
    systemone_base_url: Annotated[
        str,
        typer.Option(
            "--systemone-base-url",
            envvar="MARKVAL_SYSTEMONE_BASE_URL",
            help="System One endpoint base URL",
        ),
    ] = DEFAULT_SYSTEMONE_BASE_URL,
    systemone_api_key: SystemOneApiKeyOpt = None,
    threshold: Annotated[
        float,
        typer.Option("--threshold", help="Minimum P(keep) threshold in [0.0, 1.0]"),
    ] = 0.5,
    concurrency: Annotated[
        int,
        typer.Option("--concurrency", help="Parallel /v1/systemone requests"),
    ] = 4,
    rebuild: Annotated[
        bool,
        typer.Option("--rebuild", help="Re-extract from PDF instead of filtering existing library JSON"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Report record counts without writing JSON files"),
    ] = False,
    ocr: OcrOpt = True,
    ocr_base_url: OcrBaseUrlOpt = None,
    ocr_api_key: OcrApiKeyOpt = None,
    ocr_dpi: OcrDpiOpt = None,
    ocr_concurrency: OcrConcurrencyOpt = DEFAULT_OCR_CONCURRENCY,
    ocr_cache_dir: OcrCacheDirOpt = None,
) -> None:
    """Build or clean per-literature library JSONs using a System One decision model."""
    resolved_pdfs = _resolve_input_pdfs(pdfs, cache_dir=cache_dir, lib_dir=lib_dir)
    ocr_client = _build_ocr_client(
        ocr=ocr,
        ocr_base_url=ocr_base_url,
        ocr_api_key=ocr_api_key,
        ocr_dpi=ocr_dpi,
        ocr_concurrency=ocr_concurrency,
        ocr_cache_dir=ocr_cache_dir,
        cache_dir=cache_dir,
    )
    s1_filter = (
        SystemOneFilter(
            model=systemone_model.strip(),
            base_url=systemone_base_url,
            api_key=systemone_api_key,
            threshold=threshold,
            concurrency=concurrency,
        )
        if systemone_model.strip()
        else None
    )
    for idx, pdf_path in enumerate(resolved_pdfs, start=1):
        log_step(f"[{idx}/{len(resolved_pdfs)}] Processing {pdf_path.name}...")
        existing = None if rebuild else load_library_doc(pdf_path, lib_dir=lib_dir, cache_dir=cache_dir)
        if existing is not None:
            before_count = len(existing.records)
            index = (
                PdfCorpusIndex([pdf_path], ocr_client=ocr_client, enable_ocr=ocr)
                if s1_filter is not None and any(not r.verified and r.origin == "auto" for r in existing.records)
                else None
            )
            log_step(f"Filtering {before_count} existing records with {systemone_model}...")
            doc = filter_library_doc(
                existing,
                systemone_filter=s1_filter,
                index=index,
                pdf_path=pdf_path,
            )
            mode = "filtered"
        else:
            index = PdfCorpusIndex([pdf_path], ocr_client=ocr_client, enable_ocr=ocr)
            log_step(f"Extracting draft records from {pdf_path.name}...")
            raw_doc = build_library_draft(pdf_path, index=index)
            before_count = len(raw_doc.records)
            log_step(f"Filtering {before_count} draft records with {systemone_model}...")
            doc = filter_library_doc(
                raw_doc,
                systemone_filter=s1_filter,
                index=index,
            )
            mode = "rebuilt"

        after_count = len(doc.records)
        reduction = ((before_count - after_count) / before_count * 100.0) if before_count else 0.0
        if dry_run:
            print(
                f"[dry-run] {pdf_path.name} ({mode}): {before_count} -> {after_count} records "
                f"(-{reduction:.1f}%)"
            )
        else:
            out_path = save_library_doc(
                doc,
                lib_dir=lib_dir,
                cache_dir=cache_dir,
                source_pdf_path=pdf_path,
            )
            print(
                f"{pdf_path.name} ({mode}): {before_count} -> {after_count} records "
                f"(-{reduction:.1f}%) -> {out_path}"
            )


@app.command()
def studio(
    pdfs: Annotated[list[str] | None, typer.Argument(help="Reference PDFs (defaults to cached PDFs or *.pdf in cwd)")] = None,
    cache_dir: CacheDirOpt = None,
    lib_dir: LibDirOpt = None,
    model: Annotated[str, typer.Option("--model", help="LLM model for BBox field suggestions")] = DEFAULT_MODEL,
    base_url: Annotated[str, typer.Option("--base-url", help="OpenAI-compatible API base URL")] = DEFAULT_BASE_URL,
    api_key: ApiKeyOpt = None,
    systemone_model: Annotated[
        str,
        typer.Option(
            "--systemone-model",
            envvar="MARKVAL_SYSTEMONE_MODEL",
            help="Optional System One model for draft noise filtering (e.g. 'kev:latest')",
        ),
    ] = DEFAULT_SYSTEMONE_MODEL,
    systemone_base_url: Annotated[
        str,
        typer.Option(
            "--systemone-base-url",
            envvar="MARKVAL_SYSTEMONE_BASE_URL",
            help="System One endpoint base URL",
        ),
    ] = DEFAULT_SYSTEMONE_BASE_URL,
    systemone_api_key: SystemOneApiKeyOpt = None,
    systemone_threshold: Annotated[
        float,
        typer.Option("--systemone-threshold", help="Minimum P(keep) threshold in [0.0, 1.0]"),
    ] = 0.5,
    port: Annotated[int, typer.Option("--port")] = 8765,
    no_open: Annotated[bool, typer.Option("--no-open", help="Do not open browser automatically")] = False,
    ocr: OcrOpt = True,
    ocr_base_url: OcrBaseUrlOpt = None,
    ocr_api_key: OcrApiKeyOpt = None,
    ocr_dpi: OcrDpiOpt = None,
    ocr_concurrency: OcrConcurrencyOpt = DEFAULT_OCR_CONCURRENCY,
    ocr_cache_dir: OcrCacheDirOpt = None,
) -> None:
    """Launch local web GUI to curate, edit, and save per-literature JSON libraries."""
    resolved_pdfs = _resolve_input_pdfs(
        pdfs,
        cache_dir=cache_dir,
        lib_dir=lib_dir,
        fallback_cwd=True,
    )
    ocr_client = _build_ocr_client(
        ocr=ocr,
        ocr_base_url=ocr_base_url,
        ocr_api_key=ocr_api_key,
        ocr_dpi=ocr_dpi,
        ocr_concurrency=ocr_concurrency,
        ocr_cache_dir=ocr_cache_dir,
        cache_dir=cache_dir,
    )
    run_studio_server(
        pdf_paths=resolved_pdfs,
        lib_dir=lib_dir,
        port=port,
        open_browser=not no_open,
        model=model,
        base_url=base_url,
        api_key=api_key,
        systemone_model=systemone_model,
        systemone_base_url=systemone_base_url,
        systemone_api_key=systemone_api_key,
        systemone_threshold=systemone_threshold,
        ocr_client=ocr_client,
        enable_ocr=ocr,
        cache_dir=cache_dir,
    )


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    try:
        app(args=argv)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return 1 if exc.code else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
