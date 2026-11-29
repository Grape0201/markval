"""Local LLM matcher supporting Ollama (including MLX models without structured-output grammar) and OpenAI-compatible endpoints."""

from __future__ import annotations

import json
import os
import re

import httpx

from .models import EvidenceRow, MatchStatus, PdfCandidate, SheetInputCell
from .pdf_search import parse_pdf_number

DEFAULT_MODEL = os.environ.get("MARKVAL_MODEL", "qwen3.8:27b-mlx")
DEFAULT_BASE_URL = os.environ.get("MARKVAL_OLLAMA_URL", "http://127.0.0.1:11434")

_SYSTEM_PROMPT = """あなたは技術計算書の入力根拠（エビデンス）照合を行う品質保証エンジニアです。
表計算シートの各「入力セル」に対して、検索された「出典PDF候補リスト」の中から最も適切な根拠箇所を1つ選び、JSON配列のみを出力してください。

判定ルール:
- "OK": 項目（核種・エネルギー・物理量・単位）が意味的に一致し、かつ数値も一致（指数表記 9.4399E-01 == 0.94399 や告示のべき乗表記 1×105 == 1.0E+05 == 100000 等の表現差は "OK"）。
- "WARN": 項目は一致し、有効桁数の丸め（例: 0.944 vs 9.4399E-01）または単位換算（例: keV ⇄ MeV, Bq ⇄ kBq/MBq, % ⇄ 比率）で整合する場合。
- "NG": 該当する核種・エネルギー・項目の行が出典候補にあるが、シート入力値が転記ミス等で食い違っている場合。このとき source_value_text には出典側の正しい記載値を入れること。
- "UNRESOLVED": 候補の中に対応する根拠が見当たらない場合（cand_id は null）。

出力形式（説明文やマークダウンの前置き無しで JSON オブジェクトのみ出力）:
{"decisions": [
  {
    "item_id": "#1",
    "cand_id": "C1",
    "anchor_text": "Cs-137",
    "source_value_text": "30.1671",
    "status": "OK",
    "notes": "表A.1 Cs-137の半減期(30.1671 y)と完全一致"
  }
]}
注意:
- 複数の出典PDFが混在する場合、列見出し・単位・備考（例: ICRP Pub.107, ICRP Pub.116, 数量告示 別表第一 等）に整合する出典候補を選んでください。
- source_value_text には、出典PDFの候補スニペット内に実際に現れる数値トークン（例: "30.1671", "9.4399E-01", "1×105", "3.17"）をそのまま記載してください（単位文字は含めず数値トークン単体を推奨）。
- anchor_text には、その出典ページ上の実際の行アンカー表記（例: P107なら "Co-60"、数量告示なら "60Co"、ICRP116エネルギー別換算表なら光子エネルギー "0.662" や "1.33"）を指定してください。
- 娘核種のデータ（例: Cs-137 の壊変で生じる Ba-137m の分岐比など）の場合、そのブロックの見出し核種（例: "Cs-137" または "Ba-137m"）を anchor_text に指定してください。"""


def _extract_json_obj(raw: str) -> dict:
    # Strip <think>...</think> blocks if model emitted any
    cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    if m:
        return json.loads(m.group(1))
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(cleaned[start : end + 1])
    raise ValueError(f"Could not parse JSON from LLM output: {cleaned[:200]}")


def _call_local_llm(
    user_prompt: str,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = 180.0,
    system_prompt: str = _SYSTEM_PROMPT,
) -> dict:
    url = base_url.rstrip("/")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    with httpx.Client(timeout=timeout) as client:
        # Try native Ollama /api/chat first (supports think: False cleanly on Qwen3/3.8)
        if not url.endswith("/v1"):
            resp = client.post(
                f"{url}/api/chat",
                json={
                    "model": model,
                    "messages": messages,
                    "think": False,
                    "stream": False,
                    "options": {"temperature": 0.0, "num_predict": 2048},
                },
            )
            if resp.status_code == 200:
                content = resp.json().get("message", {}).get("content", "")
                return _extract_json_obj(content)

        # Fallback to OpenAI-compatible /v1/chat/completions
        v1_base = url if url.endswith("/v1") else f"{url}/v1"
        resp = client.post(
            f"{v1_base}/chat/completions",
            json={
                "model": model,
                "messages": messages,
                "temperature": 0.0,
                "max_tokens": 2048,
            },
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return _extract_json_obj(content)


def _format_batch_prompt(batch: list[tuple[SheetInputCell, list[PdfCandidate]]]) -> str:
    blocks: list[str] = []
    for cell, cands in batch:
        lines = [
            f"[{cell.item_id}] シート={cell.sheet_name}!{cell.cell_ref} | 行見出し=\"{cell.row_label}\" | 列見出し=\"{cell.col_label}\" | 入力値={cell.raw_value} | 単位=\"{cell.unit}\" | 備考=\"{cell.context_note}\""
        ]
        if not cands:
            lines.append("  (候補なし)")
        for c in cands:
            doc_p = f"記載p.{c.doc_page}" if c.doc_page else ""
            lines.append(
                f"  - {c.cand_id}: {c.pdf_name} PDF_p.{c.pdf_page} ({doc_p} {c.section_hint}) [{c.match_kind}] anchor=\"{c.anchor_text}\" token=\"{c.matched_token}\" | 行抜粋: {c.line_snippet}"
            )
        blocks.append("\n".join(lines))
    return "以下の入力セル群について出典候補を照合し、JSONを返してください。\n\n" + "\n\n".join(blocks)


def deterministic_fallback_row(cell: SheetInputCell, cands: list[PdfCandidate]) -> EvidenceRow:
    """Build a best-effort EvidenceRow without LLM (used for `init-table` or fallback)."""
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
    doc_loc = " ".join(p for p in (f"p.{top.doc_page}" if top.doc_page else "", top.section_hint) if p)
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
        doc_page=doc_loc,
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
    valid: dict[str, MatchStatus] = {"OK": "OK", "WARN": "WARN", "NG": "NG", "UNRESOLVED": "UNRESOLVED"}
    st = valid.get(llm_status.upper(), "UNRESOLVED")
    if st == "UNRESOLVED" or cell.numeric_value is None:
        return st

    src_num = parse_pdf_number(source_value_text.split()[0] if source_value_text.strip() else "")
    if src_num is None:
        return st

    target = cell.numeric_value
    denom = max(abs(target), 1e-30)
    rel = abs(src_num - target) / denom
    if rel <= 1e-6:
        return "OK"
    # Check unit scale factors (%, k/milli, M/micro, G/nano)
    for mult in (0.01, 100.0, 0.001, 1000.0, 1e-6, 1e6, 1e-9, 1e9):
        if abs(src_num * mult - target) / denom <= 1e-4 or _is_plausible_rounding(src_num * mult, cell.raw_value, target):
            return "WARN"
    # Valid rounding (e.g. 5.5712 -> 5.571) -> WARN; digit transposition (73.827 -> 73.872) -> NG!
    if _is_plausible_rounding(src_num, cell.raw_value, target):
        return "WARN"
    return "NG"


def match_cells_with_local_llm(
    cell_candidates: list[tuple[SheetInputCell, list[PdfCandidate]]],
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    batch_size: int = 8,
) -> list[EvidenceRow]:
    """Match input cells against PDF candidates using local LLM (batched) + deterministic numeric guardrails."""
    rows_by_id: dict[str, EvidenceRow] = {}

    for start in range(0, len(cell_candidates), batch_size):
        batch = cell_candidates[start : start + batch_size]
        cand_lookup: dict[str, dict[str, PdfCandidate]] = {
            cell.item_id: {c.cand_id: c for c in cands} for cell, cands in batch
        }
        cell_lookup: dict[str, tuple[SheetInputCell, list[PdfCandidate]]] = {
            cell.item_id: (cell, cands) for cell, cands in batch
        }

        prompt = _format_batch_prompt(batch)
        decisions: list[dict] = []
        try:
            res = _call_local_llm(prompt, model=model, base_url=base_url)
            decisions = res.get("decisions", []) if isinstance(res, dict) else []
        except (httpx.HTTPError, ValueError, RuntimeError, OSError) as exc:
            # Fallback deterministically if local LLM is unreachable or malformed
            for cell, cands in batch:
                fb = deterministic_fallback_row(cell, cands)
                fb.notes = f"[LLMフォールバック: {exc}] {fb.notes}"
                rows_by_id[cell.item_id] = fb
            continue

        for dec in decisions:
            iid = str(dec.get("item_id") or "").strip()
            if iid not in cell_lookup:
                continue
            cell, cands = cell_lookup[iid]
            cid = str(dec.get("cand_id") or "").strip()
            chosen = cand_lookup[iid].get(cid)
            if chosen is None and cands and str(dec.get("status", "")).upper() != "UNRESOLVED":
                chosen = cands[0]

            if chosen is None:
                rows_by_id[iid] = EvidenceRow(
                    item_id=iid,
                    sheet_name=cell.sheet_name,
                    cell_ref=cell.cell_ref,
                    item_label=cell.combined_label,
                    sheet_value=cell.raw_value,
                    unit=cell.unit,
                    status="UNRESOLVED",
                    notes=str(dec.get("notes") or "該当根拠なし"),
                )
                continue

            src_val_txt = str(dec.get("source_value_text") or chosen.matched_token).strip()
            anchor_txt = str(dec.get("anchor_text") or chosen.anchor_text).strip()
            verified_status = _verify_numeric_status(cell, src_val_txt, str(dec.get("status") or "UNRESOLVED"))
            doc_loc = " ".join(
                p for p in (f"p.{chosen.doc_page}" if chosen.doc_page else "", chosen.section_hint) if p
            )

            rows_by_id[iid] = EvidenceRow(
                item_id=iid,
                sheet_name=cell.sheet_name,
                cell_ref=cell.cell_ref,
                item_label=cell.combined_label,
                sheet_value=cell.raw_value,
                unit=cell.unit,
                source_pdf=chosen.pdf_name,
                pdf_page=chosen.pdf_page,
                doc_page=doc_loc,
                anchor_text=anchor_txt,
                source_value_text=src_val_txt,
                status=verified_status,
                notes=str(dec.get("notes") or "").strip(),
            )

        # Fill any item the LLM omitted
        for cell, cands in batch:
            if cell.item_id not in rows_by_id:
                rows_by_id[cell.item_id] = deterministic_fallback_row(cell, cands)

    return [rows_by_id[cell.item_id] for cell, _ in cell_candidates]


_SUGGEST_SYSTEM_PROMPT = """あなたは技術基準・法令PDFから出典データベースを構築するアシスタントです。
ユーザーがPDF上でドラッグ指定した箇所のテキストと、その周辺行・ページ上部の見出しをもとに、レコードの各項目案をJSONオブジェクト1つのみで出力してください。

出力形式（説明文やマークダウン無しでJSONオブジェクトのみ）:
{
  "anchor_text": "正規化した行アンカー（例: Co-60, Ba-137m, 0.662）",
  "raw_anchor": "PDF上のそのままの表記（例: 60Co, 137ｍBa）",
  "quantity": "物理量・列の意味（例: 半減期, 分岐比, 下限数量, 下限濃度, 実効線量換算係数(AP)）",
  "unit": "単位（例: y, d, Bq, Bq/g, pSv·cm², ratio, 無次元なら空文字）",
  "doc_page": "書籍・告示の記載ページ（例: p.74, 54）",
  "section": "表名や別表名（例: 表A.1 核種壊変データ, 別表第一）",
  "notes": "どういう計算・条件の時にこの値を使うか、同じ核種・数値の他候補とどう区別するかの簡潔な説明"
}"""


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
) -> dict:
    """Ask local LLM to suggest metadata fields for a user-dragged PDF bbox, with safe fallback."""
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
    except (httpx.HTTPError, ValueError, RuntimeError, OSError) as exc:
        fallback["llm_error"] = str(exc)
        return fallback


_CONTEXT_SYSTEM_PROMPT = """あなたは技術計算書（Excelシート）の構造を読み解くエンジニアです。
与えられたシート全体のダンプには、チェック対象の定数セルが [#1], [#2], ... のようにマークされています。
各対象セルについて、上下左右のセル、表の見出し、セクションタイトル、数式での使われ方、隣接する単位や出典・備考欄を読み取り、以下の JSON オブジェクトのみを出力してください。

出力形式（説明文やマークダウン無しで JSON オブジェクトのみ）:
{"contexts": [
  {
    "item_id": "#1",
    "row_label": "対象を表す行・項目のラベル（例: Cs-137, Co-60 | 1.33 MeV）",
    "col_label": "物理量・パラメータ名・列見出し（例: 半減期, 分岐比, 換算係数 (AP)）",
    "unit": "単位（例: y, d, Bq, Bq/g, pSv·cm²。無次元や不明なら空文字）",
    "context_note": "出典ヒント・備考・区分（例: ICRP Pub.107, 数量告示 別表第一 等。無ければ空文字）"
  }
]}
注意:
- 結合セルや空白で省略された親見出し・核種名・エネルギー値なども、シート全体の流れから補完して row_label / col_label に含めてください。
- 指定されたすべての item_id を漏れなく返してください。"""


def extract_context_with_llm(
    sheet_dump: str,
    cells: list[SheetInputCell],
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    batch_size: int = 20,
) -> list[SheetInputCell]:
    """Use local LLM to extract row_label, col_label, unit, and context_note for each target cell."""
    if not cells or not sheet_dump.strip():
        return cells

    updated_by_id: dict[str, SheetInputCell] = {c.item_id: c for c in cells}

    for i in range(0, len(cells), batch_size):
        batch = cells[i : i + batch_size]
        target_lines = "\n".join(
            f"- {c.item_id}: {c.sheet_name}!{c.cell_ref} = {c.raw_value}"
            for c in batch
        )
        prompt = (
            f"### Excelシート全体\n{sheet_dump}\n\n"
            f"### コンテキストを抽出すべき対象セル\n{target_lines}\n\n"
            "上記の各対象セルについて、JSONのみを返してください。"
        )
        res = _call_local_llm(
            prompt,
            model=model,
            base_url=base_url,
            system_prompt=_CONTEXT_SYSTEM_PROMPT,
        )
        for item in res.get("contexts", []):
            iid = str(item.get("item_id") or "").strip()
            if iid not in updated_by_id:
                continue
            orig = updated_by_id[iid]
            updated_by_id[iid] = orig.model_copy(
                update={
                    "row_label": str(item.get("row_label") or orig.row_label).strip(),
                    "col_label": str(item.get("col_label") or orig.col_label).strip(),
                    "unit": str(item.get("unit") or orig.unit).strip(),
                    "context_note": str(item.get("context_note") or orig.context_note).strip(),
                }
            )

    return [updated_by_id[c.item_id] for c in cells]

