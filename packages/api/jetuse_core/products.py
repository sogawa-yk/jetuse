"""製品カタログ(AGC-02・specs/21 §4)。構成図のノードと製品カードの固定文の正本。

**解説文は人が書いた固定文**で、LLM に製品説明を作文させない(誤った製品知識を見せないため)。
**実機で確かめていない能力は書かない**(`capabilities.RAG_BACKEND_CAPABILITIES` の方針と同じ)。
`regions_available` は「このリポジトリで実機確認したリージョン」であり、
提供リージョンの全量ではない。

ツール → 製品の対応(`TOOL_PRODUCTS`)もここに置く。図に載る製品は**実際に呼んだツール**からしか
決まらない(LLM の自己申告では決めない)。
"""

from typing import Any

GENAI = "genai"
SPEECH = "speech"
OBJECT_STORAGE = "object_storage"
AUTONOMOUS_DB = "autonomous_db"
SELECT_AI = "select_ai"
DOCUMENT_UNDERSTANDING = "document_understanding"
LANGUAGE = "language"
CODE_INTERPRETER = "genai_code_interpreter"
VECTOR_STORE = "genai_vector_store"
WEB = "web"
EXTERNAL = "external"

PRODUCTS: dict[str, dict[str, Any]] = {
    GENAI: {
        "id": GENAI,
        "label": "OCI Generative AI",
        "oci": True,
        "icon": "genai",
        "one_liner": "指示を読み、どの製品をどの順で使うかを決めて、最後に回答を書く LLM。",
        "strengths": [
            "OpenAI 互換の Responses API でツール呼び出しのループを組める",
            "大阪リージョンで gpt-oss・Gemini・Command A などをオンデマンドで使える",
        ],
        "doc_url": "https://docs.oracle.com/en-us/iaas/Content/generative-ai/home.htm",
        "demo_limits": (
            "このデモはステートレスに履歴を再送する。1 ターンのツール呼び出し回数に上限がある"
        ),
        "regions_available": ["ap-osaka-1"],
    },
    SPEECH: {
        "id": SPEECH,
        "label": "OCI Speech",
        "oci": True,
        "icon": "speech",
        "one_liner": "音声・動画の音声を文字に起こす。話者を分けた発言単位で返す。",
        "strengths": [
            "Whisper モデルで日本語の文字起こしができる",
            "話者分離(誰がいつ話したか)を同じジョブで得られる",
            "Object Storage 上のファイルをそのまま入力にでき、結果も Object Storage に出る",
        ],
        "doc_url": "https://docs.oracle.com/en-us/iaas/Content/speech/home.htm",
        "demo_limits": "バッチ文字起こしは数分かかる。添付は 100MB まで",
        "regions_available": ["ap-osaka-1"],
    },
    OBJECT_STORAGE: {
        "id": OBJECT_STORAGE,
        "label": "OCI Object Storage",
        "oci": True,
        "icon": "storage",
        "one_liner": "添付ファイルと、製品どうしで受け渡す中間ファイルの置き場。",
        "strengths": [
            "AI サービスの入出力先として直接指定できる(ファイルをアプリで中継しない)",
        ],
        "doc_url": "https://docs.oracle.com/en-us/iaas/Content/Object/home.htm",
        "demo_limits": "このデモの添付は 7 日で自動削除する",
        "regions_available": ["ap-osaka-1"],
    },
    AUTONOMOUS_DB: {
        "id": AUTONOMOUS_DB,
        "label": "Oracle Autonomous Database",
        "oci": True,
        "icon": "database",
        "one_liner": "業務データを置いたまま、自然言語の質問を SQL にして答える。",
        "strengths": [
            "データを DB の外へ出さずに AI の回答に使える",
            "CSV・Excel をその場で表にし、すぐ質問の対象にできる",
            "VPD(行レベルのアクセス制御)で、利用者ごとに見える行を DB 側で絞る",
        ],
        "doc_url": "https://docs.oracle.com/en-us/iaas/autonomous-database-serverless/doc/autonomous-intro-adb.html",
        "demo_limits": "読み取り専用ユーザーで SELECT だけを実行する",
        "regions_available": ["ap-osaka-1"],
    },
    SELECT_AI: {
        "id": SELECT_AI,
        "label": "Select AI",
        "oci": True,
        "icon": "database",
        "one_liner": (
            "Autonomous Database の機能。自然言語の質問から、表の定義をもとに SQL を作る。"
        ),
        "strengths": [
            "DB の中で LLM を呼び出して SQL を作る(表の定義をアプリで LLM に渡さなくてよい)",
            "OCI Generative AI のモデルをリソースプリンシパルで呼べる",
        ],
        "doc_url": "https://docs.oracle.com/en-us/iaas/autonomous-database-serverless/doc/sql-generation-ai-autonomous.html",
        "demo_limits": "作った SQL は SELECT だけを読取専用ユーザーで実行する",
        "regions_available": ["ap-osaka-1"],
    },
    DOCUMENT_UNDERSTANDING: {
        "id": DOCUMENT_UNDERSTANDING,
        "label": "OCI Document Understanding",
        "oci": True,
        "icon": "document",
        "one_liner": "PDF や画像から文字・表・キーと値を読み取る。",
        "strengths": [
            "学習済みモデルで OCR と表抽出ができ、モデルの用意が要らない",
            "日本語の文字を読める(日本語の表は視覚 LLM のほうが崩れにくい — 実機比較)",
        ],
        "doc_url": "https://docs.oracle.com/en-us/iaas/Content/document-understanding/using/home.htm",
        "demo_limits": (
            "1 回の同期呼び出しは 5 ページまで。超える PDF は分割して並列に読む(100 ページまで)"
        ),
        "regions_available": ["ap-osaka-1"],
    },
    LANGUAGE: {
        "id": LANGUAGE,
        "label": "OCI Language",
        "oci": True,
        "icon": "translate",
        "one_liner": "文章を翻訳する。",
        "strengths": ["学習済みの翻訳モデルを API で呼ぶだけで使える"],
        "doc_url": "https://docs.oracle.com/en-us/iaas/language/using/home.htm",
        "demo_limits": "1 回 4000 文字まで。使えない配備では LLM 翻訳に切り替え、図にもそう出す",
        "regions_available": [],
    },
    CODE_INTERPRETER: {
        "id": CODE_INTERPRETER,
        "label": "OCI Generative AI Code Interpreter",
        "oci": True,
        "icon": "code",
        "one_liner": "Python を OCI 側のサンドボックスで実行し、計算や集計をする。",
        "strengths": ["アプリ側に実行環境を持たずに計算結果を回答に使える"],
        "doc_url": "https://docs.oracle.com/en-us/iaas/Content/generative-ai/home.htm",
        "demo_limits": "",
        "regions_available": ["ap-osaka-1"],
    },
    VECTOR_STORE: {
        "id": VECTOR_STORE,
        "label": "OCI Generative AI Vector Store",
        "oci": True,
        "icon": "search",
        "one_liner": "アップロードした文書から、質問に関係する箇所を探す。",
        "strengths": ["文書の分割・埋め込み・検索をマネージドで任せられる"],
        "doc_url": "https://docs.oracle.com/en-us/iaas/Content/generative-ai/home.htm",
        "demo_limits": "出典はファイル単位",
        "regions_available": ["ap-osaka-1"],
    },
    WEB: {
        "id": WEB,
        "label": "Web",
        "oci": False,
        "icon": "link",
        "one_liner": "インターネット上のページを検索・取得する(OCI の製品ではない)。",
        "strengths": [],
        "doc_url": "",
        "demo_limits": "",
        "regions_available": [],
    },
    EXTERNAL: {
        "id": EXTERNAL,
        "label": "外部ツール",
        "oci": False,
        "icon": "link",
        "one_liner": "利用者が登録した外部 API・MCP サーバー(OCI の製品ではない)。",
        "strengths": [],
        "doc_url": "",
        "demo_limits": "",
        "regions_available": [],
    },
}

# ツール名 → 呼ぶ製品。**空 = JetUse 内部の処理**(図に製品ノードを足さない)。
# inspect_file は添付時に作った台帳を引くだけで製品を呼ばない。
TOOL_PRODUCTS: dict[str, list[str]] = {
    "inspect_file": [],
    "transcribe_audio": [SPEECH],
    "query_database": [AUTONOMOUS_DB],
    "load_table": [AUTONOMOUS_DB],
    "ask_database": [SELECT_AI, AUTONOMOUS_DB],
    "code_interpreter": [CODE_INTERPRETER],
    "rag_search": [VECTOR_STORE],
    "web_search": [WEB],
    "web_fetch": [WEB],
    "get_current_time": [],
    "extract_document": [DOCUMENT_UNDERSTANDING],
    "describe_image": [GENAI],
    "translate_text": [LANGUAGE],
}


def products_for_tool(tool: str) -> list[str]:
    """知らないツール(外部HTTPツール・MCP)は「外部ツール」に寄せる。黙って落とさない。"""
    return list(TOOL_PRODUCTS.get(tool, [EXTERNAL]))


def catalog() -> list[dict[str, Any]]:
    """`GET /api/capabilities` の `products`。ツール一覧を逆引きで添える。"""
    out = []
    for pid, p in PRODUCTS.items():
        tools = sorted(t for t, ps in TOOL_PRODUCTS.items() if pid in ps)
        out.append({**p, "tools": tools})
    return out
