"""Automated unit & integration tests for markval using synthetic PDFs."""

from __future__ import annotations

from pathlib import Path

import openpyxl
import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient
from openpyxl.styles import PatternFill

import markval.local_llm as llm_mod
from markval.excel_table import read_evidence_table, write_evidence_table
from markval.highlighter import render_all_deliverables
from markval.library import (
    build_library_draft,
    cached_pdf_path,
    library_json_path,
    list_cached_pdfs,
    load_all_libraries,
    load_library_doc,
    save_library_doc,
)
from markval.local_llm import deterministic_fallback_row
from markval.models import CuratedRecord, EvidenceRow, SheetInputCell
from markval.pdf_search import (
    PdfCorpusIndex,
    locate_evidence_rect,
)
from markval.sheet_inspector import (
    dump_workbook_context,
    group_dataonly_cells_by_color,
    inspect_workbook,
)
from markval.studio_server import StudioState, create_studio_app
from markval.text_utils import (
    canonical_nuclide,
    extract_anchors_from_label,
    parse_pdf_number,
)


def _make_sample_p107_pdf(path: Path) -> Path:
    doc = fitz.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((280, 50), "52")
    p1.insert_text((72, 120), "Co-56   77.2 d   1.00")
    p1.insert_text((72, 220), "Co-60   5.2713 y   1.00")

    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((280, 50), "54")
    p2.insert_text((72, 140), "Cs-137   30.1671 y   9.4399E-01")
    doc.save(path)
    doc.close()
    return path


def _make_sample_suryo_pdf(path: Path) -> Path:
    doc = fitz.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 100), "60Co   1e5 Bq   10 Bq/g")
    p1.insert_text((72, 140), "137Cs  1e4 Bq   10 Bq/g")
    p1.insert_text((280, 800), "12")
    doc.save(path)
    doc.close()
    return path


@pytest.fixture()
def sample_p107_pdf(tmp_path: Path) -> Path:
    return _make_sample_p107_pdf(tmp_path / "P107_sample.pdf")


def test_parse_pdf_number_variants() -> None:
    # Figure dash U+2012, fullwidth minus, trailing footnote asterisk, and regulatory 'a×10b' notation
    assert parse_pdf_number("9.4399E‒01") == pytest.approx(0.94399)
    assert parse_pdf_number("5.450E－07＊") == pytest.approx(5.45e-7)
    assert parse_pdf_number("1×105") == pytest.approx(1e5)
    assert parse_pdf_number("7.0×10－7") == pytest.approx(7.0e-7)
    assert parse_pdf_number("1×10⁴") == pytest.approx(1e4)
    assert parse_pdf_number("<E‒04") is None
    assert "Cs-137" in extract_anchors_from_label("137Cs (セシウム)")
    assert "SS400" in extract_anchors_from_label("SS400 / 降伏点")
    assert "20" in extract_anchors_from_label("20 ℃ / 粘性係数")
    assert {"Co-60", "1.33"}.issubset(extract_anchors_from_label("Co-60 代表γ線 | 1.33 MeV | AP"))
    assert canonical_nuclide("60Co") == "Co-60"
    assert canonical_nuclide("137ｍBa") == "Ba-137m"
    assert canonical_nuclide("241Aｍ") == "Am-241"
    assert canonical_nuclide("コバルト60") == "Co-60"
    assert canonical_nuclide("Gy") is None


def test_reverse_lookup_scientific_and_doc_page(sample_p107_pdf: Path) -> None:
    idx = PdfCorpusIndex([sample_p107_pdf])
    cell = SheetInputCell(
        item_id="#1",
        sheet_name="Sheet1",
        cell_ref="F8",
        row_label="Cs-137",
        col_label="分岐比",
        raw_value=0.94399,
        numeric_value=0.94399,
    )
    cands = idx.find_candidates_for_cell(cell)
    assert cands, "Should find candidate for Cs-137 0.94399"
    top = cands[0]
    assert top.pdf_page == 2
    assert top.doc_page == "54"
    assert top.matched_token == "9.4399E-01"


def test_anchor_disambiguates_common_value_on_dense_page(sample_p107_pdf: Path) -> None:
    with fitz.open(sample_p107_pdf) as doc:
        page = doc[0]
        val_rect, anchor_rect = locate_evidence_rect(page, "Co-60", "1.00")
    assert val_rect is not None and anchor_rect is not None
    # Co-60 is at y=220, Co-56 is at y=120
    assert anchor_rect.y0 >= 200.0
    assert val_rect.y0 >= 200.0


def test_roundtrip_excel_and_libreoffice_color_probe(tmp_path: Path, sample_p107_pdf: Path) -> None:
    calc_xlsx = tmp_path / "calc.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "テスト計算"
    ws["A1"] = "核種"
    ws["B1"] = "半減期 (y)"
    ws["C1"] = "分岐比"
    ws["D1"] = "減衰計算"
    ws["A2"] = "Co-60"
    ws["B2"] = 5.2713
    ws["C2"] = 1.00
    ws["D2"] = "=B2*C2"
    ws["A3"] = "Cs-137"
    ws["B3"] = 30.1671
    ws["C3"] = 0.94399
    ws["D3"] = "=B3*C3"
    wb.save(calc_xlsx)

    cells = inspect_workbook(calc_xlsx)
    refs = [c.cell_ref for c in cells]
    assert refs == ["B2", "C2", "B3", "C3"]
    assert all(c.row_label == "" and c.col_label == "" for c in cells)

    ctx_map = {
        "B2": ("Co-60", "半減期", "y"),
        "C2": ("Co-60", "分岐比", ""),
        "B3": ("Cs-137", "半減期", "y"),
        "C3": ("Cs-137", "分岐比", ""),
    }
    cells = [
        c.model_copy(
            update={
                "row_label": ctx_map[c.cell_ref][0],
                "col_label": ctx_map[c.cell_ref][1],
                "unit": ctx_map[c.cell_ref][2],
            }
        )
        for c in cells
    ]

    idx = PdfCorpusIndex([sample_p107_pdf])
    rows: list[EvidenceRow] = [
        deterministic_fallback_row(c, idx.find_candidates_for_cell(c)) for c in cells
    ]
    table_path = write_evidence_table(rows, tmp_path / "3_evidence_table.xlsx")
    loaded_rows = read_evidence_table(table_path)
    assert len(loaded_rows) == 4
    assert loaded_rows[0].pdf_page == 1
    assert loaded_rows[2].pdf_page == 2

    out_dir = tmp_path / "output"
    summary = render_all_deliverables(calc_xlsx, loaded_rows, [sample_p107_pdf], out_dir)
    assert summary.marked_sheet_pdf is not None and summary.marked_sheet_pdf.exists()
    assert summary.sheet_marks_placed == 4
    assert summary.source_marks_placed == 4
    assert len(summary.marked_excerpt_pdfs) == 1
    assert not summary.warnings


def test_multisource_lookup_and_render(tmp_path: Path, sample_p107_pdf: Path) -> None:
    suryo_pdf = _make_sample_suryo_pdf(tmp_path / "suryo_sample.pdf")

    calc_xlsx = tmp_path / "multi_calc.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "計算"
    yellow = PatternFill(fill_type="solid", start_color="FFF2CC", end_color="FFF2CC")
    ws["A1"] = "核種"
    ws["B1"] = "半減期 (y)"
    ws["C1"] = "下限数量 (Bq)"
    ws["A2"] = "Co-60"
    ws["B2"] = 5.2713
    ws["B2"].fill = yellow
    ws["C2"] = 1.0e5
    ws["C2"].fill = yellow
    wb.save(calc_xlsx)

    cells = inspect_workbook(calc_xlsx, fill_color="#FFF2CC")
    assert len(cells) == 2
    ctx_map = {
        "B2": ("Co-60", "半減期", "y"),
        "C2": ("Co-60", "下限数量", "Bq"),
    }
    cells = [
        c.model_copy(
            update={
                "row_label": ctx_map[c.cell_ref][0],
                "col_label": ctx_map[c.cell_ref][1],
                "unit": ctx_map[c.cell_ref][2],
            }
        )
        for c in cells
    ]

    corpus = PdfCorpusIndex([sample_p107_pdf, suryo_pdf])
    rows = [deterministic_fallback_row(c, corpus.find_candidates_for_cell(c)) for c in cells]
    assert rows[0].source_pdf == "P107_sample.pdf"
    assert rows[1].source_pdf == "suryo_sample.pdf"

    out_dir = tmp_path / "out_multi"
    summary = render_all_deliverables(
        calc_xlsx, rows, [sample_p107_pdf, suryo_pdf], out_dir, with_previews=False
    )
    assert summary.sheet_marks_placed == 2
    assert summary.source_marks_placed == 2
    assert len(summary.marked_source_pdfs) == 2
    assert len(summary.marked_excerpt_pdfs) == 2
    assert not summary.warnings


def test_curated_library_and_studio_server(tmp_path: Path) -> None:
    suryo_pdf = _make_sample_suryo_pdf(tmp_path / "suryo_sample.pdf")
    lib_dir = tmp_path / "library"

    assert load_library_doc(suryo_pdf, lib_dir=lib_dir) is None
    draft = build_library_draft(suryo_pdf)
    saved_json = save_library_doc(draft, lib_dir=lib_dir)
    doc = load_library_doc(suryo_pdf, lib_dir=lib_dir)
    assert doc is not None
    expected_json = library_json_path(suryo_pdf, lib_dir=lib_dir)
    expected_pdf = cached_pdf_path(suryo_pdf, lib_dir=lib_dir)
    assert saved_json == expected_json
    assert expected_json.exists()
    assert expected_pdf.exists()
    assert Path(doc.pdf_path).resolve() == expected_pdf.resolve()
    assert Path(doc.original_pdf_path).resolve() == suryo_pdf.resolve()

    doc.records.insert(
        0,
        CuratedRecord(
            id="rec_custom_1",
            pdf_page=1,
            doc_page="p.12",
            section="別表第一",
            anchor_text="Co-60",
            raw_anchor="60Co",
            quantity="下限数量",
            source_token="1e5",
            numeric_value=100000.0,
            unit="Bq",
            value_bbox=[70.0, 85.0, 180.0, 110.0],
            notes="固体・密封でない場合の一般値として優先採用",
            origin="human",
            verified=True,
        ),
    )
    save_library_doc(doc, lib_dir=lib_dir)

    libs = load_all_libraries(lib_dir)
    assert "suryo_sample.pdf" in libs
    cell = SheetInputCell(
        item_id="#1",
        sheet_name="Sheet1",
        cell_ref="G8",
        row_label="60Co",
        col_label="下限数量",
        unit="Bq",
        raw_value=100000,
        numeric_value=100000.0,
    )
    cands = PdfCorpusIndex([suryo_pdf], libraries=libs).find_candidates_for_cell(cell)
    assert cands
    assert "[確定済み]" in cands[0].line_snippet
    assert "固体・密封でない場合の一般値として優先採用" in cands[0].line_snippet
    assert cands[0].value_bbox == [70.0, 85.0, 180.0, 110.0]
    assert sum(1 for c in cands if c.matched_token == "1e5") == 1

    state = StudioState([suryo_pdf], lib_dir=lib_dir)
    client = TestClient(create_studio_app(state))

    r_html = client.get("/")
    assert r_html.status_code == 200
    assert "markval studio" in r_html.text

    r_docs = client.get("/api/docs").json()
    assert len(r_docs["docs"]) == 1
    assert r_docs["docs"][0]["has_json"] is True

    r_load = client.post("/api/docs/load", json={"pdf_name": "suryo_sample.pdf"}).json()
    assert r_load["source_pdf"] == "suryo_sample.pdf"
    assert len(r_load["page_sizes"]) == r_load["total_pages"]

    r_img = client.get("/api/page-image?pdf=suryo_sample.pdf&page=1&dpi=72")
    assert r_img.status_code == 200
    assert r_img.headers["content-type"] == "image/png"

    r_reg = client.post(
        "/api/extract-region",
        json={"pdf_name": "suryo_sample.pdf", "pdf_page": 1, "bbox": [0, 0, 500, 200]},
    ).json()
    assert "raw_text" in r_reg and len(r_reg["bbox"]) == 4

    r_sug = client.post(
        "/api/suggest-from-region",
        json={"pdf_name": "suryo_sample.pdf", "pdf_page": 1, "bbox": [60, 80, 300, 120], "use_llm": False},
    ).json()
    assert len(r_sug["value_bbox"]) == 4
    assert r_sug["llm_used"] is False

    r_load.pop("page_sizes", None)
    r_load.pop("json_path", None)
    r_save = client.post("/api/docs/save", json={"doc": r_load}).json()
    assert r_save["ok"] is True

    r_err = client.post("/api/docs/load", json={"pdf_name": "missing.pdf"})
    assert r_err.status_code == 400
    assert "error" in r_err.json()


def test_color_grouping_selector_and_llm_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    xlsx_path = tmp_path / "freeform.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "自由レイアウト"
    yellow = PatternFill(fill_type="solid", start_color="FFF2CC", end_color="FFF2CC")
    blue = PatternFill(fill_type="solid", start_color="D9E1F2", end_color="D9E1F2")

    ws["A1"] = "【遮蔽計算パラメータ】"
    ws["B2"] = "Co-60 半減期"
    ws["C2"] = 5.2713
    ws["C2"].fill = yellow
    ws["D2"] = "y"
    ws["E2"] = "ICRP Pub.107"

    ws["B4"] = "仮定距離"
    ws["C4"] = 100.0
    ws["C4"].fill = blue
    ws["D4"] = "cm"

    ws["B5"] = "参照値"
    ws["C5"] = 1.0
    ws["C6"] = "=C2*C4"
    ws["C6"].fill = yellow
    wb.save(xlsx_path)

    groups = group_dataonly_cells_by_color(xlsx_path)
    by_key = {g.color_key: g for g in groups}
    assert by_key["#FFF2CC"].count == 1
    assert by_key["#D9E1F2"].count == 1
    assert by_key["none"].count == 1

    selected = inspect_workbook(xlsx_path, fill_color="C2")
    assert len(selected) == 1
    assert selected[0].cell_ref == "C2"
    assert selected[0].fill_color == "#FFF2CC"
    assert selected[0].row_label == ""

    dump = dump_workbook_context(xlsx_path, selected)
    assert "[#1]" in dump
    assert "ICRP Pub.107" in dump

    def fake_llm(prompt: str, **kwargs: object) -> dict:
        assert "[#1]" in prompt
        return {
            "row_label": "Co-60",
            "col_label": "半減期",
            "unit": "y",
            "context_note": "ICRP Pub.107",
        }

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(llm_mod, "_call_local_llm", fake_llm)
    enriched = llm_mod.extract_context_with_llm(dump, selected)
    assert len(enriched) == 1
    assert enriched[0].row_label == "Co-60"
    assert enriched[0].col_label == "半減期"
    assert enriched[0].unit == "y"
    assert enriched[0].context_note == "ICRP Pub.107"


def test_openai_api_key_optional_and_client_called(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MARKVAL_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    assert llm_mod.resolve_api_key() == "EMPTY"
    assert llm_mod.resolve_api_key("") == "EMPTY"
    assert llm_mod.resolve_api_key("  ") == "EMPTY"

    captured: dict[str, object] = {}

    class _FakeMessage:
        content = '{"ok": true}'

    class _FakeChoice:
        message = _FakeMessage()

    class _FakeResponse:
        def __init__(self) -> None:
            self.choices = [_FakeChoice()]

    class _FakeCompletions:
        def create(self, **kwargs: object) -> _FakeResponse:
            captured["create_kwargs"] = kwargs
            return _FakeResponse()

    class _FakeChat:
        completions = _FakeCompletions()

    class _FakeOpenAI:
        def __init__(self, **kwargs: object) -> None:
            captured["init_kwargs"] = kwargs
            self.chat = _FakeChat()

    monkeypatch.setattr(llm_mod, "OpenAI", _FakeOpenAI)
    out = llm_mod._call_local_llm(
        "hello",
        model="gpt-4o-mini",
        base_url="https://example.invalid/v1/",
        api_key="sk-test-123",
    )
    assert out == {"ok": True}
    assert captured["init_kwargs"] == {
        "api_key": "sk-test-123",
        "base_url": "https://example.invalid/v1",
        "timeout": 180.0,
    }
    create_kwargs = captured["create_kwargs"]
    assert isinstance(create_kwargs, dict)
    assert create_kwargs["model"] == "gpt-4o-mini"
    assert create_kwargs["temperature"] == 0.0


def test_dotenv_loads_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dotenv import load_dotenv

    monkeypatch.delenv("MARKVAL_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("OPENAI_API_KEY=sk-from-dotenv\n", encoding="utf-8")

    load_dotenv(dotenv_path=env_file, override=False)
    assert llm_mod.resolve_api_key() == "sk-from-dotenv"


def test_llm_extract_context_one_cell_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    cells = [
        SheetInputCell(item_id="#1", sheet_name="S1", cell_ref="B2", raw_value=5.2713, numeric_value=5.2713),
        SheetInputCell(item_id="#2", sheet_name="S1", cell_ref="B3", raw_value=30.1671, numeric_value=30.1671),
    ]

    ctx_prompts: list[str] = []

    def fake_ctx_llm(prompt: str, **kwargs: object) -> dict:
        ctx_prompts.append(prompt)
        if "#1" in prompt:
            return {"row_label": "Co-60", "col_label": "半減期", "unit": "y", "context_note": ""}
        return {"row_label": "Cs-137", "col_label": "半減期", "unit": "y", "context_note": ""}

    monkeypatch.setattr(llm_mod, "_call_local_llm", fake_ctx_llm)
    enriched = llm_mod.extract_context_with_llm("dummy sheet dump", cells)
    assert len(ctx_prompts) == 2
    assert "#1" in ctx_prompts[0] and "#2" not in ctx_prompts[0]
    assert "#2" in ctx_prompts[1] and "#1" not in ctx_prompts[1]
    assert [c.row_label for c in enriched] == ["Co-60", "Cs-137"]


def test_generic_structural_domain_lookup_and_render(tmp_path: Path) -> None:
    """Verify domain-agnostic lookup, column header alignment, and rendering for structural steel specs."""
    spec_pdf = tmp_path / "JIS_G3101_sample.pdf"
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text((72, 48), "JIS G 3101 一般構造用圧延鋼材 規格表", fontsize=12)
    p1.insert_text((72, 80), "表1 機械的性質", fontsize=11)
    p1.insert_text((72, 108), "種類      降伏点(MPa)    引張強さ(MPa)    ヤング率(GPa)")
    p1.insert_text((72, 136), "SS400     245            400              205")
    p1.insert_text((72, 164), "SM490A    325            490              205")
    doc.save(spec_pdf)
    doc.close()

    calc_xlsx = tmp_path / "beam_calc.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "梁断面算定"
    ws["A1"] = "鋼種"
    ws["B1"] = "降伏点 (MPa)"
    ws["C1"] = "ヤング率 (GPa)"
    ws["A2"] = "SS400"
    ws["B2"] = 245
    ws["C2"] = 205
    ws["B2"].fill = PatternFill("solid", fgColor="FFF2CC")
    ws["C2"].fill = PatternFill("solid", fgColor="FFF2CC")
    wb.save(calc_xlsx)

    corpus = PdfCorpusIndex([spec_pdf])
    c_yield = SheetInputCell(
        item_id="#1",
        sheet_name="梁断面算定",
        cell_ref="B2",
        row_label="SS400",
        col_label="降伏点",
        unit="MPa",
        raw_value=245,
        numeric_value=245.0,
        context_note="JIS G 3101",
    )
    c_young = SheetInputCell(
        item_id="#2",
        sheet_name="梁断面算定",
        cell_ref="C2",
        row_label="SS400",
        col_label="ヤング率",
        unit="GPa",
        raw_value=205,
        numeric_value=205.0,
        context_note="JIS G 3101",
    )

    cands_yield = corpus.find_candidates_for_cell(c_yield)
    cands_young = corpus.find_candidates_for_cell(c_young)
    assert cands_yield and cands_yield[0].matched_token == "245"
    assert cands_yield[0].anchor_text == "SS400"
    assert cands_young and cands_young[0].matched_token == "205"

    rows = [
        deterministic_fallback_row(c_yield, cands_yield),
        deterministic_fallback_row(c_young, cands_young),
    ]
    assert all(r.status == "OK" for r in rows)

    out_dir = tmp_path / "out_generic"
    summary = render_all_deliverables(calc_xlsx, rows, [spec_pdf], out_dir, with_previews=False)
    assert summary.marked_sheet_pdf is not None and summary.marked_sheet_pdf.exists()
    assert len(summary.marked_source_pdfs) == 1
    assert summary.marked_source_pdfs[0].exists()


def test_systemone_library_draft_and_filter_preserves_verified(tmp_path: Path) -> None:
    import json

    import httpx

    from markval.library import build_library_draft, filter_library_doc
    from markval.systemone import SystemOneFilter

    pdf_path = tmp_path / "noisy_spec.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 60), "Publication 116")
        page.insert_text((72, 80), "Copyright 2022")
        page.insert_text((72, 120), "Table 3.1 Material Constants")
        page.insert_text((72, 140), "SS400   245   205")
        doc.save(pdf_path)

    seen_endpoints: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_endpoints.append(request.url.path)
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "kev:latest"
        assert "keep_record" in body["questions"]
        state = body["state"]
        is_data = "SS400" in state
        return httpx.Response(
            200,
            json={
                "model": "kev:latest",
                "answers": {
                    "keep_record": {
                        "type": "choice",
                        "choice": "keep" if is_data else "drop",
                        "probabilities": {
                            "keep": 0.92 if is_data else 0.12,
                            "drop": 0.08 if is_data else 0.88,
                        },
                    }
                },
            },
        )

    s1 = SystemOneFilter(
        model="kev:latest",
        base_url="http://localhost:11434",
        threshold=0.5,
        concurrency=1,
        transport=httpx.MockTransport(handler),
    )

    raw_doc = build_library_draft(pdf_path)
    assert len(raw_doc.records) >= 4

    filtered_draft = build_library_draft(pdf_path, systemone_filter=s1)
    assert seen_endpoints and all(p == "/v1/systemone" for p in seen_endpoints)
    tokens = [r.source_token for r in filtered_draft.records]
    assert "245" in tokens
    assert "205" in tokens
    assert "116" not in tokens
    assert "2022" not in tokens

    raw_doc.records.insert(
        0,
        CuratedRecord(
            id="rec_human_1",
            pdf_page=1,
            anchor_text="Publication",
            raw_anchor="Publication",
            source_token="116",
            numeric_value=116.0,
            origin="human",
            verified=True,
        ),
    )
    cleaned = filter_library_doc(raw_doc, pdf_path=pdf_path, systemone_filter=s1)
    cleaned_ids = {r.id for r in cleaned.records}
    cleaned_tokens = [r.source_token for r in cleaned.records]
    assert "rec_human_1" in cleaned_ids
    assert "245" in cleaned_tokens
    assert "2022" not in cleaned_tokens


def test_systemone_matcher_choice_and_score_status() -> None:
    import json

    import httpx

    from markval.models import PdfCandidate
    from markval.systemone import SystemOneMatcher

    cells = [
        SheetInputCell(item_id="#1", sheet_name="S1", cell_ref="B2", row_label="SS400", col_label="降伏点", raw_value=245, numeric_value=245.0),
        SheetInputCell(item_id="#2", sheet_name="S1", cell_ref="B3", row_label="SM490", col_label="降伏点", raw_value=325, numeric_value=325.0),
        SheetInputCell(item_id="#3", sheet_name="S1", cell_ref="B4", row_label="Unknown", col_label="値", raw_value=999, numeric_value=999.0),
        SheetInputCell(item_id="#4", sheet_name="S1", cell_ref="B5", row_label="Empty", col_label="値", raw_value=10, numeric_value=10.0),
    ]

    def _cand(cid: str, anchor: str, tok: str) -> PdfCandidate:
        return PdfCandidate(
            cand_id=cid,
            pdf_name="spec.pdf",
            pdf_path="spec.pdf",
            pdf_page=1,
            anchor_text=anchor,
            matched_token=tok,
            line_snippet=f"{anchor} {tok}",
            match_kind="anchor+exact_num",
        )

    pairs = [
        (cells[0], [_cand("C1", "SS400", "245"), _cand("C2", "SS400", "400")]),
        (cells[1], [_cand("C1", "SM490", "325")]),
        (cells[2], [_cand("C1", "Other", "999")]),
        (cells[3], []),
    ]

    requests_seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/systemone"
        body = json.loads(request.content.decode("utf-8"))
        requests_seen.append(body)
        state = body["state"]
        criteria = body["questions"]["candidate"]["criteria"]
        assert "none" in criteria

        if "[#1]" in state:
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "candidate": {
                            "type": "choice",
                            "choice": "C1",
                            "probabilities": {"C1": 0.91, "C2": 0.06, "none": 0.03},
                        }
                    }
                },
            )
        if "[#2]" in state:
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "candidate": {
                            "type": "choice",
                            "choice": "C1",
                            "probabilities": {"C1": 0.65, "none": 0.35},
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "answers": {
                    "candidate": {
                        "type": "choice",
                        "choice": "none",
                        "probabilities": {"C1": 0.15, "none": 0.85},
                    }
                }
            },
        )

    matcher = SystemOneMatcher(
        model="kev:latest",
        base_url="http://localhost:11434",
        ok_threshold=0.8,
        warn_threshold=0.5,
        concurrency=2,
        transport=httpx.MockTransport(handler),
    )
    rows = matcher.match_all(pairs)

    assert len(requests_seen) == 3  # #4 has no candidates, skipped without API call
    assert [r.item_id for r in rows] == ["#1", "#2", "#3", "#4"]
    assert rows[0].status == "OK"
    assert rows[0].source_value_text == "245"
    assert "0.91" in rows[0].notes
    assert rows[1].status == "WARN"
    assert rows[1].source_value_text == "325"
    assert "0.65" in rows[1].notes
    assert rows[2].status == "UNRESOLVED"
    assert rows[3].status == "UNRESOLVED"


def test_systemone_matcher_fallback_on_http_error() -> None:
    import httpx

    from markval.models import PdfCandidate
    from markval.systemone import match_cells_with_systemone

    cell = SheetInputCell(
        item_id="#1",
        sheet_name="S1",
        cell_ref="B2",
        row_label="SS400",
        col_label="降伏点",
        raw_value=245,
        numeric_value=245.0,
    )
    cand = PdfCandidate(
        cand_id="C1",
        pdf_name="spec.pdf",
        pdf_path="spec.pdf",
        pdf_page=1,
        anchor_text="SS400",
        matched_token="245",
        line_snippet="SS400 245",
        match_kind="anchor+exact_num",
    )

    def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    rows = match_cells_with_systemone(
        [(cell, [cand])],
        model="kev:latest",
        concurrency=1,
        transport=httpx.MockTransport(error_handler),
    )
    assert len(rows) == 1
    assert rows[0].status == "OK"
    assert "SystemOneフォールバック" in rows[0].notes


def _make_scanned_pdf_with_blank_page(path: Path) -> Path:
    with fitz.open() as src_doc:
        src_page = src_doc.new_page(width=595, height=842)
        src_page.insert_text((72, 120), "Co-60   5.2713   y")
        png_bytes = src_page.get_pixmap(dpi=72).tobytes("png")

    with fitz.open() as scanned:
        p1 = scanned.new_page(width=595, height=842)
        p1.insert_image(p1.rect, stream=png_bytes)
        scanned.new_page(width=595, height=842)  # Truly blank page (should skip OCR)
        scanned.save(path)
    return path


def test_yomitoku_ocr_fallback_cache_render_and_studio(tmp_path: Path) -> None:
    import httpx

    from markval.yomitoku_ocr import YomitokuOcrClient

    scanned_pdf = _make_scanned_pdf_with_blank_page(tmp_path / " scanned_日本語.pdf".strip())
    cache_dir = tmp_path / "ocr_cache"
    calls: list[dict[str, object]] = []

    def ocr_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/studio/v1/document/analyze"
        assert request.headers["authorization"] == "Bearer ocr-secret-token"
        assert request.headers["content-type"] == "image/png"
        assert request.headers["x-yomitoku-document-id"].startswith("markval-")
        assert request.headers["x-yomitoku-page-id"] == "page-1"
        assert len(request.headers["x-yomitoku-operation-id"]) == 64
        assert request.content.startswith(b"\x89PNG")

        calls.append(dict(request.headers))
        # Simulated 144 DPI image (2x of 595x842 points -> 1190x1684 pixels)
        return httpx.Response(
            200,
            json={
                "analysis_id": "ana-1",
                "rotation": None,
                "result": {
                    "preprocess": None,
                    "paragraphs": [],
                    "tables": [],
                    "figures": [],
                    "words": [
                        {
                            "points": [[144, 220], [440, 220], [440, 250], [144, 250]],
                            "content": "Co-60 5.2713",
                            "direction": "horizontal",
                            "rec_score": 0.99,
                            "det_score": 0.98,
                        },
                        {
                            "points": [[450, 220], [470, 220], [470, 250], [450, 250]],
                            "content": "y",
                            "direction": "horizontal",
                            "rec_score": 0.99,
                            "det_score": 0.98,
                        },
                    ],
                },
            },
        )

    ocr_client = YomitokuOcrClient(
        base_url="http://127.0.0.1:8000",
        api_key="ocr-secret-token",
        dpi=144,
        concurrency=1,
        cache_dir=cache_dir,
        transport=httpx.MockTransport(ocr_handler),
    )

    corpus = PdfCorpusIndex([scanned_pdf], ocr_client=ocr_client)
    assert len(calls) == 1  # Page 1 OCRed; blank Page 2 skipped

    cell = SheetInputCell(
        item_id="#1",
        sheet_name="計算",
        cell_ref="B2",
        row_label="Co-60",
        col_label="半減期",
        unit="y",
        raw_value=5.2713,
        numeric_value=5.2713,
    )
    cands = corpus.find_candidates_for_cell(cell)
    assert cands
    assert cands[0].pdf_page == 1
    assert cands[0].matched_token == "5.2713"
    assert cands[0].anchor_text == "Co-60"

    # Second client with failing transport must hit disk cache without network calls
    def fail_transport(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("OCR API should not be called when disk cache exists")

    cached_client = YomitokuOcrClient(
        base_url="http://127.0.0.1:8000",
        api_key="ocr-secret-token",
        dpi=144,
        cache_dir=cache_dir,
        transport=httpx.MockTransport(fail_transport),
    )
    cached_corpus = PdfCorpusIndex([scanned_pdf], ocr_client=cached_client)
    assert cached_corpus.find_candidates_for_cell(cell)[0].matched_token == "5.2713"

    # End-to-end highlight rendering on the scanned PDF using cached OCR coordinates
    calc_xlsx = tmp_path / "calc.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "計算"
    ws["A1"] = "核種"
    ws["B1"] = "半減期 (y)"
    ws["A2"] = "Co-60"
    ws["B2"] = 5.2713
    wb.save(calc_xlsx)

    rows = [deterministic_fallback_row(cell, cands)]
    summary = render_all_deliverables(
        calc_xlsx,
        rows,
        [scanned_pdf],
        tmp_path / "out_ocr",
        with_previews=False,
        ocr_client=cached_client,
    )
    assert summary.sheet_marks_placed == 1
    assert summary.source_marks_placed == 1
    assert not summary.warnings

    # Studio extract_region & suggest_from_region on scanned PDF
    state = StudioState([scanned_pdf], lib_dir=tmp_path / "lib", ocr_client=cached_client)
    client = TestClient(create_studio_app(state))
    r_reg_full = client.post(
        "/api/extract-region",
        json={"pdf_name": scanned_pdf.name, "pdf_page": 1, "bbox": [70, 105, 225, 130]},
    ).json()
    assert r_reg_full["raw_text"] == "Co-60 5.2713"

    r_reg_val = client.post(
        "/api/extract-region",
        json={"pdf_name": scanned_pdf.name, "pdf_page": 1, "bbox": [140, 105, 225, 130]},
    ).json()
    assert r_reg_val["numeric_value"] == pytest.approx(5.2713)

    r_sug = client.post(
        "/api/suggest-from-region",
        json={"pdf_name": scanned_pdf.name, "pdf_page": 1, "bbox": [140, 105, 225, 130], "use_llm": False},
    ).json()
    assert r_sug["anchor_text"] == "Co-60"
    assert r_sug["numeric_value"] == pytest.approx(5.2713)


def test_yomitoku_ocr_skips_text_pdf_and_handles_missing_key_or_errors(
    tmp_path: Path,
    sample_p107_pdf: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from markval.yomitoku_ocr import MissingOcrApiKeyError, YomitokuOcrClient

    def fail_if_called(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("OCR should not be called")

    # 1. Text-bearing PDF must not invoke OCR
    text_client = YomitokuOcrClient(
        api_key="ocr-secret",
        cache_dir=tmp_path / "cache1",
        transport=httpx.MockTransport(fail_if_called),
    )
    idx_text = PdfCorpusIndex([sample_p107_pdf], ocr_client=text_client)
    assert idx_text.pages_by_pdf[sample_p107_pdf.name]

    # 2. Missing API key skips OCR gracefully by default, raises in strict mode
    monkeypatch.delenv("MARKVAL_OCR_API_KEY", raising=False)
    monkeypatch.delenv("YOMITOKU_API_KEY", raising=False)
    scanned_pdf = _make_scanned_pdf_with_blank_page(tmp_path / "scanned_nokey.pdf")

    nokey_client = YomitokuOcrClient(
        api_key="",
        cache_dir=tmp_path / "cache2",
        transport=httpx.MockTransport(fail_if_called),
    )
    idx_nokey = PdfCorpusIndex([scanned_pdf], ocr_client=nokey_client)
    assert idx_nokey.pages_by_pdf[scanned_pdf.name][0].lines == []

    strict_nokey_client = YomitokuOcrClient(
        api_key="",
        cache_dir=tmp_path / "cache3",
        strict=True,
        transport=httpx.MockTransport(fail_if_called),
    )
    with pytest.raises(MissingOcrApiKeyError):
        PdfCorpusIndex([scanned_pdf], ocr_client=strict_nokey_client)

    # 3. enable_ocr=False skips OCR
    idx_disabled = PdfCorpusIndex([scanned_pdf], enable_ocr=False)
    assert idx_disabled.pages_by_pdf[scanned_pdf.name][0].lines == []

    # 4. HTTP 503 falls back gracefully without crashing
    def err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    err_client = YomitokuOcrClient(
        api_key="ocr-secret",
        cache_dir=tmp_path / "cache4",
        transport=httpx.MockTransport(err_handler),
    )
    idx_err = PdfCorpusIndex([scanned_pdf], ocr_client=err_client)
    assert idx_err.pages_by_pdf[scanned_pdf.name][0].lines == []


def test_systemone_api_key_header_and_env_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from markval.models import PdfCandidate
    from markval.systemone import (
        LineContextItem,
        SystemOneFilter,
        SystemOneMatcher,
        match_cells_with_systemone,
        resolve_systemone_api_key,
    )

    monkeypatch.delenv("MARKVAL_SYSTEMONE_API_KEY", raising=False)
    assert resolve_systemone_api_key() == ""
    assert resolve_systemone_api_key("  explicit-key  ") == "explicit-key"

    monkeypatch.setenv("MARKVAL_SYSTEMONE_API_KEY", "  sk-litellm-sys1  ")
    assert resolve_systemone_api_key() == "sk-litellm-sys1"
    assert resolve_systemone_api_key("") == ""

    seen_auth_headers: list[str | None] = []

    def auth_handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("Authorization"))
        if request.headers.get("Authorization") != "Bearer sk-litellm-sys1":
            return httpx.Response(401, json={"error": "Unauthorized"})
        return httpx.Response(
            200,
            json={
                "answers": {
                    "keep_record": {"type": "choice", "choice": "keep", "probabilities": {"keep": 0.9}},
                    "candidate": {"type": "choice", "choice": "C1", "probabilities": {"C1": 0.9}},
                }
            },
        )

    transport = httpx.MockTransport(auth_handler)
    item = LineContextItem(
        key=(1, 0),
        pdf_name="spec.pdf",
        pdf_page=1,
        section_hint="",
        prev_line="",
        target_line="SS400 245",
        next_line="",
        anchor_text="SS400",
        sample_tokens=["245"],
    )
    s1_filter = SystemOneFilter(
        model="strands_decider/strands-decider-2B-hobson-v19",
        base_url="http://localhost:4000",
        concurrency=1,
        transport=transport,
    )
    assert s1_filter.filter_keys([item]) == {(1, 0)}

    cell = SheetInputCell(
        item_id="#1",
        sheet_name="S1",
        cell_ref="B2",
        row_label="SS400",
        col_label="降伏点",
        raw_value=245,
        numeric_value=245.0,
    )
    cand = PdfCandidate(
        cand_id="C1",
        pdf_name="spec.pdf",
        pdf_path="spec.pdf",
        pdf_page=1,
        anchor_text="SS400",
        matched_token="245",
        line_snippet="SS400 245",
        match_kind="anchor+exact_num",
    )
    rows = match_cells_with_systemone(
        [(cell, [cand])],
        model="strands_decider/strands-decider-2B-hobson-v19",
        base_url="http://localhost:4000",
        concurrency=1,
        transport=transport,
    )
    assert rows[0].status == "OK"
    assert "SystemOne:" in rows[0].notes
    assert seen_auth_headers == ["Bearer sk-litellm-sys1", "Bearer sk-litellm-sys1"]

    monkeypatch.delenv("MARKVAL_SYSTEMONE_API_KEY", raising=False)
    seen_no_auth: list[str | None] = []

    def no_auth_handler(request: httpx.Request) -> httpx.Response:
        seen_no_auth.append(request.headers.get("Authorization"))
        return httpx.Response(
            200,
            json={
                "answers": {
                    "candidate": {"type": "choice", "choice": "C1", "probabilities": {"C1": 0.9}},
                }
            },
        )

    matcher_no_key = SystemOneMatcher(
        model="kev:latest",
        base_url="http://localhost:11434",
        concurrency=1,
        transport=httpx.MockTransport(no_auth_handler),
    )
    matcher_no_key.match_all([(cell, [cand])])
    assert seen_no_auth == [None]


def test_bbox_propagates_from_extraction_through_table_to_render(
    tmp_path: Path,
    sample_p107_pdf: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from markval.highlighter import render_marked_source_pdfs
    from markval.models import parse_bbox
    from markval.systemone import match_cells_with_systemone

    # 1. Extraction produces value_bbox and anchor_bbox on PdfCandidate
    idx = PdfCorpusIndex([sample_p107_pdf])
    cell = SheetInputCell(
        item_id="#1",
        sheet_name="Sheet1",
        cell_ref="F8",
        row_label="Cs-137",
        col_label="分岐比",
        raw_value=0.94399,
        numeric_value=0.94399,
    )
    cands = idx.find_candidates_for_cell(cell)
    assert cands
    top = cands[0]
    assert top.value_bbox is not None and len(top.value_bbox) == 4
    assert top.anchor_bbox is not None and len(top.anchor_bbox) == 4

    # 2. Unified library lookup preserves CuratedRecord bboxes
    lib_dir = tmp_path / "lib"
    save_library_doc(build_library_draft(sample_p107_pdf), lib_dir=lib_dir)
    doc = load_library_doc(sample_p107_pdf, lib_dir=lib_dir)
    assert doc is not None
    lib_cands = PdfCorpusIndex([sample_p107_pdf], libraries={sample_p107_pdf.name: doc}).find_candidates_for_cell(cell)
    assert lib_cands
    lib_match = next(c for c in lib_cands if c.matched_token == top.matched_token)
    assert lib_match.value_bbox == top.value_bbox
    assert lib_match.anchor_bbox == top.anchor_bbox

    # 3. Matching (both SystemOne and deterministic fallback) propagates bboxes to EvidenceRow
    fb_row = deterministic_fallback_row(cell, cands)
    assert fb_row.value_bbox == top.value_bbox
    assert fb_row.anchor_bbox == top.anchor_bbox

    def s1_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"answers": {"candidate": {"type": "choice", "choice": "C1", "probabilities": {"C1": 0.95}}}},
        )

    s1_rows = match_cells_with_systemone(
        [(cell, cands)],
        model="kev:latest",
        concurrency=1,
        transport=httpx.MockTransport(s1_handler),
    )
    assert s1_rows[0].value_bbox == top.value_bbox
    assert s1_rows[0].anchor_bbox == top.anchor_bbox

    # 4. 3_evidence_table.xlsx round-trips value_bbox and anchor_bbox
    table_path = write_evidence_table(s1_rows, tmp_path / "3_evidence_table.xlsx")
    loaded_rows = read_evidence_table(table_path)
    assert len(loaded_rows) == 1
    assert loaded_rows[0].value_bbox == parse_bbox(top.value_bbox)
    assert loaded_rows[0].anchor_bbox == parse_bbox(top.anchor_bbox)

    # 5. Rendering uses stored bbox directly without invoking locate_evidence_rect
    def _fail_if_called(*_args: object, **_kwargs: object) -> tuple[None, None]:
        raise AssertionError("locate_evidence_rect should not be called when value_bbox is present")

    monkeypatch.setattr("markval.highlighter.locate_evidence_rect", _fail_if_called)

    # Even if source_value_text was edited/formatted differently, stored value_bbox still renders
    edited_row = loaded_rows[0].model_copy(update={"source_value_text": "unsearchable-display-override"})
    out_dir = tmp_path / "out_direct"
    m_pdfs, ex_pdfs, _, placed, _, warnings = render_marked_source_pdfs(
        [edited_row],
        {sample_p107_pdf.name: sample_p107_pdf},
        out_dir,
    )
    assert placed == 1
    assert not warnings
    assert len(m_pdfs) == 1 and m_pdfs[0].exists()
    assert len(ex_pdfs) == 1 and ex_pdfs[0].exists()


def test_render_falls_back_to_locate_when_bbox_absent(
    tmp_path: Path,
    sample_p107_pdf: Path,
) -> None:
    from markval.highlighter import render_marked_source_pdfs

    row_no_bbox = EvidenceRow(
        item_id="#1",
        sheet_name="Sheet1",
        cell_ref="C2",
        item_label="Co-60 / 分岐比",
        sheet_value=1.0,
        source_pdf=sample_p107_pdf.name,
        pdf_page=1,
        anchor_text="Co-60",
        source_value_text="1.00",
        status="OK",
        value_bbox=None,
        anchor_bbox=None,
    )
    _, _, _, placed, _, warnings = render_marked_source_pdfs(
        [row_no_bbox],
        {sample_p107_pdf.name: sample_p107_pdf},
        tmp_path / "out_fallback",
    )
    assert placed == 1
    assert not warnings


def test_write_table_override_clears_stale_bbox(
    tmp_path: Path,
    sample_p107_pdf: Path,
) -> None:
    import json

    from markval.cli import write_table

    calc_xlsx = tmp_path / "calc.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"] = "核種"
    ws["B1"] = "分岐比"
    ws["A2"] = "Cs-137"
    ws["B2"] = 0.94399
    wb.save(calc_xlsx)

    decisions_path = tmp_path / "decisions.json"
    decisions_path.write_text(
        json.dumps(
            {
                "decisions": [
                    {
                        "item_id": "#1",
                        "pdf_page": 1,
                        "anchor_text": "Co-60",
                        "source_value_text": "1.00",
                        "status": "OK",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out_table = tmp_path / "3_evidence_table.xlsx"
    write_table(
        xlsx=str(calc_xlsx),
        pdfs=[str(sample_p107_pdf)],
        decisions_json=str(decisions_path),
        out_table=str(out_table),
    )
    rows = read_evidence_table(out_table)
    assert len(rows) == 1
    assert rows[0].source_value_text == "1.00"
    assert rows[0].value_bbox is None
    assert rows[0].anchor_bbox is None


def test_unified_scoring_ranks_anchored_raw_pdf_above_unanchored_auto_library(
    tmp_path: Path,
    sample_p107_pdf: Path,
) -> None:
    other_pdf = tmp_path / "other_spec.pdf"
    with fitz.open() as doc:
        p1 = doc.new_page(width=595, height=842)
        p1.insert_text((72, 100), "MiscItem   5.2713")
        doc.save(other_pdf)

    # Only other_spec.pdf has an auto library JSON; sample_p107_pdf has no library JSON yet
    other_lib = build_library_draft(other_pdf)
    corpus = PdfCorpusIndex([other_pdf, sample_p107_pdf], libraries={other_pdf.name: other_lib})

    cell = SheetInputCell(
        item_id="#1",
        sheet_name="Sheet1",
        cell_ref="B2",
        row_label="Co-60",
        col_label="半減期",
        unit="y",
        raw_value=5.2713,
        numeric_value=5.2713,
    )
    cands = corpus.find_candidates_for_cell(cell)
    assert cands
    assert cands[0].pdf_name == sample_p107_pdf.name
    assert cands[0].anchor_text == "Co-60"


def test_cli_single_color_option_and_ambiguous_prompting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from typer.testing import CliRunner

    import markval.cli as cli_mod

    runner = CliRunner()
    help_res = runner.invoke(cli_mod.app, ["inspect", "--help"])
    assert help_res.exit_code == 0
    assert "--color" in help_res.output
    assert "--select-color" not in help_res.output
    assert "--all-colors" not in help_res.output

    # 1. Single color group (unambiguous) -> works without --color even in non-TTY / --json
    single_xlsx = tmp_path / "single.xlsx"
    wb1 = openpyxl.Workbook()
    ws1 = wb1.active
    assert ws1 is not None
    yellow = PatternFill(fill_type="solid", start_color="FFF2CC", end_color="FFF2CC")
    ws1["A1"] = 10.0
    ws1["A1"].fill = yellow
    wb1.save(single_xlsx)

    res_single = runner.invoke(cli_mod.app, ["inspect", str(single_xlsx), "--json"])
    assert res_single.exit_code == 0
    parsed_single = json.loads(res_single.output)
    assert [c["cell_ref"] for c in parsed_single] == ["A1"]

    # 2. Multiple color groups (ambiguous)
    multi_xlsx = tmp_path / "multi.xlsx"
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    assert ws2 is not None
    blue = PatternFill(fill_type="solid", start_color="D9E1F2", end_color="D9E1F2")
    ws2["A1"] = 1.0
    ws2["A1"].fill = yellow
    ws2["A2"] = 2.0
    ws2["A2"].fill = blue
    wb2.save(multi_xlsx)

    # Explicit --color selects only that single color
    res_explicit = runner.invoke(
        cli_mod.app, ["inspect", str(multi_xlsx), "--color", "#FFF2CC", "--json"]
    )
    assert res_explicit.exit_code == 0
    parsed_explicit = json.loads(res_explicit.output)
    assert [c["cell_ref"] for c in parsed_explicit] == ["A1"]

    # Non-TTY / --json without --color errors instead of guessing
    res_ambig = runner.invoke(cli_mod.app, ["inspect", str(multi_xlsx), "--json"])
    assert res_ambig.exit_code == 1
    assert "--color" in res_ambig.output

    # Interactive TTY prompts once and selects a single color
    monkeypatch.setattr(cli_mod.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli_mod.sys.stdout, "isatty", lambda: True)
    prompts: list[str] = []

    def fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        return "1"

    monkeypatch.setattr("builtins.input", fake_input)
    capsys.readouterr()
    cli_mod.inspect(str(multi_xlsx))
    tty_out = capsys.readouterr().out
    assert len(prompts) == 1
    assert "Extracted 1 data-only numeric cells" in tty_out
    extracted_section = tty_out.split("Extracted 1 data-only numeric cells", 1)[1]
    assert "Sheet!A2" in extracted_section
    assert "Sheet!A1" not in extracted_section


def test_unified_cache_copies_pdf_isolates_hashes_and_integrates_ocr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from markval.models import SourceLibraryDoc
    from markval.yomitoku_ocr import default_ocr_cache_dir

    cache_root = tmp_path / "markval_cache"
    monkeypatch.setenv("MARKVAL_CACHE_DIR", str(cache_root))
    monkeypatch.delenv("MARKVAL_OCR_CACHE_DIR", raising=False)
    assert default_ocr_cache_dir() == cache_root / "ocr"

    monkeypatch.setenv("MARKVAL_OCR_CACHE_DIR", str(tmp_path / "custom_ocr"))
    assert default_ocr_cache_dir() == tmp_path / "custom_ocr"

    # Two distinct PDFs sharing the same filename must not collide in docs/<stem>_<sha8>/
    dir_v1 = tmp_path / "v1"
    dir_v2 = tmp_path / "v2"
    dir_v1.mkdir()
    dir_v2.mkdir()
    pdf_v1 = _make_sample_p107_pdf(dir_v1 / "spec.pdf")
    pdf_v2 = _make_sample_suryo_pdf(dir_v2 / "spec.pdf")

    save_library_doc(build_library_draft(pdf_v1), cache_dir=cache_root)
    save_library_doc(build_library_draft(pdf_v2), cache_dir=cache_root)

    json_v1 = library_json_path(pdf_v1, cache_dir=cache_root)
    json_v2 = library_json_path(pdf_v2, cache_dir=cache_root)
    cached_v1 = cached_pdf_path(pdf_v1, cache_dir=cache_root)
    cached_v2 = cached_pdf_path(pdf_v2, cache_dir=cache_root)

    assert json_v1 != json_v2
    assert json_v1.parent.parent == cache_root / "docs"
    assert cached_v1.exists() and cached_v2.exists()

    loaded_v1 = load_library_doc(pdf_v1, cache_dir=cache_root)
    loaded_v2 = load_library_doc(pdf_v2, cache_dir=cache_root)
    assert loaded_v1 is not None and loaded_v2 is not None
    assert loaded_v1.pdf_sha256 != loaded_v2.pdf_sha256
    assert Path(loaded_v1.pdf_path).resolve() == cached_v1.resolve()
    assert Path(loaded_v2.pdf_path).resolve() == cached_v2.resolve()

    # Legacy flat <stem>.json fallback still loads cleanly
    legacy_dir = tmp_path / "legacy_lib"
    legacy_dir.mkdir()
    legacy_doc = SourceLibraryDoc(source_pdf="legacy.pdf", total_pages=1, records=[])
    (legacy_dir / "legacy.json").write_text(legacy_doc.model_dump_json(), encoding="utf-8")
    loaded_legacy = load_library_doc("legacy.pdf", lib_dir=legacy_dir)
    assert loaded_legacy is not None and loaded_legacy.source_pdf == "legacy.pdf"


def test_auto_and_match_save_cache_preserve_verified_and_support_omitted_pdfs(
    tmp_path: Path,
    sample_p107_pdf: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import markval.cli as cli_mod
    from markval.highlighter import RenderSummary
    from markval.systemone import LineContextItem

    cache_root = tmp_path / "cache"
    src_pdf = tmp_path / "source_inputs" / "p107_ref.pdf"
    src_pdf.parent.mkdir(parents=True)
    src_pdf.write_bytes(sample_p107_pdf.read_bytes())

    calc_xlsx = tmp_path / "calc.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"] = "核種"
    ws["B1"] = "半減期"
    ws["A2"] = "Co-60"
    ws["B2"] = 5.2713
    wb.save(calc_xlsx)

    # Mock LLM context extraction, SystemOneFilter/Matcher, and LibreOffice rendering
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(cli_mod, "extract_context_with_llm", lambda _dump, cells, **_kw: cells)

    filter_calls: list[int] = []

    class _FakeFilter:
        def __init__(self, **_kw: object) -> None:
            pass

        def filter_keys(self, items: list[LineContextItem]) -> set[tuple[int, int]]:
            filter_calls.append(len(items))
            # Drop the header/page-number line (target_line == "52") to verify filtering runs
            kept: set[tuple[int, int]] = set()
            for it in items:
                if "Co-" in it.target_line or "Cs-137" in it.target_line:
                    kept.add(it.key)
            return kept

    monkeypatch.setattr(cli_mod, "SystemOneFilter", _FakeFilter)
    monkeypatch.setattr(
        cli_mod,
        "match_cells_with_systemone",
        lambda pairs, **_kw: [deterministic_fallback_row(c, cands) for c, cands in pairs],
    )

    rendered_sources: list[list[Path]] = []

    def _fake_render_all(
        *,
        xlsx_path: str | Path,
        rows: list[EvidenceRow],
        source_pdfs: list[Path],
        out_dir: str | Path,
        **_kw: object,
    ) -> RenderSummary:
        rendered_sources.append(list(source_pdfs))
        return RenderSummary(marked_sheet_pdf=Path(out_dir) / "1_marked_calc.pdf")

    monkeypatch.setattr(cli_mod, "render_all_deliverables", _fake_render_all)

    # 1. Initial `auto` run with explicit PDF: copies PDF + saves filtered library.json
    out_dir_1 = tmp_path / "out1"
    cli_mod.auto(
        xlsx=str(calc_xlsx),
        pdfs=[str(src_pdf)],
        out_dir=str(out_dir_1),
        cache_dir=str(cache_root),
        ocr=False,
    )
    assert len(filter_calls) == 1
    cached_pdf = cached_pdf_path(src_pdf, cache_dir=cache_root)
    cached_json = library_json_path(src_pdf, cache_dir=cache_root)
    assert cached_pdf.exists()
    assert cached_json.exists()

    saved_doc = load_library_doc(src_pdf, cache_dir=cache_root)
    assert saved_doc is not None
    assert Path(saved_doc.pdf_path).resolve() == cached_pdf.resolve()
    assert Path(saved_doc.original_pdf_path).resolve() == src_pdf.resolve()
    # Page number "52" was filtered out by SystemOneFilter while nuclide lines were kept
    assert all(r.source_token != "52" for r in saved_doc.records)
    assert any(r.anchor_text == "Co-60" for r in saved_doc.records)
    assert rendered_sources[-1] == [cached_pdf.resolve()]

    # 2. Add a curated/verified record, remove the original input PDF, and run `auto` with pdfs omitted
    saved_doc.records.insert(
        0,
        CuratedRecord(
            id="rec_verified_custom",
            pdf_page=1,
            anchor_text="Co-60",
            quantity="半減期",
            source_token="5.2713",
            numeric_value=5.2713,
            unit="y",
            notes="確定済みカスタム注記",
            origin="human",
            verified=True,
        ),
    )
    save_library_doc(saved_doc, cache_dir=cache_root)
    src_pdf.unlink()  # Original PDF gone; cache copy must remain usable

    assert list_cached_pdfs(cache_dir=cache_root) == [cached_pdf.resolve()]

    out_dir_2 = tmp_path / "out2"
    cli_mod.auto(
        xlsx=str(calc_xlsx),
        pdfs=None,
        out_dir=str(out_dir_2),
        cache_dir=str(cache_root),
        ocr=False,
    )
    # SystemOneFilter should NOT re-run on already-cached library, preserving curated edits
    assert len(filter_calls) == 1
    reloaded = load_library_doc("p107_ref.pdf", cache_dir=cache_root)
    assert reloaded is not None
    assert any(r.id == "rec_verified_custom" and r.verified for r in reloaded.records)
    rows_2 = read_evidence_table(out_dir_2 / "3_evidence_table.xlsx")
    assert rows_2[0].source_pdf == "p107_ref.pdf"
    assert rendered_sources[-1] == [cached_pdf.resolve()]

    # 3. `render` and `write-table` with omitted pdfs also resolve from cache
    out_table = tmp_path / "3_det.xlsx"
    cli_mod.write_table(
        xlsx=str(calc_xlsx),
        pdfs=None,
        out_table=str(out_table),
        cache_dir=str(cache_root),
        ocr=False,
    )
    assert read_evidence_table(out_table)[0].source_pdf == "p107_ref.pdf"

    cli_mod.render(
        xlsx=str(calc_xlsx),
        table=str(out_table),
        pdfs=None,
        out_dir=str(tmp_path / "out3"),
        cache_dir=str(cache_root),
        ocr=False,
    )
    assert rendered_sources[-1] == [cached_pdf.resolve()]

    # 4. `build-library` with omitted pdfs runs over cached PDFs
    cli_mod.build_library(
        pdfs=None,
        cache_dir=str(cache_root),
        dry_run=True,
        ocr=False,
    )

