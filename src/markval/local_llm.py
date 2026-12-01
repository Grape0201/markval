"""OpenAI-compatible chat completions client for context extraction, Studio suggestions, and deterministic fallback."""

from __future__ import annotations

import json
import os
import re

from dotenv import load_dotenv
from openai import OpenAI, OpenAIError
from openai.types.chat import ChatCompletionMessageParam

from .models import (
    EvidenceRow,
    MatchStatus,
    PdfCandidate,
    SheetInputCell,
    format_doc_location,
)
from .progress import progress_task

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
    """Resolve API key from explicit argument or environment variables, defaulting to 'EMPTY'."""
    key = (
        api_key
        if api_key is not None
        else (os.environ.get("MARKVAL_API_KEY") or os.environ.get("OPENAI_API_KEY") or "")
    ).strip()
    return key or "EMPTY"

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
    system_prompt: str = "",
) -> dict:
    resolved_key = resolve_api_key(api_key)
    client = OpenAI(
        api_key=resolved_key,
        base_url=base_url.rstrip("/"),
        timeout=timeout,
    )
    messages: list[ChatCompletionMessageParam] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user_prompt})
    resp = client.chat.completions.create(
        model=model,
        messages=messages,
        temperature=0.0,
        max_tokens=2048,
    )
    content = resp.choices[0].message.content or ""
    return _extract_json_obj(content)


def deterministic_fallback_row(cell: SheetInputCell, cands: list[PdfCandidate]) -> EvidenceRow:
    """Build a best-effort EvidenceRow without LLM (used for `write-table` or fallback)."""
    if not cands:
        return EvidenceRow(
            item_id=cell.item_id,
            sheet_name=cell.sheet_name,
            cell_ref=cell.cell_ref,
            item_label=cell.combined_label,
            sheet_value=cell.raw_value,
            unit=cell.unit,
            status="UNRESOLVED",
            notes="一致する候補が見つかりませんでした",
        )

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
        anchor_bbox=top.anchor_bbox,
        value_bbox=top.value_bbox,
    )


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
