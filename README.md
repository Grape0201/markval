# markval

表計算シート（`.xlsx`）の定数入力値と出典 PDF 群を照合し、**① ラインマーカー付き計算シート PDF**、**② ラインマーカー付き出典 PDF（＋抜粋版）**、**③ 編集可能な根拠整理表（`.xlsx`）** を生成するツールです。

Pi や OpenCode などの軽量ハーネスからの **Agent Skill 実行** と、単体 **Python + OpenAI 互換 API CLI 実行** の両方に対応しています。

## 動作要件

- Python 3.12 以上（`uv` 推奨）
- LibreOffice（`soffice`：`.xlsx` からシート PDF を生成する際に使用）
- OpenAI API 互換エンドポイント（`MARKVAL_MODEL` / `OPENAI_MODEL` でモデル、`MARKVAL_BASE_URL` / `OPENAI_BASE_URL` でベース URL を変更可。デフォルト: `https://api.openai.com/v1`, `gpt-4o-mini`。OpenAI 公式等では `MARKVAL_API_KEY` / `OPENAI_API_KEY` が必須、ローカルエンドポイントでは省略時に `"EMPTY"` を使用）
- System One エンドポイント（`/v1/systemone`：`MARKVAL_SYSTEMONE_BASE_URL` でベース URL、`MARKVAL_SYSTEMONE_MODEL` でモデル、LiteLLM Proxy 等の認証が必要な場合は `MARKVAL_SYSTEMONE_API_KEY` で Bearer トークンを指定可。デフォルト: `http://localhost:11434`, `kev:latest`。接続失敗時は決定論的フォールバック／全行保持へ安全にフォールバック）
- Yomitoku OCR API（任意：文字が埋め込まれていない画像 PDF ページを自動 OCR する場合に使用。`MARKVAL_OCR_API_KEY` / `YOMITOKU_API_KEY` と `MARKVAL_OCR_BASE_URL` / `YOMITOKU_BASE_URL` を設定、デフォルト URL: `http://127.0.0.1:8000`、キャッシュ: `~/.cache/markval/ocr`、`--no-ocr` で無効化可）

> **注意**: 出典 PDF ファイル（`pdfs/`）、サンプル Excel（`examples/`）、出力物（`output/`）はリポジトリには含まれていません。照合したい出典 PDF は `pdfs/` 等に配置し、サンプル Excel が必要な場合は下記の `scripts/` を実行して生成してください。文献ライブラリ JSON と PDF 本体のコピー、OCR キャッシュは `~/.cache/markval/`（`MARKVAL_CACHE_DIR` / `--cache-dir` で変更可）に保存されます。

## AI・モデルの使い分け（住み分け）

`markval` ではタスクの性質に応じて **OpenAI 互換 LLM**（自由生成・構造解釈）、**System One**（選択問題・確率判定）、**Yomitoku OCR**（画像からの文字抽出）を使い分けています。

### モデル／API ごとの役割

| 種別 | エンドポイント / 実装 | 設定（環境変数・オプション） | 担当する処理 |
| --- | --- | --- | --- |
| **OpenAI 互換 LLM** | `/v1/chat/completions`<br>([`local_llm.py`](src/markval/local_llm.py)) | `MARKVAL_MODEL` / `OPENAI_MODEL`<br>`MARKVAL_BASE_URL` / `OPENAI_BASE_URL`<br>`MARKVAL_API_KEY` / `OPENAI_API_KEY`<br>(`--model`, `--base-url`, `--api-key`) | **自由記述の JSON 生成・意味解釈**<br>① Excel シート全体のテキストダンプから対象セルの `row_label` / `col_label` / `unit` / `context_note` を抽出（`extract_context_with_llm`）<br>② `studio` でドラッグ選択した PDF 領域から項目メタデータ（アンカー・物理量・単位・ページ・節・備考）を提案（`suggest_curated_record_with_llm`） |
| **System One 意思決定モデル** | `/v1/systemone`<br>([`systemone.py`](src/markval/systemone.py)) | `MARKVAL_SYSTEMONE_MODEL`<br>`MARKVAL_SYSTEMONE_BASE_URL`<br>`MARKVAL_SYSTEMONE_API_KEY`<br>(`--systemone-model`, `--systemone-base-url`, `--systemone-api-key`) | **離散選択（`choice`）＋確率スコアによる高速・並列判定**<br>① Excel セルと PDF 候補（`C1..Ck` / `none`）の多肢選択照合と確率に基づく `OK` / `WARN` / `UNRESOLVED` 判定（`SystemOneMatcher`：`p >= 0.8` で `OK`、`0.5 <= p < 0.8` で `WARN`）<br>② 文献ライブラリ作成・整理時のノイズ行（ページ番号・年号・見出し等）の `keep` / `drop` 二値フィルタリング（`SystemOneFilter`：`P(keep) >= threshold` を保持） |
| **Yomitoku OCR** | `/studio/v1/document/analyze`<br>([`yomitoku_ocr.py`](src/markval/yomitoku_ocr.py)) | `MARKVAL_OCR_BASE_URL` / `YOMITOKU_BASE_URL`<br>`MARKVAL_OCR_API_KEY` / `YOMITOKU_API_KEY`<br>`MARKVAL_OCR_DPI`, `MARKVAL_OCR_CACHE_DIR` | **画像 PDF ページの文字・座標抽出**<br>埋め込みテキストを持たない PDF ページのみ PNG 化して OCR を実行（`--no-ocr` で無効化可） |

### サブコマンド別の利用内訳

| サブコマンド | OpenAI 互換 LLM | System One | Yomitoku OCR |
| --- | --- | --- | --- |
| `markval auto` / `match` | 必須（セル文脈抽出） | 必須（候補の多肢選択照合・エラー時は決定論的フォールバック） | 任意（画像 PDF ページのみ） |
| `markval build-library` | 不使用 | 必須（文献ドラフトのノイズ行除去） | 任意（画像 PDF ページのみ） |
| `markval studio` | 任意（領域ドラッグ時の項目提案・失敗時は決定論的フォールバック） | 任意（`MARKVAL_SYSTEMONE_MODEL` または `--systemone-model` 指定時のみ初回ドラフト／再構築でノイズ除去） | 任意（画像 PDF ページのみ） |
| `colors` / `inspect` | 不使用 | 不使用 | 不使用 |
| `candidates` / `search` / `write-table` / `render` | 不使用 | 不使用 | 任意（画像 PDF ページのみ） |

## クイックスタート

```bash
# 0. 依存関係のインストール（出典 PDF は pdfs/ に配置してください）
uv sync

# 1. サンプル Excel の生成（単一出典 / 複数出典）
uv run python scripts/make_sample_xlsx.py
uv run python scripts/make_multisource_xlsx.py

# 2. (任意) markval studio で出典 PDF の文献ライブラリを作成・確定
uv run markval studio pdfs/*.pdf

# 3. OpenAI 互換 LLM（文脈抽出）+ System One（候補照合）でマーカー付き PDF 生成までを一気通貫実行
cp .env.example .env  # 必要に応じて OPENAI_API_KEY / MARKVAL_SYSTEMONE_* 等を設定してください
uv run markval auto examples/sample_multisource_calc.xlsx pdfs/*.pdf -o output_multi

# 4. 3_evidence_table.xlsx を Excel で手直しした後、PDF マーカーだけ高速再生成（LLM 不使用）
uv run markval render examples/sample_multisource_calc.xlsx output_multi/3_evidence_table.xlsx pdfs/*.pdf -o output_multi
```

## 主な機能・サブコマンド

- `markval auto <xlsx> [pdfs...]`: セル抽出・LLM 文脈解析・未キャッシュ PDF のライブラリ自動構築/保存・System One 候補照合・マーカー付き PDF 生成を一括実行（`pdfs` 省略時はキャッシュ済み PDF を参照）
- `markval match <xlsx> [pdfs...]`: OpenAI 互換 LLM でシート文脈を抽出し、未キャッシュ PDF をキャッシュ保存しつつ System One で照合して `3_evidence_table.xlsx` を出力
- `markval build-library [pdfs...]`: System One でノイズ行を除去しながら文献 JSON ライブラリと PDF 本体をキャッシュ（`~/.cache/markval/docs/<文献名>_<sha8>/`）へ構築・整理
- `markval render <xlsx> <table> [pdfs...]`: `3_evidence_table.xlsx` をもとにマーカー付き PDF・抜粋 PDF・プレビューを生成（`pdfs` 省略時は作業ディレクトリおよびキャッシュから自動解決）
- `markval studio [pdfs...]`: 文献ごとの JSON ライブラリをブラウザ UI 上で作成・編集・確定するローカル Web GUI を起動（OpenAI 互換 LLM による項目自動提案／任意で System One によるドラフトノイズ除去に対応。`pdfs` 省略時はキャッシュ済み PDF またはカレントの `*.pdf` を使用）
- `markval colors <xlsx>` / `--color <色またはセル参照>`: 塗りつぶし色ごとの定数セル確認と対象 1 色の指定（複数色が存在する場合のみ対話選択）
- `markval inspect` / `candidates` / `search` / `write-table`: エージェント連携・デバッグ用の決定論的サブコマンド

## キャッシュ構成と `markval studio`（文献ライブラリ Web GUI）

出典 PDF 本体コピーと文献ごとのライブラリ JSON は、`~/.cache/markval`（`MARKVAL_CACHE_DIR` または `--cache-dir` で変更可）配下に統合管理されます。

```text
~/.cache/markval/
├── docs/
│   └── <文献名>_<sha8>/
│       ├── <文献名>.pdf      # 出典 PDF 本体のキャッシュコピー
│       └── library.json      # 抽出・キュレーション済みライブラリ JSON
└── ocr/
    └── <sha256>_p<page>_dpi<dpi>.json
```

確定済みレコード（`verified`）は `candidates` / `match` / `auto` の照合時に優先して参照され、`auto` / `match` 実行時に未キャッシュの PDF に対してはドラフト抽出＋System One ノイズ除去結果を自動保存します（既存の手編集・確定済みレコードは上書きされません）。

```bash
# 文献ライブラリ編集用の Web GUI を起動（デフォルト: http://127.0.0.1:8765）
uv run markval studio pdfs/*.pdf
```

- PDF ページをブラウザ上でプレビューし、ドラッグで選択した領域（BBox）から数値・テキストを抽出できます。
- 選択領域とその周辺行をローカル LLM（または決定論的フォールバック）に渡し、アンカー・物理量・単位・ページ番号・セクションなどの項目候補を自動提案します。
- 人手で確認・注記（`notes`）を追記して「確定済み（`verified`）」として保存できます。

## 開発・チェック

各ソースファイルの役割と構成については [docs/architecture.md](docs/architecture.md) を参照してください。

テストは `tmp_path` 上でダミー PDF を生成して実行するため、外部の出典 PDF なしで実行できます。

```bash
uv run ruff check .
uv run ty check
uv run pytest
```
