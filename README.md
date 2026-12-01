# markval

表計算シート（`.xlsx`）の定数入力値と出典 PDF 群を照合し、**① ラインマーカー付き計算シート PDF**、**② ラインマーカー付き出典 PDF（＋抜粋版）**、**③ 編集可能な根拠整理表（`.xlsx`）** を生成するツールです。

Pi や OpenCode などの軽量ハーネスからの **Agent Skill 実行** と、単体 **Python + OpenAI 互換 API CLI 実行** の両方に対応しています。

## 動作要件

- Python 3.12 以上（`uv` 推奨）
- LibreOffice（`soffice`：`.xlsx` からシート PDF を生成する際に使用）
- OpenAI API 互換エンドポイントおよび API キー（`MARKVAL_API_KEY` または `OPENAI_API_KEY` が必須。`MARKVAL_MODEL` / `OPENAI_MODEL` でモデル、`MARKVAL_BASE_URL` / `OPENAI_BASE_URL` でベース URL を変更可。デフォルト: `https://api.openai.com/v1`, `gpt-4o-mini`）
- Yomitoku OCR API（任意：文字が埋め込まれていない画像 PDF ページを自動 OCR する場合に使用。`MARKVAL_OCR_API_KEY` / `YOMITOKU_API_KEY` と `MARKVAL_OCR_BASE_URL` / `YOMITOKU_BASE_URL` を設定、デフォルト URL: `http://127.0.0.1:8000`、キャッシュ: `~/.cache/markval/ocr`、`--no-ocr` で無効化可）

> **注意**: 出典 PDF ファイル（`pdfs/`）、サンプル Excel（`examples/`）、文献ライブラリ JSON（`library/`）、出力物（`output/`）はリポジトリには含まれていません。照合したい出典 PDF は `pdfs/` 等に配置し、サンプル Excel が必要な場合は下記の `scripts/` を実行して生成してください。

## クイックスタート

```bash
# 0. 依存関係のインストール（出典 PDF は pdfs/ に配置してください）
uv sync

# 1. サンプル Excel の生成（単一出典 / 複数出典）
uv run python scripts/make_sample_xlsx.py
uv run python scripts/make_multisource_xlsx.py

# 2. (任意) markval studio で出典 PDF の文献ライブラリを作成・確定
uv run markval studio pdfs/*.pdf

# 3. OpenAI 互換 LLM で照合〜マーカー付き PDF 生成を一気通貫実行（API キー必須）
cp .env.example .env  # OPENAI_API_KEY を設定してください
uv run markval auto examples/sample_multisource_calc.xlsx pdfs/*.pdf -o output_multi

# 4. 3_evidence_table.xlsx を Excel で手直しした後、PDF マーカーだけ高速再生成（LLM 不使用）
uv run markval render examples/sample_multisource_calc.xlsx output_multi/3_evidence_table.xlsx pdfs/*.pdf -o output_multi
```

## 主な機能・サブコマンド

- `markval auto <xlsx> <pdfs...>`: セル抽出・コンテキスト解析・出典照合・マーカー付き PDF 生成を一括実行
- `markval match <xlsx> <pdfs...>`: OpenAI 互換 LLM で照合し `3_evidence_table.xlsx` を出力（`--api-key` または `MARKVAL_API_KEY` / `OPENAI_API_KEY` 必須）
- `markval render <xlsx> <table> [pdfs...]`: `3_evidence_table.xlsx` をもとにマーカー付き PDF・抜粋 PDF・プレビューを生成
- `markval studio [pdfs...]`: 文献ごとの JSON ライブラリ（`library/*.json`）をブラウザ UI 上で作成・編集・確定するローカル Web GUI を起動
- `markval colors <xlsx>` / `--color <色またはセル参照>`: 塗りつぶし色ごとに定数セルをグルーピング・対象絞り込み
- `markval inspect` / `candidates` / `search` / `write-table`: エージェント連携・デバッグ用の決定論的サブコマンド

## markval studio（文献ライブラリ Web GUI）

出典 PDF ごとの定数・換算係数・注記を事前にキュレーションして `library/<文献名>.json` に保存・確定できるローカル Web GUI です。確定済みレコードは `candidates` / `match` / `auto` の照合時に優先して参照されます。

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
