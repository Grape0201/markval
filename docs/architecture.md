# ソースコード構成と各ファイルの役割

`src/markval/` 配下の各ソースファイルの責務と依存関係をまとめます。

## 全体データフロー

```mermaid
flowchart LR
    CLI["cli.py<br/>(Typer CLI)"] --> SI["sheet_inspector.py<br/>(.xlsx 抽出・ダンプ)"]
    CLI --> PS["pdf_search.py<br/>(PDF 索引・逆引き)"]
    CLI --> LIB["library.py<br/>(文献 JSON ライブラリ)"]
    CLI --> LLM["local_llm.py<br/>(ローカル LLM 文脈抽出)"]
    CLI --> S1["systemone.py<br/>(System One フィルタ・照合)"]
    CLI --> ET["excel_table.py<br/>(根拠整理表 I/O)"]
    CLI --> HL["highlighter.py<br/>(マーカー PDF 生成)"]
    CLI --> SS["studio_server.py<br/>(FastAPI Web GUI)"]

    SS --> UI["studio_ui.html<br/>(フロントエンド UI)"]
    SS --> LIB
    SS --> PS
    SS --> LLM

    HL --> PS
    LIB --> PS
    LIB --> S1
    PS --> OCR["yomitoku_ocr.py<br/>(Yomitoku OCR フォールバック)"]
    HL --> OCR
    SS --> OCR

    SI & PS & LIB & LLM & S1 & ET & HL & SS --> MD["models.py<br/>(Pydantic モデル)"]
    SI & PS & LIB & LLM & SS --> TU["text_utils.py<br/>(正規化・数値/アンカー解析)"]
```

## 各ソースファイルの役割

| ファイル | 役割 | 主な公開要素・利用ライブラリ |
| --- | --- | --- |
| [`__init__.py`](../src/markval/__init__.py) | パッケージのメタ情報（バージョン定義）。 | `__version__` |
| [`models.py`](../src/markval/models.py) | ドメイン全体のデータモデルと共通ヘルパー。セル情報、PDF候補、根拠整理表の行、文献ライブラリ JSON のスキーマを定義する。 | `SheetInputCell`, `ColorGroup`, `PdfCandidate`, `EvidenceRow`, `CuratedRecord`, `SourceLibraryDoc`, `parse_match_status`, `format_doc_location`, `dedupe_candidates` (`pydantic`) |
| [`text_utils.py`](../src/markval/text_utils.py) | PDF・Excel 間で共有する純粋なテキスト正規化、数値パース（指数・`×10`・全角ダッシュ対応）、単位スケール比較、汎用アンカー抽出。外部 I/O を持たない。 | `normalize_text`, `normalize_compact`, `parse_pdf_number`, `parse_cell_float`, `match_numeric_with_scales`, `extract_anchors_from_label` |
| [`sheet_inspector.py`](../src/markval/sheet_inspector.py) | `.xlsx` から数式以外の定数数値セルを抽出し、塗りつぶし色（RGB / Indexed / Theme+Tint）ごとにグルーピング・単一色での絞り込みを行う。また、LLM が文脈を読み取るためのシート全体テキストダンプを生成する。 | `group_dataonly_cells_by_color`, `inspect_workbook`, `dump_workbook_context` (`openpyxl`) |
| [`pdf_search.py`](../src/markval/pdf_search.py) | PyMuPDF で出典 PDF の単語座標を行単位にクラスタリングし、インメモリ索引を構築する（テキストのないページは `yomitoku_ocr.py` へフォールバック）。行アンカー推定・ドラフト行抽出のほか、生 PDF と文献 JSON ライブラリ（`SourceLibraryDoc`）を単一スコアリング基準で横断する統合候補検索、および描画時のフォールバック BBox 特定（`locate_evidence_rect`）を担う。 | `extract_page_lines`, `detect_line_anchor`, `PdfCorpusIndex`, `locate_evidence_rect` (`pymupdf`) |
| [`yomitoku_ocr.py`](../src/markval/yomitoku_ocr.py) | Yomitoku 解析 API（`/studio/v1/document/analyze`）クライアント。文字のない PDF ページを PNG 化して OCR 結果を取得し、PDF ポイント座標への変換およびメモリ・ディスクキャッシュ（`~/.cache/markval/ocr`）を担う。 | `YomitokuOcrClient`, `OcrWordBox`, `page_has_visual_content` (`httpx`, `pymupdf`, `pydantic`) |
| [`library.py`](../src/markval/library.py) | 文献単位キャッシュフォルダ（`~/.cache/markval/docs/<文献名>_<sha8>/`）への PDF 本体コピーと `library.json` 永続化、ドラフト生成、`SystemOneFilter` によるノイズ行除去、および自動キャッシュ同期を担う。 | `cache_source_pdf`, `build_library_draft`, `filter_library_doc`, `ensure_cached_libraries`, `load_library_doc`, `save_library_doc`, `load_all_libraries`, `list_cached_pdfs` |
| [`local_llm.py`](../src/markval/local_llm.py) | `openai` SDK を用いた OpenAI 互換 API クライアント（API キー必須）。シート文脈抽出、Studio 用メタデータ提案、LLM/System One 不使用時の決定論的フォールバックを提供する。 | `extract_context_with_llm`, `suggest_curated_record_with_llm`, `deterministic_fallback_row`, `resolve_api_key` (`openai`) |
| [`systemone.py`](../src/markval/systemone.py) | `/v1/systemone` 意思決定モデルクライアント。文献ライブラリ構築時のノイズ行フィルタリング、および抽出された PDF 候補と入力セルの多肢選択マッチング（返却される一致度確率をそのままステータス判定に利用）を担う。 | `SystemOneFilter`, `SystemOneMatcher`, `match_cells_with_systemone` (`httpx`) |
| [`excel_table.py`](../src/markval/excel_table.py) | 人手で確認・編集可能な根拠整理表（`3_evidence_table.xlsx`）の書き出し（書式・色分け・フィルタ設定）と再読み込みを行う。 | `write_evidence_table`, `read_evidence_table` (`openpyxl`) |
| [`highlighter.py`](../src/markval/highlighter.py) | 成果物 PDF 群を生成する。計算シート `.xlsx` は LibreOffice（`soffice`）と一意 RGB カラープローブ法でセル座標を特定し、シート PDF・出典 PDF・抜粋 PDF へハイライト注釈と `#ID` バッジ、およびクロッププレビュー PNG を出力する。 | `render_marked_sheet_pdf`, `render_marked_source_pdfs`, `render_all_deliverables`, `RenderSummary` (`openpyxl`, `pymupdf`, `soffice`) |
| [`studio_server.py`](../src/markval/studio_server.py) | `markval studio` のローカル Web バックエンド。登録 PDF の一覧・ページ PNG レンダリング・ドラッグ領域テキスト抽出・LLM 項目提案・JSON ライブラリ保存 API を提供する。 | `StudioState`, `create_studio_app`, `run_studio_server` (`fastapi`, `uvicorn`, `pymupdf`) |
| [`studio_ui.html`](../src/markval/studio_ui.html) | `markval studio` の単一ファイルフロントエンド UI（HTML / CSS / Vanilla JS）。PDF ページ表示、ドラッグによる BBox 指定、レコード編集・確定（`verified`）操作を行う。 | `studio_server.py` の `/api/*` エンドポイントと通信 |
| [`cli.py`](../src/markval/cli.py) | `markval` コマンドのエントリポイント。`colors` / `inspect` / `candidates` / `search` / `write-table` / `match` / `render` / `auto` / `studio` の各サブコマンドを束ねる。 | `app`, `main` (`typer`) |
