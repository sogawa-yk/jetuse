"""文書・画像・翻訳のエージェントツール(AGC-05 の一部・specs/21 §2)。

- `extract_document`: PDF・画像の OCR と表抽出(OCI Document Understanding。日本語の表は視覚 LLM)
- `describe_image`  : 画像の説明・質問応答(OCI Generative AI の視覚 LLM)
- `translate_text`  : 翻訳(OCI Language。使えない配備では LLM に切り替える)

既存モジュール(`docunderstand` / `translate`)の OCI 呼び出しをそのまま使う。
**実際に使った製品を結果の `product_ids` で返す**(翻訳の LLM 切り替えのように、
ツール名だけでは製品が決まらないため)。構成図はこの値を優先する(`run_trace`)。
"""

import base64
import json
import logging
from typing import Any

from . import agent_files, products
from .tools import ToolDef, ToolError

logger = logging.getLogger("jetuse.agent_media_tools")

EXTRACT_DOCUMENT = "extract_document"
DESCRIBE_IMAGE = "describe_image"
TRANSLATE_TEXT = "translate_text"

MAX_TEXT_CHARS = 20_000
MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
DOC_EXTS = IMAGE_EXTS | {".pdf"}
TEXT_EXTS = {".txt", ".md", ".csv", ".tsv", ".json", ".sql"}
TRANSLATE_LANGS = ("ja", "en", "zh", "ko", "es", "fr", "de")


def _file(owner: str, file_id: str, exts: set[str], what: str) -> dict[str, Any]:
    rec = agent_files.get_file(owner, file_id)
    if rec is None:
        raise ToolError(f"ファイルが見つかりません: {file_id}")
    if agent_files.ext_of(rec["filename"]) not in exts:
        raise ToolError(f"{what}にできない形式です: {rec['filename']}")
    return rec


def _save_text(owner: str, rec: dict[str, Any], suffix: str, text: str,
               product: str) -> str:
    stem = rec["filename"].rsplit(".", 1)[0]
    out = agent_files.save_file(
        owner, f"{stem}-{suffix}.txt", text.encode("utf-8"),
        origin="tool", parent_id=rec["file_id"], media_type="text/plain",
        meta={"lines": text.count("\n") + 1, "product": product},
    )
    return out["file_id"]


# --- extract_document ----------------------------------------------------------


def extract_document(owner: str, args: dict) -> str:
    from . import docunderstand

    rec = _file(owner, args["file_id"], DOC_EXTS, "文字の読み取り")
    engine = args.get("engine") or "document_understanding"
    content = agent_files.read_bytes(rec)
    try:
        if engine == "vlm":
            res = docunderstand.ocr_vlm(content, tables=True)
            used = [products.GENAI]
        elif engine == "document_understanding":
            res = docunderstand.ocr(content, language=args.get("language") or "JPN")
            used = [products.DOCUMENT_UNDERSTANDING]
        else:
            raise ToolError("engine は document_understanding か vlm です")
    except docunderstand.OcrError as e:
        raise ToolError(f"文字を読み取れません: {e}") from e
    text = res.get("text") or ""
    text_file_id = _save_text(owner, rec, "text", text, used[0])
    tables = [{"rows": t.get("rows", [])[:30]} for t in (res.get("tables") or [])[:10]]
    return json.dumps({
        "product_ids": used,
        "text_file_id": text_file_id,
        "page_count": res.get("page_count"),
        "mean_confidence": res.get("mean_confidence"),
        "text": text[:MAX_TEXT_CHARS],
        "truncated": len(text) > MAX_TEXT_CHARS,
        "tables": tables,
    }, ensure_ascii=False)


# --- describe_image --------------------------------------------------------------


def describe_image(owner: str, args: dict) -> str:
    from .docunderstand import DEFAULT_VLM_MODEL, _img_mime
    from .genai import make_inference_client

    rec = _file(owner, args["file_id"], IMAGE_EXTS, "画像の説明")
    content = agent_files.read_bytes(rec)
    if len(content) > MAX_IMAGE_BYTES:
        raise ToolError("画像が大きすぎます(上限 10MB)")
    question = args.get("question") or "この画像に写っているものを日本語で詳しく説明してください。"
    b64 = base64.b64encode(content).decode()
    r = make_inference_client().chat.completions.create(
        model=DEFAULT_VLM_MODEL,
        messages=[{"role": "user", "content": [
            {"type": "text", "text": question},
            {"type": "image_url", "image_url": {"url": f"data:{_img_mime(content)};base64,{b64}"}},
        ]}],
        temperature=0.2, max_tokens=2048,
    )
    return json.dumps({
        "product_ids": [products.GENAI],
        "model": DEFAULT_VLM_MODEL,
        "answer": (r.choices[0].message.content or "").strip(),
    }, ensure_ascii=False)


# --- translate_text --------------------------------------------------------------


def translate_text(owner: str, args: dict) -> str:
    from . import translate

    target = args["target_language"]
    if target not in TRANSLATE_LANGS:
        raise ToolError(f"target_language は {'/'.join(TRANSLATE_LANGS)} のどれかです")
    text = args.get("text") or ""
    rec = None
    if args.get("file_id"):
        rec = _file(owner, args["file_id"], TEXT_EXTS, "翻訳")
        text = agent_files.read_bytes(rec).decode("utf-8-sig", errors="replace")
    text = text.strip()
    if not text:
        raise ToolError("翻訳する text か file_id が要ります")
    source = args.get("source_language") or None
    # OCI Language を先に試し、使えない配備(IAM 未付与など)だけ LLM に切り替える。
    # 切り替えたことは product_ids と engine で返す(図に使っていない製品を載せない)
    try:
        translated = translate._via_oci_language(text, target, source)
        used, engine = [products.LANGUAGE], "oci_language"
    except Exception as e:  # noqa: BLE001
        logger.warning("oci language translation failed (%s); using llm", e)
        translated = translate._via_llm(text, target)
        used, engine = [products.GENAI], "llm"
    out: dict[str, Any] = {
        "product_ids": used,
        "engine": engine,
        "target_language": target,
        "translated": translated[:MAX_TEXT_CHARS],
        "truncated": len(translated) > MAX_TEXT_CHARS or len(text) > 4000,
    }
    if rec is not None:
        out["translated_file_id"] = _save_text(owner, rec, target, translated, used[0])
    return json.dumps(out, ensure_ascii=False)


# --- レジストリ -------------------------------------------------------------------

_FILE_ID = {"type": "string", "description": "添付または前のツールが返した file_id"}


def media_tools(owner: str, *, with_files: bool) -> list[ToolDef]:
    """ファイルを読むツールは添付があるときだけ。翻訳は文字列だけでも使えるので常に載せる。"""
    from .settings import get_settings

    if not get_settings().compartment_ocid:
        return []
    tools: list[ToolDef] = []
    if with_files and agent_files.available():
        tools += [
            ToolDef(
                name=EXTRACT_DOCUMENT,
                label="文字と表の読み取り(Document Understanding)",
                description=(
                    "PDF・画像から文字と表を読み取る(OCI Document Understanding)。"
                    "全文は text_file_id として保存する。日本語の表が崩れるときは engine=vlm"
                    "(視覚 LLM)を使う"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "file_id": _FILE_ID,
                        "engine": {"type": "string",
                                   "description": "document_understanding(既定)または vlm"},
                        "language": {"type": "string",
                                     "description": "文書の言語(JPN / ENG など。既定 JPN)"},
                    },
                    "required": ["file_id"],
                },
                handler=lambda a: extract_document(owner, a),
                requires_approval=False,
            ),
            ToolDef(
                name=DESCRIBE_IMAGE,
                label="画像の説明(視覚 LLM)",
                description="画像に写っているものを説明する。question で画像についての質問もできる",
                parameters={
                    "type": "object",
                    "properties": {
                        "file_id": _FILE_ID,
                        "question": {"type": "string", "description": "画像についての質問(任意)"},
                    },
                    "required": ["file_id"],
                },
                handler=lambda a: describe_image(owner, a),
                requires_approval=False,
            ),
        ]
    tools.append(ToolDef(
        name=TRANSLATE_TEXT,
        label="翻訳(OCI Language)",
        description=(
            "文章を翻訳する(OCI Language)。text に文章を渡すか、file_id でテキストファイル"
            "(文字起こし・読み取り結果など)を渡す"
        ),
        parameters={
            "type": "object",
            "properties": {
                "target_language": {"type": "string",
                                    "description": "訳す先の言語(ja/en/zh/ko/es/fr/de)"},
                "text": {"type": "string", "description": "翻訳する文章"},
                "file_id": {"type": "string", "description": "翻訳するテキストファイルの file_id"},
                "source_language": {"type": "string", "description": "元の言語(既定 ja)"},
            },
            "required": ["target_language"],
        },
        handler=lambda a: translate_text(owner, a),
        requires_approval=False,
    ))
    return tools
