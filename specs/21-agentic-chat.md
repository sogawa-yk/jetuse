# specs/21: AGC — チャット一本の汎用エージェント（OCI AI 製品の組み合わせデモ）

> 状態: ドラフト（人間レビュー待ち）。日付: 2026-12-01。
> 判断の根拠: [ADR-0033](../docs/decisions/ADR-0033-agentic-chat-single-path.md)。
> 系統: **Internal 固有**（`internal-dev` 起点。2026-12-01 施主決定）。main / public-dev には入れない。

要求を一文で表すと:

> 利用者は**チャット画面だけ**から、自然言語とファイル（動画・音声・PDF・画像・CSV・Excel・SQL など）で
> やりたいことを指示する。エージェントが必要な OCI の AI 製品を選んで呼び出し、タスクを完了する。
> 実行ごとに「**どの製品をどの順でどう使ったか**」を、アーキテクチャ図と製品解説として返す。

目的は、OCI の AI 製品を組み合わせると何ができるかを、触って体感してもらうこと。
とくに **Oracle Database に入っているデータを、DB から出さずにそのまま AI で使える**ことを強みとして見せる。

## 0. 全体像

```
利用者（チャット: 指示文 + 添付 / マイク入力）
   │  添付 → Object Storage（file_id を払い出す）
   ▼
JetUse API（Container Instance）
   ├─ エージェントループ  chat.stream_agent（唯一の実行経路）
   │     └─ オーケストレーター LLM（OCI Generative AI・Responses API）が使う製品を選ぶ
   ├─ ツールレジストリ    tools.TOOLS（1 ツール = 1 製品の 1 機能・file_id で連結）
   └─ 実行トレース        run_traces → 構成図（Mermaid）＋ 製品カード
   │
   ▼
OCI: Speech / Generative AI（LLM・視覚 LLM・Code Interpreter・Vector Store）/
     Document Understanding / Language / Autonomous Database（Select AI・AI Vector Search・VPD）/
     Object Storage
```

**決定済み（2026-12-01 施主）**: 動画分析は GenAI の視覚 LLM（既定 `gemini-2.5-pro`、ADR-0032 と同じ）を使い、
vLLM は使わない。internal-dev のビルダー（specs/19）は廃止。マイク入力はチャット欄に統合する。

## 1. チャットへのファイル添付（AGC-01）

- `POST /api/files`（multipart）→ Object Storage `agent-files/{owner_key}/{file_id}` に保存し、
  `{file_id, filename, media_type, bytes}` を返す。大きい動画は既存の PAR 直アップロード
  （`video.create_video_upload_url` の方式）を流用する。
- 台帳は ADB の `AGENT_FILES`（migration は Internal 帯 `5xx_`）。所有者分離は既存の流儀どおり
  `WHERE owner_sub = :o`。他人の file_id は「存在しない」扱い。
- チャット要求（`ChatRequest`）に `attachments: [file_id]` を足す。エージェントには
  ファイル名・種類・サイズ・file_id の**一覧だけ**を入力に添える（中身は渡さない。中身はツールで読む）。
- ツールが作った中間ファイル（文字起こし全文・抽出表など）も同じ台帳に `origin=tool` で載せ、
  次のツールへ file_id で渡せるようにする。
- 保持期間: 既定 7 日で自動削除（実データを入れる利用者がいる前提。値は設定で変える）。
  保持期間はチャット上で利用者に明示する。
- AGC-01 の実装で決めたこと（2026-12-01）:
  - 置き場は `AGENT_FILES_BUCKET`、未設定なら `SPEECH_BUCKET` の `agent-files/{owner の sha1}/{file_id}/` 配下。
    文字起こしは同じバケットの実体を Speech に読ませるので、既定で同居させる（IAM を増やさない）。
  - 添付時に一度だけ中身を読み、尺・行数・列・シート・頁数を台帳の `meta` に入れる。`inspect_file` は台帳を引くだけ。
  - エージェントはステートレスなので、クライアントは**会話中の添付をすべて**毎ターン `attachments` で送り直す。
    一覧は最後の user 発話の直前に system として差し込む。
  - 期限切れの掃除は `POST /api/files` のついでに少しずつ行う（専用のジョブは置かない）。
  - 受ける形式は拡張子の許可リスト（音声・動画・PDF・画像・CSV/TSV/TXT/MD/JSON/SQL・xlsx）。上限 100MB。
    PAR 直アップロードは大きい動画を扱う AGC-05 で足す。

## 2. ツール一覧（AGC-02 ほか）

粒度は「**1 ツール = 1 製品の 1 機能**」。「音声を要約する」のような大きいツールは作らず、
文字起こし（OCI Speech）と要約（LLM）をエージェントに組み合わせさせる。製品の組み合わせが見えることが目的のため。
要約・分類・文章生成はツールにせず、オーケストレーター LLM 自身の仕事とする（トレース上は「GenAI」の 1 手として記録）。

| ツール | やること | 呼ぶ OCI 製品 | 流用する既存コード | 同期/非同期 |
|---|---|---|---|---|
| `inspect_file` | 添付の種類・長さ・ページ数・シート/列 | Object Storage | `video_frames`（ffprobe）・`extract_scan`・`extract_xlsx` | 同期 |
| `transcribe_audio` | 音声・動画の文字起こし（話者分離） | OCI Speech（Whisper） | `minutes.create_job` / `_sync_status` | 非同期 |
| `analyze_video` | 区間分割 → 各区間を視覚 LLM で記述 → 要約 | GenAI 視覚 LLM | `video_frames` / `video_analyze` | 非同期 |
| `describe_image` | 画像の説明・質問応答 | GenAI 視覚 LLM | `docunderstand`（vlm 経路） | 同期 |
| `extract_document` | PDF・画像の OCR・表抽出 | Document Understanding（日本語表は VLM） | `docunderstand` / `extract_scan` | 同期 |
| `translate_text` | 翻訳 | OCI Language（または GenAI） | `translate` | 同期 |
| `synthesize_speech` | 読み上げ音声の生成 | OCI Speech TTS | `tts` | 同期 |
| `load_table` | 添付（CSV / Excel / SQL スクリプト）を DB 表にする | Autonomous Database | `datasets`（ENH-01） | 同期 |
| `ask_database` | 自然言語で DB に質問（SQL と結果を返す） | Select AI / SQL Search | `nl2sql`（現 `query_database`）・`datasets` | 同期 |
| `search_documents` / `ingest_documents` | 文書の取り込みと引用つき検索 | GenAI Vector Store または ADB AI Vector Search | `rag` / `rag_adb` | 同期 |
| `search_video_scenes` | 分析済み映像から場面を検索 | ADB AI Vector Search + GenAI Embedding | `video_search` | 同期 |
| `run_python` | 集計・グラフ | GenAI Code Interpreter | `chat` の `code_interpreter` | 同期 |
| `web_search` / `web_fetch` | Web 調査 | （OCI 外・既存の自前実装） | `tools` | 同期 |

- ツール一覧は能力カタログ（§4）から生成し、**配備先で使えない製品のツールは LLM に見せない**
  （例: 大阪では TTS が使えない — CLAUDE.md 確定事実）。
- いずれも破壊的操作を持たないので、既定は `requires_approval=False`。
- 既存の `http_tools` / `mcp_servers` は拡張口としてそのまま残す。
- AGC-05 の一部（2026-12-01）: `extract_document`（Document Understanding。`engine=vlm` で視覚 LLM）・`describe_image`（視覚 LLM）・
  `translate_text`（OCI Language。使えない配備では LLM に切り替える）を足した。ツールは結果の `product_ids` で**実際に使った製品**を返し、
  構成図はそれを優先する（切り替えた翻訳の図に OCI Language を載せない）。全文は中間ファイル（origin=tool）に残し、
  `GET /api/files/{id}/content` で利用者が持ち帰れる。`analyze_video` は大きい動画の直アップロードと合わせて後続で足す。

### 2.1 非同期ツールの待ち方

文字起こし・映像分析は数分かかる。API Gateway の readTimeout は最大 300 秒（CLAUDE.md）。

- ツール内でジョブを投げ、完了まで待つ間は SSE に `trace_step`（`status=running`・経過秒）と keepalive を流す。
- AGC-01 の暫定: `transcribe_audio` は `AGENT_TRANSCRIBE_WAIT_SECONDS`（既定 200 秒）まで待ち、
  超えたら `status=running` と `job_id` を返す。モデルは同じ file_id と job_id で呼び直して続きを取る。
  job_id は出力先がそのファイルの置き場であることを照合してから読む（他人のジョブを読ませない）。
- 240 秒を超えそうなら「実行中」でターンを閉じ（`run_pending` イベント）、ジョブ完了後に
  利用者の操作なしで続きを再開する。再開の方式（クライアントのポーリング / サーバ側の続行）は
  **AGC-06 で実測してから決める**（未決事項 §8）。

## 3. Oracle Database の強みを見せる機能（AGC-04）

「データを DB から出さずに、その場で AI に使わせる」を軸にする。最初に作るのは ①②④（施主決定）。

| 案 | チャットでの見せ方 | 機能 | 検証状況 |
|---|---|---|---|
| ① ファイルをその場で DB 表にして質問 | CSV / Excel を投げて「支店別の売上推移は？」 | `load_table` → `ask_database`（Select AI showsql / narrate） | 実機確認済み（ENH-01・CSV） |
| ② 業務 DB に自然言語で質問 | 生成 SQL と結果を並べる。集計・グラフは `run_python` へ | Select AI / SQL Search / Select AI Agent | 実機確認済み |
| ③ 業務データと文書を 1 SQL で横断 | 「売上上位 10 社の契約書から解約条項を探して」 | AI Vector Search と業務表の JOIN | **未実証**（能力カタログで unverified）。実機検証後に追加 |
| ④ 聞く人で答えが変わる AI | 利用者を切り替えて同じ質問 → 見える行だけで回答 | VPD（DBMS_RLS） | データセット表で実機確認済み（SP2-02）。ベクタ検索への適用は未実証 |

④はツールではなく「利用者を切り替えて同じ質問をする」デモ操作として用意する。

AGC-03 の実装で決めたこと（2026-12-01）:

- `load_table` は既存のデータセット投入（`datasets.create_dataset`）だけを通す。表の作成・VPD・読取専用ユーザーへの GRANT・
  Select AI プロファイルの再構築は検証済みの経路のまま。Excel はシートごとに 1 表（見出し行とデータ行のあるシートだけ）。
- **SQL スクリプトは DB で実行しない。** `jetuse_core/sql_script.py` が CREATE TABLE と INSERT（リテラルの VALUES だけ）を字句で読み、
  列名・型・行に直してから CSV と同じ経路で投入する。それ以外の文・式・関数呼び出しは拒否して文番号つきの理由を返す。
  表コメント（COMMENT ON TABLE）は表の表示名にする。列コメントは今は取り込まず、読み捨てたことを結果に返す（後続でデータセット側に列コメントを足す）。
- `ask_database` は Select AI（showsql）で SQL を作り、読取専用ユーザーで実行する。`target=my_data` は利用者のデータセット
  （VPD の owner コンテキストつき）、`sample` は共有の SH。省略時は取り込んだ表があれば my_data。
- DB 系ツールは読取専用ユーザーのパスワード（`ADB_QUERY_PASSWORD`）がある配備だけで載せる。`ask_database` は添付が無くても載せる。
- 図とカードでは `load_table` が Autonomous Database、`ask_database` が Select AI と Autonomous Database になる。
- ④（利用者で答えが変わる）は、データセット表の VPD による利用者分離をそのまま使う（別の利用者には取り込んだ表の行が見えない）。

### 3.1 自社サンプルデータの持ち込み形式

| 形式 | 取り込み方 | 段階 |
|---|---|---|
| CSV / TSV | 既存 `datasets.py`。文字コード（Shift_JIS 含む）と日付書式を推定 | 先行 |
| Excel（.xlsx） | シートごとに 1 表（`extract_xlsx` を流用） | 先行 |
| SQL スクリプト | 構文を解析し **CREATE TABLE / INSERT / COMMENT ON だけ**を実行。それ以外の文は拒否して理由を返す | 先行 |
| Data Pump（.dmp） | Object Storage 経由で DBMS_DATAPUMP により専用スキーマへ | 次（実機未検証） |
| JSON / Parquet | JSON コレクション表 / DBMS_CLOUD 外部表 | 後（実機未検証） |

- 表と列のコメントも取り込む（Select AI はコメントを手がかりに SQL を作るため、デモの見せ所にもなる）。
- 取り込み先は利用者ごとに分離（VPD 付きの表。既存 `vpd.py` の方式）。保持期間は §1 と同じ。
- 本番 DB への直接接続（接続文字列の入力）は扱わない（資格情報を預かることになるため）。

## 4. 製品カタログ（AGC-03）

`capabilities.py` を拡張し、製品ごとに次を持つ。`GET /api/capabilities` に載せる。

```
{ id, label, one_liner, strengths[], doc_url, icon, demo_limits, regions_available, tools[] }
```

- 解説文は**人が書いた固定文**。LLM に製品説明を作文させない（誤った製品知識を見せないため）。
  素材は `docs/architecture/usecases/*.drawio`・`docs/tips.md`・`docs/comparison/`。
- 未実証の能力は書かない（既存 `RAG_BACKEND_CAPABILITIES` の `unverified` 方針を踏襲）。

## 5. 実行トレースと、構成図・製品カード（AGC-03）

**図とカードはトレースから決定的に組み立てる。** LLM に図を描かせない（使っていない製品が図に載るのを構造で防ぐ）。

1. 記録: `stream_agent` の `_run_tool_calls` の前後で、ツール 1 回につき 1 行を `RUN_TRACES`（ADB・Internal 帯 migration）に書く。
   `{run_id, conversation_id, step, tool, product_ids[], input_file_ids[], output_file_ids[], started_at, duration_ms, status, summary}`。
   オーケストレーター LLM の応答も `tool=llm`・`product_ids=[genai]` として 1 行に数える。
2. 図: ノード = 利用者 / JetUse / 使った製品、エッジ = 呼び出し順と file_id の受け渡し
   （ある手の `output_file_ids` が次の手の `input_file_ids` に現れたら線を引く）。Mermaid 文字列に変換し、ブラウザで描画する。
3. カード: 使った製品ごとに「カタログの固定文 + 今回の役割（LLM が 1〜2 文）+ 実測の処理時間」。
4. SSE: 既存イベント（`delta` / `tool_call` / `tool_result` / `citations` / `usage` / `notice` / `error`）は**変えない**。
   追加は `trace_step`（各ツールの開始・終了。画面で図が育つ）と `run_summary`（最後に 1 回・図の定義とカード）。
5. AGC-02 の実装で決めたこと（2026-12-01）:
   - トレースは `run_trace.RunTracer` が `stream_agent` の既存イベントを**横から観測して**作る（`stream_agent` は変えない）。
   - 製品カタログとツール→製品の対応は `jetuse_core/products.py`。`GET /api/capabilities` の `products` キーで返す。
     `inspect_file` は台帳を引くだけなので製品を持たない（図に製品ノードを足さない）。登録外のツール・MCP は「外部ツール」。
   - 承認待ちで閉じたターンは `run_summary` を出さない（続きは次の要求のため）。ツールを使ったターンだけ `RUN_TRACES`（migration 501）に残す。
   - カードの「今回の役割」は当面トレースから決定的に作る（「〇〇を N 回呼びました」）。LLM に 1〜2 文を書かせるのは後続で足す。
   - 図は Mermaid（チャットの既存 Mermaid 描画を流用）。OCI 公式図形に寄せるかは実画面を見て決める（§8 のまま）。

## 6. 画面

- 残す: チャット画面、設定・管理画面（モデル選択・ツールの有効化）。
- チャット欄に追加: 添付ボタン（ドラッグ&ドロップ可）、マイクボタン（`stt_realtime` の中継で文字起こしした文を指示として送る）、
  回答の下の「今回使った製品」パネル（構成図 + カード）。
- 廃止（AGC-08 でナビから外し、別 PR で削除）: 議事録・OCR・映像・映像検索・DB チャット・RAG・リアルタイム・音声チャット・
  ユースケース・エージェントビルダーの各ページ（デモビルダーと生成デモ一覧は AGC-00 で削除済み）。

## 7. タスク分割（段階）

| ID | 内容 | 完了条件（実機・dev コンパートメント） |
|---|---|---|
| AGC-00 | 本仕様と ADR-0033 の承認 | 人間レビュー |
| AGC-01 | 添付 API・台帳・`inspect_file`・`transcribe_audio` | 「音声を投げて要約して」が通る |
| AGC-02 | トレース記録・SSE `trace_step` / `run_summary`・製品カタログ・図とカード | 上の実行で図に Speech と GenAI だけが出る |
| AGC-03 | `load_table`（CSV / Excel / SQL）・`ask_database`・VPD デモ | 「CSV を投げて質問」で図に ADB と Select AI が出る。別利用者で行が絞られる |
| AGC-04 | ③ 業務表 JOIN ベクタ検索の実機検証 | `docs/verification/` にレポート。結果次第でツール追加 |
| AGC-05 | `analyze_video`・`extract_document`・`describe_image`・`translate_text` | 10 分程度の動画で要約が返る |
| AGC-06 | 非同期ツールの 300 秒対策の実測と方式決定 | 比較を `docs/comparison/` に残す |
| AGC-07 | マイク入力の統合・`synthesize_speech` | マイクで話した指示が実行される |
| AGC-08 | 残りツール・画面と実行経路（Select AI Agent / Hosted）の整理（ビルダーのアプリコードと生成 CI の infra は AGC-00 で撤去済み。残るは Vault の破棄のみ） | ナビがチャットと設定だけ。削除前にタグ |

各タスクのチケットは承認後に `tasks/AGC-xx.md`（docs/plan.md §16 の書式）で起票する。

## 8. 未決事項

- 非同期ツールの再開方式（§2.1）。AGC-06 の実測で決める。
- オーケストレーター LLM の既定モデル。大阪の Responses 対応モデル（gpt-oss-120b 等）で 13 ツールから正しく選べるかは未計測。AGC-01 で測る。
- 構成図の描画を Mermaid にするか、OCI 公式図形に寄せた自前 SVG テンプレートにするか。AGC-02 で見た目を確認して決める。
- Data Pump 取り込みの所要時間とサイズ上限（実機未検証）。
