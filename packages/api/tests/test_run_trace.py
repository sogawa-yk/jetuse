"""AGC-02: 実行トレース → trace_step / run_summary、構成図(Mermaid)・製品カードの単体テスト。"""

import json

from fastapi.testclient import TestClient

import service.main as service_main
from jetuse_core import products, run_trace
from service.main import app

client = TestClient(app)

AUDIO = "11111111-2222-3333-4444-555555555555"
TRANSCRIPT = "66666666-7777-8888-9999-000000000000"


def _audio_run():
    """「音声を要約して」の典型: inspect → transcribe → 回答。"""
    yield {"tool_call": {"name": "inspect_file", "label": "ファイルを調べる",
                         "arguments": json.dumps({"file_id": AUDIO}), "call_id": "c1",
                         "status": "running"}}
    yield {"tool_result": {"call_id": "c1", "name": "inspect_file",
                           "preview": json.dumps({"file_id": AUDIO, "filename": "m.mp3"})}}
    yield {"tool_call": {"name": "transcribe_audio", "label": "文字起こし(OCI Speech)",
                         "arguments": json.dumps({"file_id": AUDIO}), "call_id": "c2",
                         "status": "running"}}
    yield {"tool_result": {"call_id": "c2", "name": "transcribe_audio",
                           "preview": json.dumps({"status": "completed",
                                                  "transcript_file_id": TRANSCRIPT})}}
    yield {"delta": "要約です"}
    yield {"usage": {"input_tokens": 1, "output_tokens": 2}}


def _run(events, **kw):
    tracer = run_trace.RunTracer("gpt-oss-120b", attachments=[AUDIO], **kw)
    return tracer, list(tracer.wrap(iter(events)))


def test_existing_events_pass_through_unchanged():
    original = list(_audio_run())
    _, out = _run(_audio_run())
    passthrough = [e for e in out if "trace_step" not in e and "run_summary" not in e]
    assert passthrough == original


def test_trace_steps_and_summary_for_audio_run():
    tracer, out = _run(_audio_run())
    steps = [e["trace_step"] for e in out if "trace_step" in e]
    assert [(s["phase"], s["tool"]) for s in steps] == [
        ("start", "inspect_file"), ("end", "inspect_file"),
        ("start", "transcribe_audio"), ("end", "transcribe_audio"),
    ]
    end = steps[-1]
    assert end["input_file_ids"] == [AUDIO]
    assert end["output_file_ids"] == [TRANSCRIPT]
    assert end["status"] == "ok" and end["product_ids"] == [products.SPEECH]
    summary = out[-1]["run_summary"]
    assert summary is not None and summary["run_id"] == tracer.run_id
    # 完了条件(specs/21 §7 AGC-02): 図に出る製品は Speech と GenAI だけ
    # (Object Storage は添付の保存先として図に描くが、製品カードは呼んだ製品だけ)
    assert summary["products"] == [products.GENAI, products.SPEECH]
    assert [c["id"] for c in summary["cards"]] == [products.GENAI, products.SPEECH]


def test_mermaid_shows_only_used_products():
    _, out = _run(_audio_run())
    mm = out[-1]["run_summary"]["mermaid"]
    assert mm.startswith("flowchart LR")
    assert "OCI Speech" in mm and "OCI Generative AI" in mm
    for unused in ("Autonomous", "Vector Store", "Code Interpreter", "Web"):
        assert unused not in mm
    assert '2. 文字起こし(OCI Speech)' in mm
    # 添付は Object Storage から Speech へ渡る
    assert f"{products.OBJECT_STORAGE} -.->|\"file\"| {products.SPEECH}" in mm


def test_file_handoff_edge_between_products():
    events = [
        {"tool_call": {"name": "transcribe_audio", "label": "文字起こし",
                       "arguments": json.dumps({"file_id": AUDIO}), "call_id": "a",
                       "status": "running"}},
        {"tool_result": {"call_id": "a", "name": "transcribe_audio",
                         "preview": json.dumps({"transcript_file_id": TRANSCRIPT})}},
        {"tool_call": {"name": "query_database", "label": "DB",
                       "arguments": json.dumps({"question": TRANSCRIPT}), "call_id": "b",
                       "status": "running"}},
        {"tool_result": {"call_id": "b", "name": "query_database", "preview": "{}"}},
    ]
    _, out = _run(events)
    mm = out[-1]["run_summary"]["mermaid"]
    assert f'{products.SPEECH} -.->|"file"| {products.AUTONOMOUS_DB}' in mm


def test_pending_approval_suppresses_summary():
    events = [{"tool_call": {"name": "web_search", "label": "Web検索", "arguments": "{}",
                             "call_id": "c1", "status": "pending_approval"}}]
    _, out = _run(events)
    assert not any("run_summary" in e for e in out)
    assert not any("trace_step" in e for e in out)


def test_builtin_call_closed_when_answer_starts():
    events = [
        {"tool_call": {"name": "code_interpreter", "label": "コード実行",
                       "builtin": True, "status": "running"}},
        {"delta": "結果は 42"},
    ]
    _, out = _run(events)
    ends = [e["trace_step"] for e in out if "trace_step" in e and e["trace_step"]["phase"] == "end"]
    assert ends and ends[0]["tool"] == "code_interpreter" and ends[0]["status"] == "ok"
    assert products.CODE_INTERPRETER in out[-1]["run_summary"]["products"]


def test_unknown_tools_map_to_external_and_errors_are_marked():
    events = [
        {"tool_call": {"name": "my_crm", "label": "CRM", "arguments": "{}", "call_id": "x",
                       "status": "running"}},
        {"tool_result": {"call_id": "x", "name": "my_crm",
                         "preview": json.dumps({"error": "boom"})}},
    ]
    _, out = _run(events)
    end = [e["trace_step"] for e in out if "trace_step" in e][-1]
    assert end["product_ids"] == [products.EXTERNAL] and end["status"] == "error"


def test_running_transcription_is_status_running():
    events = [
        {"tool_call": {"name": "transcribe_audio", "label": "文字起こし", "arguments": "{}",
                       "call_id": "x", "status": "running"}},
        {"tool_result": {"call_id": "x", "name": "transcribe_audio",
                         "preview": json.dumps({"status": "running", "job_id": "j"})}},
    ]
    _, out = _run(events)
    assert [e["trace_step"] for e in out if "trace_step" in e][-1]["status"] == "running"


def test_rag_search_on_adb_backend_is_autonomous_db():
    events = [
        {"tool_call": {"name": "rag_search", "label": "文書検索", "arguments": "{}",
                       "call_id": "r", "status": "running"}},
        {"tool_result": {"call_id": "r", "name": "rag_search", "preview": "{}"}},
    ]
    _, out = _run(events, rag_backend="adb")
    assert out[-1]["run_summary"]["products"] == [products.GENAI, products.AUTONOMOUS_DB]


def test_mermaid_escapes_labels():
    st = run_trace.Step(step=1, tool="t", label='a"<b>', product_ids=[products.WEB],
                        call_id=None, input_file_ids=[], started=0.0, started_at=0.0)
    mm = run_trace.build_mermaid([st], 'm"x', [])
    assert '"<' not in mm and 'a\'‹b›' in mm


def test_catalog_has_fixed_texts_for_every_mapped_product():
    ids = {p["id"] for p in products.catalog()}
    for tool, pids in products.TOOL_PRODUCTS.items():
        assert set(pids) <= ids, tool
    for p in products.catalog():
        assert p["label"] and p["one_liner"]
    speech = next(p for p in products.catalog() if p["id"] == products.SPEECH)
    assert speech["tools"] == ["transcribe_audio"]


def test_capabilities_route_includes_products():
    res = client.get("/api/capabilities")
    assert res.status_code == 200
    assert {p["id"] for p in res.json()["products"]} >= {products.GENAI, products.SPEECH}


def test_chat_route_emits_summary_and_persists(monkeypatch):
    def fake_agent(model_key, messages, temperature=None, **kw):
        yield from _audio_run()

    saved = {}
    monkeypatch.setattr(service_main, "stream_agent", fake_agent)
    monkeypatch.setattr(run_trace, "save",
                        lambda owner, cid, tracer: saved.update(steps=len(tracer.steps)))
    res = client.post("/api/chat/stream", json={
        "model": "gpt-oss-120b", "agent": True, "auto_tools": True,
        "messages": [{"role": "user", "content": "要約して"}],
    })
    assert res.status_code == 200
    frames = [json.loads(line[6:]) for line in res.text.splitlines()
              if line.startswith("data: {")]
    assert any("trace_step" in f for f in frames)
    summary = next(f["run_summary"] for f in frames if "run_summary" in f)
    assert summary["products"] == [products.GENAI, products.SPEECH]
    assert saved == {"steps": 2}


def test_plain_chat_has_no_trace(monkeypatch):
    def fake_chat(*a, **kw):
        yield {"delta": "hi"}

    monkeypatch.setattr(service_main, "stream_chat", fake_chat)
    res = client.post("/api/chat/stream", json={
        "model": "gpt-oss-120b", "messages": [{"role": "user", "content": "hi"}],
    })
    assert res.status_code == 200
    assert "run_summary" not in res.text and "trace_step" not in res.text
