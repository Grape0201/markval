"""Command-line interface for markval (works standalone with Ollama OR as deterministic tools for Pi/OpenCode SKILL)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .excel_table import read_evidence_table, write_evidence_table
from .highlighter import render_all_deliverables
from .library import DEFAULT_LIB_DIR, load_all_libraries, search_libraries_for_cell
from .local_llm import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    deterministic_fallback_row,
    extract_context_with_llm,
    match_cells_with_local_llm,
)
from .models import (
    ColorGroup,
    EvidenceRow,
    PdfCandidate,
    SheetInputCell,
    SourceLibraryDoc,
)
from .pdf_search import PdfCorpusIndex
from .sheet_inspector import (
    dump_workbook_context,
    group_dataonly_cells_by_color,
    inspect_workbook,
)
from .studio_server import run_studio_server


def _print_color_groups(groups: list[ColorGroup]) -> None:
    print("Data-only cells grouped by fill color:")
    for idx, g in enumerate(groups, start=1):
        sample_str = ", ".join(g.samples[:3])
        print(f"  [{idx}] {g.label:<22} ({g.count} cells)  e.g. {sample_str}")


def _select_colors_interactively(groups: list[ColorGroup]) -> list[str] | None:
    if not groups:
        return None
    _print_color_groups(groups)
    raw = input("対象とする色の番号をカンマ区切りで入力 (例: 1,2 / 空Enterで全色): ").strip()
    if not raw or raw.lower() == "all":
        return None
    selected: list[str] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if part.isdigit():
            i = int(part) - 1
            if 0 <= i < len(groups):
                selected.append(groups[i].color_key)
        else:
            selected.append(part)
    return selected or None


def _extract_target_cells(args: argparse.Namespace) -> list[SheetInputCell]:
    fill_colors: list[str] | None = getattr(args, "color", None) or None
    all_colors: bool = bool(getattr(args, "all_colors", False))
    select_color: bool = bool(getattr(args, "select_color", False))

    if fill_colors is None and not all_colors:
        is_tty = sys.stdin.isatty() and sys.stdout.isatty()
        if select_color or (is_tty and not getattr(args, "json", False)):
            groups = group_dataonly_cells_by_color(args.xlsx)
            if select_color or len(groups) > 1:
                fill_colors = _select_colors_interactively(groups)

    return inspect_workbook(args.xlsx, fill_colors=fill_colors)


def _cmd_colors(args: argparse.Namespace) -> int:
    groups = group_dataonly_cells_by_color(args.xlsx)
    if args.json:
        print(json.dumps([g.model_dump() for g in groups], ensure_ascii=False, indent=2))
    else:
        _print_color_groups(groups)
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    cells = _extract_target_cells(args)
    if args.json:
        print(json.dumps([c.model_dump() for c in cells], ensure_ascii=False, indent=2))
    else:
        print(f"Extracted {len(cells)} data-only numeric cells from {args.xlsx}:")
        for c in cells:
            color_tag = f"[{c.fill_color}]" if c.fill_color else ""
            print(
                f"  {c.item_id}\t{c.sheet_name}!{c.cell_ref}\t{color_tag}\t= {c.raw_value}"
            )
    return 0


def _load_relevant_libraries(pdfs: list[str], lib_dir: str | Path) -> dict[str, SourceLibraryDoc]:
    all_libs = load_all_libraries(lib_dir)
    if not all_libs:
        return {}
    wanted = {Path(p).name for p in pdfs}
    return {k: v for k, v in all_libs.items() if k in wanted}


def _find_combined_candidates(
    cell: SheetInputCell,
    index: PdfCorpusIndex,
    libs: dict[str, SourceLibraryDoc],
    top_k: int,
) -> list[PdfCandidate]:
    lib_cands = search_libraries_for_cell(cell, libs, max_results=top_k) if libs else []
    raw_cands = index.find_candidates_for_cell(cell, max_results=top_k)
    merged: list[PdfCandidate] = []
    seen: set[tuple[str, int, str, str]] = set()
    for c in [*lib_cands, *raw_cands]:
        k = (c.pdf_name, c.pdf_page, c.anchor_text, c.matched_token)
        if k in seen:
            continue
        seen.add(k)
        merged.append(c.model_copy(update={"cand_id": f"C{len(merged) + 1}"}))
        if len(merged) >= top_k:
            break
    return merged


def _cmd_candidates(args: argparse.Namespace) -> int:
    """One-shot compact digest of all sheet input cells + top PDF candidates (ideal for Pi/OpenCode SKILL)."""
    cells = _extract_target_cells(args)
    index = PdfCorpusIndex(args.pdfs)
    libs = _load_relevant_libraries(args.pdfs, args.lib_dir)
    payload = []
    for cell in cells:
        cands = _find_combined_candidates(cell, index, libs, max(args.top_k, 1))
        if args.json:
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
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    index = PdfCorpusIndex(args.pdfs)
    cands = index.search_query(query=args.query or "", value=args.value, max_results=args.top_k)
    if args.json:
        print(json.dumps([c.model_dump() for c in cands], ensure_ascii=False, indent=2))
    else:
        for c in cands:
            print(
                f"{c.cand_id}: {c.pdf_name} pdf_p={c.pdf_page} (doc_p={c.doc_page} {c.section_hint}) "
                f"[{c.match_kind}] anchor={c.anchor_text!r} token={c.matched_token!r}\n    {c.line_snippet}"
            )
    return 0


def _cmd_write_table(args: argparse.Namespace) -> int:
    """Create or update 3_evidence_table.xlsx from deterministic candidates + optional agent JSON overrides."""
    cells = _extract_target_cells(args)
    index = PdfCorpusIndex(args.pdfs)
    libs = _load_relevant_libraries(args.pdfs, args.lib_dir)
    base_rows: dict[str, EvidenceRow] = {}
    for cell in cells:
        cands = _find_combined_candidates(cell, index, libs, 5)
        base_rows[cell.item_id] = deterministic_fallback_row(cell, cands)

    if args.decisions_json:
        raw_data = json.loads(Path(args.decisions_json).read_text(encoding="utf-8"))
        items = raw_data["decisions"] if isinstance(raw_data, dict) and "decisions" in raw_data else raw_data
        for ov in items:
            iid = str(ov.get("item_id") or "").strip()
            if iid in base_rows:
                merged = base_rows[iid].model_dump()
                for k, v in ov.items():
                    if k in merged and v is not None:
                        merged[k] = v
                base_rows[iid] = EvidenceRow(**merged)
            else:
                base_rows[iid] = EvidenceRow(**ov)

    ordered = list(base_rows.values())
    out_path = write_evidence_table(ordered, args.out_table)
    print(f"Wrote {len(ordered)} evidence rows -> {out_path}")
    for r in ordered:
        print(f"  {r.item_id}\t[{r.status}]\t{r.sheet_name}!{r.cell_ref}\t{r.item_label}\t<- {r.source_pdf} p.{r.pdf_page} ({r.anchor_text}: {r.source_value_text})")
    return 0


def _cmd_match(args: argparse.Namespace) -> int:
    cells = _extract_target_cells(args)
    if cells:
        sheet_dump = dump_workbook_context(args.xlsx, cells)
        cells = extract_context_with_llm(sheet_dump, cells, model=args.model, base_url=args.base_url)
    index = PdfCorpusIndex(args.pdfs)
    libs = _load_relevant_libraries(args.pdfs, args.lib_dir)
    pairs = [(cell, _find_combined_candidates(cell, index, libs, args.top_k)) for cell in cells]
    rows = match_cells_with_local_llm(pairs, model=args.model, base_url=args.base_url)
    out_dir = Path(args.out_dir)
    table_path = write_evidence_table(rows, out_dir / "3_evidence_table.xlsx")
    print(f"Matched {len(rows)} items with model '{args.model}' -> {table_path}")
    for r in rows:
        print(f"  {r.item_id}\t[{r.status}]\t{r.item_label} ({r.sheet_value}) -> {r.source_pdf} p.{r.pdf_page} [{r.anchor_text}: {r.source_value_text}] {r.notes}")
    return 0


def _resolve_source_pdfs(rows: list[EvidenceRow], explicit_pdfs: list[str], search_dir: Path) -> list[Path]:
    found: list[Path] = [Path(p).resolve() for p in explicit_pdfs]
    known_names = {p.name for p in found}
    for r in rows:
        if r.source_pdf and r.source_pdf not in known_names:
            for base in (search_dir, Path.cwd()):
                cand = (base / r.source_pdf).resolve()
                if cand.exists():
                    found.append(cand)
                    known_names.add(cand.name)
                    break
    return found


def _cmd_render(args: argparse.Namespace) -> int:
    rows = read_evidence_table(args.table)
    src_pdfs = _resolve_source_pdfs(rows, args.pdfs or [], Path(args.xlsx).resolve().parent)
    summary = render_all_deliverables(
        xlsx_path=args.xlsx,
        rows=rows,
        source_pdfs=src_pdfs,
        out_dir=args.out_dir,
        with_previews=not args.no_previews,
    )
    print(f"Deliverable 1 (Marked Sheet PDF): {summary.marked_sheet_pdf} ({summary.sheet_marks_placed} marks)")
    for p in summary.marked_source_pdfs:
        cnt = summary.marks_by_source_pdf.get(str(p), summary.source_marks_placed)
        print(f"Deliverable 2 (Marked Source PDF): {p} ({cnt} marks)")
    for p in summary.marked_excerpt_pdfs:
        print(f"Deliverable 2 Excerpt (Marked Pages Only): {p}")
    print(f"Deliverable 3 (Evidence Table): {Path(args.table).resolve()}")
    if summary.preview_images:
        print(f"Cropped Previews: {len(summary.preview_images)} PNGs in {Path(args.out_dir).resolve() / 'previews'}")
    for w in summary.warnings:
        print(f"  WARNING: {w}", file=sys.stderr)
    return 0


def _cmd_auto(args: argparse.Namespace) -> int:
    rc = _cmd_match(args)
    if rc != 0:
        return rc
    render_ns = argparse.Namespace(
        xlsx=args.xlsx,
        table=str(Path(args.out_dir) / "3_evidence_table.xlsx"),
        pdfs=args.pdfs,
        out_dir=args.out_dir,
        no_previews=args.no_previews,
    )
    return _cmd_render(render_ns)


def _cmd_studio(args: argparse.Namespace) -> int:
    pdfs: list[str] = [str(p) for p in (args.pdfs or [])]
    if not pdfs:
        pdfs = sorted(
            str(p)
            for p in Path.cwd().glob("*.pdf")
            if not p.name.startswith(("1_marked_", "2_marked_"))
        )
    if not pdfs:
        print("No reference PDFs found in current directory. Pass PDF paths explicitly.", file=sys.stderr)
        return 1
    run_studio_server(
        pdf_paths=pdfs,
        lib_dir=args.lib_dir,
        port=args.port,
        open_browser=not args.no_open,
        model=args.model,
        base_url=args.base_url,
    )
    return 0


def _add_color_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument(
        "--color",
        action="append",
        default=None,
        help="Target fill color key (e.g. '#FFF2CC', 'none') or sample cell ref (e.g. 'C5', 'Sheet1!C5'). Repeatable.",
    )
    sp.add_argument("--select-color", action="store_true", help="Interactively choose target fill colors")
    sp.add_argument("--all-colors", action="store_true", help="Include all data-only numeric cells without prompting")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="markval", description="Spreadsheet & Source PDF Verification Highlighter")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_col = sub.add_parser("colors", help="List data-only numeric cells grouped by fill color")
    p_col.add_argument("xlsx")
    p_col.add_argument("--json", action="store_true")
    p_col.set_defaults(func=_cmd_colors)

    p_ins = sub.add_parser("inspect", help="Extract data-only numeric cells from .xlsx")
    p_ins.add_argument("xlsx")
    _add_color_args(p_ins)
    p_ins.add_argument("--json", action="store_true")
    p_ins.set_defaults(func=_cmd_inspect)

    p_cand = sub.add_parser("candidates", help="List sheet input cells with top PDF source candidates")
    p_cand.add_argument("xlsx")
    p_cand.add_argument("pdfs", nargs="+")
    p_cand.add_argument("--top-k", type=int, default=5)
    p_cand.add_argument("--lib-dir", default=str(DEFAULT_LIB_DIR))
    _add_color_args(p_cand)
    p_cand.add_argument("--json", action="store_true")
    p_cand.set_defaults(func=_cmd_candidates)

    p_srch = sub.add_parser("search", help="Search source PDFs by nuclide/keyword and/or numeric value")
    p_srch.add_argument("pdfs", nargs="+")
    p_srch.add_argument("-q", "--query", default="")
    p_srch.add_argument("-v", "--value", type=float, default=None)
    p_srch.add_argument("--top-k", type=int, default=8)
    p_srch.add_argument("--json", action="store_true")
    p_srch.set_defaults(func=_cmd_search)

    p_wt = sub.add_parser("write-table", help="Build 3_evidence_table.xlsx deterministically + optional agent JSON overrides")
    p_wt.add_argument("xlsx")
    p_wt.add_argument("pdfs", nargs="+")
    p_wt.add_argument("-d", "--decisions-json", default=None, help="JSON file with agent overrides")
    p_wt.add_argument("-o", "--out-table", default="output/3_evidence_table.xlsx")
    p_wt.add_argument("--lib-dir", default=str(DEFAULT_LIB_DIR))
    _add_color_args(p_wt)
    p_wt.set_defaults(func=_cmd_write_table)

    p_m = sub.add_parser("match", help="Extract sheet context & match against PDFs via local LLM -> 3_evidence_table.xlsx")
    p_m.add_argument("xlsx")
    p_m.add_argument("pdfs", nargs="+")
    p_m.add_argument("-o", "--out-dir", default="output")
    p_m.add_argument("--model", default=DEFAULT_MODEL)
    p_m.add_argument("--base-url", default=DEFAULT_BASE_URL)
    p_m.add_argument("--top-k", type=int, default=5)
    p_m.add_argument("--lib-dir", default=str(DEFAULT_LIB_DIR))
    _add_color_args(p_m)
    p_m.set_defaults(func=_cmd_match)

    p_r = sub.add_parser("render", help="Deterministically render marked sheet PDF & marked source PDFs from 3_evidence_table.xlsx")
    p_r.add_argument("xlsx")
    p_r.add_argument("table", help="Path to 3_evidence_table.xlsx (auto-generated or human-edited)")
    p_r.add_argument("pdfs", nargs="*", help="Optional explicit source PDF paths")
    p_r.add_argument("-o", "--out-dir", default="output")
    p_r.add_argument("--no-previews", action="store_true")
    p_r.set_defaults(func=_cmd_render)

    p_a = sub.add_parser("auto", help="Run local LLM context+match + PDF highlighter rendering end-to-end")
    p_a.add_argument("xlsx")
    p_a.add_argument("pdfs", nargs="+")
    p_a.add_argument("-o", "--out-dir", default="output")
    p_a.add_argument("--model", default=DEFAULT_MODEL)
    p_a.add_argument("--base-url", default=DEFAULT_BASE_URL)
    p_a.add_argument("--top-k", type=int, default=5)
    p_a.add_argument("--lib-dir", default=str(DEFAULT_LIB_DIR))
    _add_color_args(p_a)
    p_a.add_argument("--no-previews", action="store_true")
    p_a.set_defaults(func=_cmd_auto)

    p_st = sub.add_parser("studio", help="Launch local web GUI to curate, edit, and save per-literature JSON libraries")
    p_st.add_argument("pdfs", nargs="*", help="Reference PDFs (defaults to *.pdf in current directory)")
    p_st.add_argument("--lib-dir", default=str(DEFAULT_LIB_DIR), help="Directory for per-literature JSON files")
    p_st.add_argument("--model", default=DEFAULT_MODEL, help="Local LLM model for BBox field suggestions")
    p_st.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Ollama / OpenAI-compatible base URL")
    p_st.add_argument("--port", type=int, default=8765)
    p_st.add_argument("--no-open", action="store_true", help="Do not open browser automatically")
    p_st.set_defaults(func=_cmd_studio)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
