"""AGC-05(一部): extract_document・describe_image・translate_text の単体テスト。"""

import json

import pytest

from jetuse_core import agent_files, docunderstand, products, run_trace, translate
from jetuse_core import agent_media_tools as amt
from jetuse_core.settings import get_settings
from jetuse_core.tools import ToolError

FID = "11111111-2222-3333-4444-555555555555"
OUT = "66666666-7777-8888-9999-000000000000"


def _rec(filename):
    return {"file_id": FID, "filename": filename, "media_type": "x", "bytes": 1,
            "object_name": f"agent-files/x/{FID}/data", "origin": "user", "parent_id": None,
            "meta": {}, "created_at": "", "expires_at": ""}


@pytest.fixture
def saved(monkeypatch):
    got = []

    def fake_save(owner, filename, content, **kw):
        got.append({"filename": filename, "content": content.decode(), **kw})
        return {"file_id": OUT}

    monkeypatch.setattr(agent_files, "save_file", fake_save)
    return got


def test_extract_document_du_saves_text(monkeypatch, saved):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec("請求書.pdf"))
    monkeypatch.setattr(agent_files, "read_bytes", lambda r: b"%PDF")
    monkeypatch.setattr(docunderstand, "ocr", lambda c, language="JPN": {
        "text": "合計 1,000円", "page_count": 1, "mean_confidence": 0.98,
        "tables": [{"rows": [["品目", "金額"]]}],
    })
    out = json.loads(amt.extract_document("u", {"file_id": FID}))
    assert out["product_ids"] == [products.DOCUMENT_UNDERSTANDING]
    assert out["text_file_id"] == OUT and out["tables"][0]["rows"][0] == ["品目", "金額"]
    assert saved[0]["filename"] == "請求書-text.txt" and saved[0]["origin"] == "tool"


def test_extract_document_vlm_reports_genai(monkeypatch, saved):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec("a.png"))
    monkeypatch.setattr(agent_files, "read_bytes", lambda r: b"png")
    monkeypatch.setattr(docunderstand, "ocr_vlm", lambda c, tables=True: {"text": "x"})
    out = json.loads(amt.extract_document("u", {"file_id": FID, "engine": "vlm"}))
    assert out["product_ids"] == [products.GENAI]


def test_extract_document_rejects_audio(monkeypatch):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec("a.mp3"))
    with pytest.raises(ToolError):
        amt.extract_document("u", {"file_id": FID})


def test_translate_prefers_oci_language(monkeypatch):
    monkeypatch.setattr(translate, "_via_oci_language", lambda t, tgt, src: "Hello")
    out = json.loads(amt.translate_text("u", {"target_language": "en", "text": "こんにちは"}))
    assert out["product_ids"] == [products.LANGUAGE] and out["translated"] == "Hello"


def test_translate_falls_back_to_llm_and_says_so(monkeypatch):
    def boom(*a):
        raise RuntimeError("NotAuthorizedOrNotFound")

    monkeypatch.setattr(translate, "_via_oci_language", boom)
    monkeypatch.setattr(translate, "_via_llm", lambda t, tgt: "Hello")
    out = json.loads(amt.translate_text("u", {"target_language": "en", "text": "こんにちは"}))
    assert out["product_ids"] == [products.GENAI] and out["engine"] == "llm"


def test_translate_file_saves_result(monkeypatch, saved):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec("m-transcript.txt"))
    monkeypatch.setattr(agent_files, "read_bytes", lambda r: "こんにちは".encode())
    monkeypatch.setattr(translate, "_via_oci_language", lambda t, tgt, src: "Hello")
    out = json.loads(amt.translate_text("u", {"target_language": "en", "file_id": FID}))
    assert out["translated_file_id"] == OUT and saved[0]["filename"] == "m-transcript-en.txt"


def test_translate_validates_input():
    with pytest.raises(ToolError):
        amt.translate_text("u", {"target_language": "xx", "text": "a"})
    with pytest.raises(ToolError):
        amt.translate_text("u", {"target_language": "en"})


def test_describe_image_rejects_non_images(monkeypatch):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec("a.pdf"))
    with pytest.raises(ToolError):
        amt.describe_image("u", {"file_id": FID})


def test_media_tools_registration(monkeypatch):
    monkeypatch.setenv("COMPARTMENT_OCID", "ocid1.compartment.oc1..test")
    monkeypatch.setenv("SPEECH_BUCKET", "b")
    get_settings.cache_clear()
    try:
        assert [t.name for t in amt.media_tools("u", with_files=False)] == [amt.TRANSLATE_TEXT]
        assert [t.name for t in amt.media_tools("u", with_files=True)] == [
            amt.EXTRACT_DOCUMENT, amt.DESCRIBE_IMAGE, amt.TRANSLATE_TEXT]
    finally:
        get_settings.cache_clear()


def test_trace_uses_products_reported_by_tool():
    """翻訳が LLM に切り替わったら、図には OCI Language ではなく GenAI だけが出る。"""
    events = [
        {"tool_call": {"name": "translate_text", "label": "翻訳", "arguments": "{}",
                       "call_id": "t", "status": "running"}},
        {"tool_result": {"call_id": "t", "name": "translate_text",
                         "preview": json.dumps({"product_ids": ["genai"], "engine": "llm",
                                                "translated": "x" * 600})[:500]}},
    ]
    tracer = run_trace.RunTracer("m")
    out = list(tracer.wrap(iter(events)))
    assert out[-1]["run_summary"]["products"] == [products.GENAI]
    assert "OCI Language" not in out[-1]["run_summary"]["mermaid"]
