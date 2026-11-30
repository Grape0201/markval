"""LLM matcher supporting OpenAI-compatible chat completions endpoints (with required API key)."""

from __future__ import annotations

import json
import os
import re

from dotenv import load_dotenv
from openai import OpenAI, OpenAIError

from .models import (
    EvidenceRow,
    MatchStatus,
    PdfCandidate,
    SheetInputCell,
    format_doc_location,
    parse_match_status,
)
from .progress import progress_task
from .text_utils import parse_pdf_number

load_dotenv()

DEFAULT_MODEL = os.environ.get("MARKVAL_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"
DEFAULT_BASE_URL = (
    os.environ.get("MARKVAL_BASE_URL")
    or os.environ.get("OPENAI_BASE_URL")
    or "https://api.openai.com/v1"
)


class MissingApiKeyError(ValueError):
    """Raised when no OpenAI-compatible API key is provided."""


def resolve_api_key(api_key: str | None = None) -> str:
    """Resolve API key from explicit argument or environment variables, raising if missing."""
    key = (
        api_key
        if api_key is not None
        else (os.environ.get("MARKVAL_API_KEY") or os.environ.get("OPENAI_API_KEY") or "")
    ).strip()
    if not key:
        raise MissingApiKeyError(
            "API key is required. Set MARKVAL_API_KEY or OPENAI_API_KEY, or pass --api-key."
        )
    return key

_UNIT_SCALE_FACTORS = (0.01, 100.0, 0.001, 1000.0, 1e-6, 1e6, 1e-9, 1e9)

_SYSTEM_PROMPT = """あなたは各種計算書・設計書・仕様書の入力根拠（エビデンス）照合を行う品質保証エンジニアです。
表計算シートの1つの「入力セル」に対して、検索された「出典PDF候補リスト」の中から最も適切な根拠箇所を1つ選び、JSONオブジェクト1つのみを出力してください。

判定ルール:
- "OK": 項目（名称・型番・条件・パラメータ名・単位）が意味的に一致し、かつ数値も一致（指数表記 1.25E+03 == 1250 や 1×10^5 == 100000、桁区切り 1,250 == 1250 等の表現差は "OK"）。
- "WARN": 項目は一致し、有効桁数の丸め（例: 0.944 vs 0.94399）または単位換算（例: m ⇄ mm, kN ⇄ N, MPa ⇄ Pa, % ⇄ 比率）で整合する場合。
- "NG": 該当する項目・条件の行が出典候補にあるが、シート入力値が転記ミス等で食い違っている場合。このとき source_value_text には出典側の正しい記載値を入れること。
- "UNRESOLVED": 候補の中に対応する根拠が見当たらない場合（cand_id は null）。

出力形式（説明文やマークダウンの前置き無しで JSON オブジェクト1つのみ出力）:
{
  "cand_id": "C1",
  "anchor_text": "SS400",
  "source_value_text": "245",
  "status": "OK",
  "notes": "表3.1 SS400の降伏点(245 MPa)と完全一致"
}
注意:
- 複数の出典PDFが混在する場合、ファイル名・表名・列見出し・単位・備考に最も整合する出典候補を選んでください。
- source_value_text には、出典PDFの候補スニペット内に実際に現れる数値トークン（例: "245", "9.4399E-01", "1×105", "3.17"）をそのまま記載してください（単位文字は含めず数値トークン単体を推奨）。
- anchor_text には、その出典ページ上の実際の行アンカー表記（材料名、規格番号、項目名、条件値など）を指定してください。
- 親見出しの下に複数行・サブ項目が続く表では、そのブロックを識別する見出しや項目名を anchor_text に指定してください。"""

_SUGGEST_SYSTEM_PROMPT = """あなたは技術基準・仕様書・規格書・各種資料PDFから出典データベースを構築するアシスタントです。
ユーザーがPDF上でドラッグ指定した箇所のテキストと、その周辺行・ページ上部の見出しをもとに、レコードの各項目案をJSONオブジェクト1つのみで出力してください。

出力形式（説明文やマークダウン無しでJSONオブジェクトのみ）:
{
  "anchor_text": "正規化した行アンカー（例: SS400, 普通ポルトランドセメント, 20℃）",
  "raw_anchor": "PDF上のそのままの表記（例: SS400, 20 °C）",
  "quantity": "パラメータ・列の意味（例: 降伏点, ヤング率, 単価, 安全率, 許容応力）",
  "unit": "単位（例: MPa, kN/m², kg/m³, 円, %, 無次元なら空文字）",
  "doc_page": "書籍・資料の記載ページ（例: p.74, 54）",
  "section": "表名や章・別表名（例: 表3.1 材料定数一覧, 別表第一）",
  "notes": "どういう計算・条件の時にこの値を使うか、同じ項目・数値の他候補とどう区別するかの簡潔な説明"
}"""

_CONTEXT_SYSTEM_PROMPT = """あなたは各種計算書（Excelシート）の構造を読み解くエンジニアです。
与えられたシート全体のダンプには、チェック対象の定数セルが [#1], [#2], ... のようにマークされています。
指定された1つの対象セルについて、上下左右のセル、表の見出し、セクションタイトル、数式での使われ方、隣接する単位や出典・備考欄を読み取り、以下の JSON オブジェクト1つのみを出力してください。

出力形式（説明文やマークダウン無しで JSON オブジェクト1つのみ）:
{
  "row_label": "対象を表す行・項目のラベル（例: SS400, 1階柱 | コンクリート Fc24）",
  "col_label": "パラメータ名・列見出し（例: 降伏点, ヤング率, 設計単価, 安全率）",
  "unit": "単位（例: MPa, kN/m², 円, %。無次元や不明なら空文字）",
  "context_note": "出典ヒント・備考・区分（例: JIS G 3101, 設計基準 表3.1 等。無ければ空文字）"
}
注意:
- 結合セルや空白で省略された親見出し・区分・条件値なども、シート全体の流れから補完して row_label / col_label に含めてください。"""


def _extract_json_obj(raw: str) -> dict:
    cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    if m:
        return json.loads(m.group(1))
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        return json.loads(cleaned[start : end + 1])
    raise ValueError(f"Could not parse JSON from LLM output: {cleaned[:200]}")


def _call_local_llm(
    user_prompt: str,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    api_key: str | None = None,
    timeout: float = 180.0,
    system_prompt: str = _SYSTEM_PROMPT,
) -> dict:
    resolved_key = resolve_api_key(api_key)
    client = OpenAI(
        api_key=resolved_key,
        base_url=base_url.rstrip("/"),
        timeout=timeout,
    )
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.0,
        max_tokens=2048,
    )
    content = resp.choices[0].message.content or ""
    return _extract_json_obj(content)


def _unresolved_row(cell: SheetInputCell, notes: str) -> EvidenceRow:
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


def _format_cell_prompt(cell: SheetInputCell, cands: list[PdfCandidate]) -> str:
    lines = [
        f'[{cell.item_id}] シート={cell.sheet_name}!{cell.cell_ref} | 行見出し="{cell.row_label}" | 列見出し="{cell.col_label}" | 入力値={cell.raw_value} | 単位="{cell.unit}" | 備考="{cell.context_note}"'
    ]
    if not cands:
        lines.append("  (候補なし)")
    for c in cands:
        doc_p = f"記載p.{c.doc_page}" if c.doc_page else ""
        lines.append(
            f'  - {c.cand_id}: {c.pdf_name} PDF_p.{c.pdf_page} ({doc_p} {c.section_hint}) [{c.match_kind}] anchor="{c.anchor_text}" token="{c.matched_token}" | 行抜粋: {c.line_snippet}'
        )
    return "以下の入力セルについて出典候補を照合し、JSONオブジェクトのみを返してください。\n\n" + "\n".join(lines)


def deterministic_fallback_row(cell: SheetInputCell, cands: list[PdfCandidate]) -> EvidenceRow:
    """Build a best-effort EvidenceRow without LLM (used for `write-table` or fallback)."""
    if not cands:
        return _unresolved_row(cell, "一致する候補が見つかりませんでした")

    top = cands[0]
    if "anchor+exact_num" in top.match_kind and "(" not in top.match_kind:
        status: MatchStatus = "OK"
        note = f"数値・アンカー一致 ({top.matched_token})"
    elif "approx_num" in top.match_kind or "(" in top.match_kind:
        status = "WARN"
        note = f"丸めまたは単位換算一致 ({top.match_kind}: {top.matched_token})"
    elif top.match_kind == "exact_num":
        status = "WARN"
        note = f"数値一致・アンカー要確認 ({top.matched_token})"
    else:
        status = "UNRESOLVED"
        note = f"アンカー行のみ一致・数値不一致の可能性 (抜粋: {top.line_snippet[:80]})"

    return EvidenceRow(
        item_id=cell.item_id,
        sheet_name=cell.sheet_name,
        cell_ref=cell.cell_ref,
        item_label=cell.combined_label,
        sheet_value=cell.raw_value,
        unit=cell.unit,
        source_pdf=top.pdf_name,
        pdf_page=top.pdf_page,
        doc_page=format_doc_location(top.doc_page, top.section_hint),
        anchor_text=top.anchor_text,
        source_value_text=top.matched_token,
        status=status,
        notes=note,
    )


def _is_plausible_rounding(src_num: float, sheet_raw: object, sheet_num: float) -> bool:
    """Return True if sheet_num can be obtained by rounding src_num to sheet's precision."""
    s = str(sheet_raw).strip().lower()
    if "e" in s:
        mantissa = s.split("e")[0].lstrip("+-").replace(".", "")
        sig = max(1, len(mantissa))
        return f"{src_num:.{sig}g}" == f"{sheet_num:.{sig}g}"
    if "." in s:
        decimals = len(s.split(".")[1])
        return abs(round(src_num, decimals) - sheet_num) <= 10 ** (-decimals) * 1.05
    return round(src_num) == sheet_num


def _verify_numeric_status(
    cell: SheetInputCell,
    source_value_text: str,
    llm_status: str,
) -> MatchStatus:
    """Cross-check LLM's status deterministically against actual numerical difference & rounding rules."""
    st = parse_match_status(llm_status)
    if st == "UNRESOLVED" or cell.numeric_value is None:
        return st

    first_tok = source_value_text.split()[0] if source_value_text.strip() else ""
    src_num = parse_pdf_number(first_tok)
    if src_num is None:
        return st

    target = cell.numeric_value
    denom = max(abs(target), 1e-30)
    if abs(src_num - target) / denom <= 1e-6:
        return "OK"
    for mult in _UNIT_SCALE_FACTORS:
        if abs(src_num * mult - target) / denom <= 1e-4 or _is_plausible_rounding(src_num * mult, cell.raw_value, target):
            return "WARN"
    if _is_plausible_rounding(src_num, cell.raw_value, target):
        return "WARN"
    return "NG"


def match_cells_with_local_llm(
    cell_candidates: list[tuple[SheetInputCell, list[PdfCandidate]]],
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    api_key: str | None = None,
) -> list[EvidenceRow]:
    """Match input cells against PDF candidates one cell at a time + deterministic numeric guardrails."""
    resolve_api_key(api_key)
    rows: list[EvidenceRow] = []

    with progress_task(f"Matching cells ({model})", total=len(cell_candidates)) as task:
        for cell, cands in cell_candidates:
            task.update(description=f"Matching {cell.item_id} ({cell.sheet_name}!{cell.cell_ref})")
            cand_lookup = {c.cand_id: c for c in cands}

            try:
                res = _call_local_llm(
                    _format_cell_prompt(cell, cands),
                    model=model,
                    base_url=base_url,
                    api_key=api_key,
                )
                if isinstance(res, dict) and isinstance(res.get("decisions"), list) and res["decisions"]:
                    dec = res["decisions"][0]
                else:
                    dec = res if isinstance(res, dict) else {}
            except MissingApiKeyError:
                raise
            except (OpenAIError, ValueError, RuntimeError, OSError) as exc:
                fb = deterministic_fallback_row(cell, cands)
                fb.notes = f"[LLMフォールバック: {exc}] {fb.notes}"
                rows.append(fb)
                task.advance(1)
                continue

            if not isinstance(dec, dict) or not dec:
                rows.append(deterministic_fallback_row(cell, cands))
                task.advance(1)
                continue

            cid = str(dec.get("cand_id") or "").strip()
            chosen = cand_lookup.get(cid)
            if chosen is None and cands and str(dec.get("status", "")).upper() != "UNRESOLVED":
                chosen = cands[0]

            if chosen is None:
                rows.append(_unresolved_row(cell, str(dec.get("notes") or "該当根拠なし")))
                task.advance(1)
                continue

            src_val_txt = str(dec.get("source_value_text") or chosen.matched_token).strip()
            anchor_txt = str(dec.get("anchor_text") or chosen.anchor_text).strip()
            verified_status = _verify_numeric_status(cell, src_val_txt, str(dec.get("status") or "UNRESOLVED"))

            rows.append(
                EvidenceRow(
                    item_id=cell.item_id,
                    sheet_name=cell.sheet_name,
                    cell_ref=cell.cell_ref,
                    item_label=cell.combined_label,
                    sheet_value=cell.raw_value,
                    unit=cell.unit,
                    source_pdf=chosen.pdf_name,
                    pdf_page=chosen.pdf_page,
                    doc_page=format_doc_location(chosen.doc_page, chosen.section_hint),
                    anchor_text=anchor_txt,
                    source_value_text=src_val_txt,
                    status=verified_status,
                    notes=str(dec.get("notes") or "").strip(),
                )
            )
            task.advance(1)

    return rows


def suggest_curated_record_with_llm(
    *,
    pdf_name: str,
    pdf_page: int,
    selected_text: str,
    selected_token: str,
    numeric_value: float | None,
    same_line_text: str,
    nearby_lines_text: str,
    header_lines_text: str,
    detected_anchor: str = "",
    detected_raw_anchor: str = "",
    detected_doc_page: str = "",
    detected_section: str = "",
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    api_key: str | None = None,
) -> dict:
    """Ask LLM to suggest metadata fields for a user-dragged PDF bbox, with safe fallback."""
    prompt = (
        f"文献PDF: {pdf_name} (PDF物理ページ: {pdf_page})\n"
        f"ページ上部の見出し・列ヘッダー:\n{header_lines_text}\n\n"
        f"周辺行:\n{nearby_lines_text}\n\n"
        f"選択箇所と同じ行:\n{same_line_text}\n\n"
        f"ユーザーがドラッグ指定したテキスト: {selected_text!r} (数値={numeric_value})\n"
        f"機械検出されたアンカー候補: {detected_anchor!r} (PDF表記={detected_raw_anchor!r})\n"
        "上記から JSON オブジェクトのみを返してください。"
    )
    fallback = {
        "anchor_text": detected_anchor,
        "raw_anchor": detected_raw_anchor,
        "quantity": "",
        "unit": "",
        "doc_page": detected_doc_page,
        "section": detected_section,
        "notes": "",
        "llm_used": False,
        "llm_error": "",
    }
    try:
        res = _call_local_llm(
            prompt,
            model=model,
            base_url=base_url,
            api_key=api_key,
            timeout=25.0,
            system_prompt=_SUGGEST_SYSTEM_PROMPT,
        )
        return {
            "anchor_text": str(res.get("anchor_text") or detected_anchor).strip(),
            "raw_anchor": str(res.get("raw_anchor") or detected_raw_anchor).strip(),
            "quantity": str(res.get("quantity") or "").strip(),
            "unit": str(res.get("unit") or "").strip(),
            "doc_page": str(res.get("doc_page") or detected_doc_page).strip(),
            "section": str(res.get("section") or detected_section).strip(),
            "notes": str(res.get("notes") or "").strip(),
            "llm_used": True,
            "llm_error": "",
        }
    except (OpenAIError, ValueError, RuntimeError, OSError) as exc:
        fallback["llm_error"] = str(exc)
        return fallback


def extract_context_with_llm(
    sheet_dump: str,
    cells: list[SheetInputCell],
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    api_key: str | None = None,
) -> list[SheetInputCell]:
    """Use LLM to extract row_label, col_label, unit, and context_note one cell at a time."""
    if not cells or not sheet_dump.strip():
        return cells

    resolve_api_key(api_key)
    updated_cells: list[SheetInputCell] = []

    with progress_task(f"Extracting context ({model})", total=len(cells)) as task:
        for cell in cells:
            task.update(description=f"Extracting context {cell.item_id} ({cell.sheet_name}!{cell.cell_ref})")
            prompt = (
                f"### Excelシート全体\n{sheet_dump}\n\n"
                f"### コンテキストを抽出すべき対象セル\n"
                f"- {cell.item_id}: {cell.sheet_name}!{cell.cell_ref} = {cell.raw_value}\n\n"
                "上記の対象セルについて、JSONオブジェクトのみを返してください。"
            )
            res = _call_local_llm(
                prompt,
                model=model,
                base_url=base_url,
                api_key=api_key,
                system_prompt=_CONTEXT_SYSTEM_PROMPT,
            )
            if isinstance(res, dict) and isinstance(res.get("contexts"), list) and res["contexts"]:
                item = res["contexts"][0]
            else:
                item = res if isinstance(res, dict) else {}

            updated_cells.append(
                cell.model_copy(
                    update={
                        "row_label": str(item.get("row_label") or cell.row_label).strip(),
                        "col_label": str(item.get("col_label") or cell.col_label).strip(),
                        "unit": str(item.get("unit") or cell.unit).strip(),
                        "context_note": str(item.get("context_note") or cell.context_note).strip(),
                    }
                )
            )
            task.advance(1)

    return updated_cells
