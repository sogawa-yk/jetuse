"""AGC-01: チャット添付(台帳・添付ツール・チャット経路)の単体テスト。

OCI と ADB には触れない。台帳・Object Storage・Speech は関数単位で差し替える。
"""

import io
import json

import pytest
from fastapi.testclient import TestClient

import service.main as service_main
from jetuse_core import agent_file_tools as aft
from jetuse_core import agent_files
from jetuse_core.settings import get_settings
from jetuse_core.tools import ToolError
from service.main import app

client = TestClient(app)

FID = "11111111-2222-3333-4444-555555555555"
FID2 = "66666666-7777-8888-9999-000000000000"


@pytest.fixture
def files_on(monkeypatch):
    monkeypatch.setenv("SPEECH_BUCKET", "speech-b")
    monkeypatch.setenv("COMPARTMENT_OCID", "ocid1.compartment.oc1..test")
    monkeypatch.setenv("AGENT_TRANSCRIBE_WAIT_SECONDS", "30")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def files_off(monkeypatch):
    monkeypatch.setenv("SPEECH_BUCKET", "")
    monkeypatch.setenv("AGENT_FILES_BUCKET", "")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _rec(fid=FID, filename="meeting.mp3", media_type="audio/mpeg", **kw):
    return {
        "file_id": fid, "filename": filename, "media_type": media_type, "bytes": 10,
        "object_name": f"agent-files/abc/{fid}/data.mp3", "origin": "user",
        "parent_id": None, "meta": {}, "created_at": "2026-12-01T00:00:00Z",
        "expires_at": "2026-12-08T00:00:00Z", **kw,
    }


# --- 台帳まわりの純粋関数 ------------------------------------------------------


def test_media_type_whitelist():
    assert agent_files.media_type_for("a.MP3") == "audio/mpeg"
    assert agent_files.media_type_for("b.xlsx").endswith("spreadsheetml.sheet")
    with pytest.raises(agent_files.UnsupportedFileError):
        agent_files.media_type_for("evil.exe")
    with pytest.raises(agent_files.UnsupportedFileError):
        agent_files.media_type_for("noext")


def test_object_name_hides_owner_and_groups_by_file():
    name = agent_files.object_name("user@example.com", FID, ".mp3")
    assert "user@example.com" not in name
    assert name.startswith("agent-files/") and name.endswith(f"/{FID}/data.mp3")
    assert agent_files.object_dir(name) == name.rsplit("/", 1)[0] + "/"


def test_is_file_id_rejects_non_uuid():
    assert agent_files.is_file_id(FID)
    assert not agent_files.is_file_id("../etc/passwd")
    assert not agent_files.is_file_id("")


def test_describe_csv_columns_and_rows():
    meta = agent_files.describe("s.csv", "店舗,売上\n東京,100\n大阪,80\n".encode())
    assert meta["columns"] == ["店舗", "売上"]
    assert meta["rows"] == 2
    assert "東京" in meta["preview"]


def test_describe_xlsx_sheets():
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "売上"
    ws.append(["月", "金額"])
    ws.append(["1月", 10])
    buf = io.BytesIO()
    wb.save(buf)
    meta = agent_files.describe("s.xlsx", buf.getvalue())
    assert meta["sheets"][0]["name"] == "売上"
    assert meta["sheets"][0]["columns"] == ["月", "金額"]


def test_describe_never_raises_on_broken_file():
    meta = agent_files.describe("broken.xlsx", b"not a zip")
    assert "describe_error" in meta


def test_parse_duration_ms():
    stderr = "Input #0, mp3, from 'x':\n  Duration: 00:01:02.50, start: 0.0, bitrate: 128 kb/s\n"
    assert agent_files.parse_duration_ms(stderr) == 62_500
    assert agent_files.parse_duration_ms("no duration here") is None


def test_attachment_note_lists_ids_not_content():
    note = agent_files.attachment_note([_rec()])
    assert FID in note and "meeting.mp3" in note and "inspect_file" in note


# --- ツール --------------------------------------------------------------------


def test_file_tools_hidden_when_unconfigured(files_off):
    assert aft.file_tools("u1") == []


def test_file_tools_registered(files_on):
    names = [t.name for t in aft.file_tools("u1")]
    assert names == [aft.INSPECT_FILE, aft.TRANSCRIBE_AUDIO]
    assert all(not t.requires_approval for t in aft.file_tools("u1"))


def test_inspect_file_is_owner_scoped(files_on, monkeypatch):
    seen = {}

    def fake_get(owner, fid):
        seen["owner"] = owner
        return _rec() if (owner, fid) == ("u1", FID) else None

    monkeypatch.setattr(agent_files, "get_file", fake_get)
    out = json.loads(aft.inspect_file("u1", {"file_id": FID}))
    assert out["filename"] == "meeting.mp3" and out["transcribable"] is True
    assert "object_name" not in out
    with pytest.raises(ToolError):
        aft.inspect_file("u2", {"file_id": FID})


def test_transcribe_completes_and_saves_transcript(files_on, monkeypatch):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec())
    monkeypatch.setattr(aft, "_create_job", lambda rec, lang: "job-1")
    states = iter(["ACCEPTED", "IN_PROGRESS", "SUCCEEDED"])
    monkeypatch.setattr(aft, "_job_state", lambda rec, job: next(states))
    monkeypatch.setattr(aft, "_sleep", lambda s: None)
    monkeypatch.setattr(aft, "_fetch_utterances", lambda rec: (
        [{"speaker": 0, "start": 0.0, "end": 1.0, "text": "こんにちは"},
         {"speaker": 1, "start": 65.0, "end": 66.0, "text": "はい"}], 2,
    ))
    saved = {}

    def fake_save(owner, filename, content, **kw):
        saved.update(owner=owner, filename=filename, content=content, **kw)
        return _rec(fid=FID2, filename=filename, origin="tool")

    monkeypatch.setattr(agent_files, "save_file", fake_save)
    out = json.loads(aft.transcribe_audio("u1", {"file_id": FID}))
    assert out["status"] == "completed"
    assert out["transcript_file_id"] == FID2
    assert out["speaker_count"] == 2
    assert "[01:05] 話者2: はい" in out["transcript"]
    assert saved["origin"] == "tool" and saved["parent_id"] == FID
    assert saved["filename"] == "meeting-transcript.txt"


def test_transcribe_returns_job_id_when_wait_exceeded(files_on, monkeypatch):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec())
    monkeypatch.setattr(aft, "_create_job", lambda rec, lang: "job-1")
    monkeypatch.setattr(aft, "_job_state", lambda rec, job: "IN_PROGRESS")
    clock = iter([0.0, 10.0, 40.0])
    monkeypatch.setattr(aft, "_monotonic", lambda: next(clock))
    monkeypatch.setattr(aft, "_sleep", lambda s: None)
    out = json.loads(aft.transcribe_audio("u1", {"file_id": FID}))
    assert out == {**out, "status": "running", "job_id": "job-1"}


def test_transcribe_resumes_with_job_id_without_new_job(files_on, monkeypatch):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec())

    def no_create(rec, lang):
        raise AssertionError("must not create a new job")

    monkeypatch.setattr(aft, "_create_job", no_create)
    monkeypatch.setattr(aft, "_job_state", lambda rec, job: "FAILED")
    out = json.loads(aft.transcribe_audio("u1", {"file_id": FID, "job_id": "job-9"}))
    assert out["status"] == "failed" and out["job_id"] == "job-9"


def test_job_state_rejects_foreign_job(files_on, monkeypatch):
    class Job:
        lifecycle_state = "SUCCEEDED"
        output_location = type("L", (), {"prefix": "agent-files/other/xyz/speech"})()

    class Client:
        def get_transcription_job(self, job_id):
            return type("R", (), {"data": Job()})()

    monkeypatch.setattr(aft, "_speech_client", lambda: Client())
    with pytest.raises(ToolError):
        aft._job_state(_rec(), "job-x")


def test_transcribe_rejects_non_audio(files_on, monkeypatch):
    monkeypatch.setattr(
        agent_files, "get_file", lambda o, f: _rec(filename="a.csv", media_type="text/csv")
    )
    with pytest.raises(ToolError):
        aft.transcribe_audio("u1", {"file_id": FID})


def test_transcribe_rejects_bad_language(files_on, monkeypatch):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec())
    with pytest.raises(ToolError):
        aft.transcribe_audio("u1", {"file_id": FID, "language": "ja; DROP"})


# --- ルート --------------------------------------------------------------------


def test_upload_unavailable_is_503(files_off):
    res = client.post("/api/files", files={"file": ("a.mp3", b"x", "audio/mpeg")})
    assert res.status_code == 503


def test_upload_rejects_unknown_type(files_on):
    res = client.post("/api/files", files={"file": ("a.exe", b"x", "application/x")})
    assert res.status_code == 422


def test_upload_rejects_empty(files_on):
    res = client.post("/api/files", files={"file": ("a.mp3", b"", "audio/mpeg")})
    assert res.status_code == 422


def test_upload_returns_file_id_and_retention(files_on, monkeypatch):
    got = {}

    def fake_save(owner, name, content):
        got.update(name=name, content=content)
        return _rec()

    monkeypatch.setattr(agent_files, "save_file", fake_save)
    monkeypatch.setattr(agent_files, "purge_expired", lambda: 0)
    res = client.post("/api/files", files={"file": ("dir/meeting.mp3", b"abc", "audio/mpeg")})
    assert res.status_code == 200
    body = res.json()
    assert body["file_id"] == FID and body["retention_days"] == 7
    assert "object_name" not in body
    assert got == {"name": "meeting.mp3", "content": b"abc"}


def test_upload_survives_purge_failure(files_on, monkeypatch):
    monkeypatch.setattr(agent_files, "save_file", lambda o, n, c: _rec())

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(agent_files, "purge_expired", boom)
    res = client.post("/api/files", files={"file": ("a.mp3", b"abc", "audio/mpeg")})
    assert res.status_code == 200


def test_get_other_users_file_is_404(files_on, monkeypatch):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: None)
    assert client.get(f"/api/files/{FID}").status_code == 404
    monkeypatch.setattr(agent_files, "delete_file", lambda o, f: False)
    assert client.delete(f"/api/files/{FID}").status_code == 404


def test_chat_attachments_require_agent_mode(files_on):
    res = client.post("/api/chat/stream", json={
        "model": "gpt-oss-120b", "attachments": [FID],
        "messages": [{"role": "user", "content": "要約して"}],
    })
    assert res.status_code == 422


def test_chat_attachments_unknown_is_404(files_on, monkeypatch):
    monkeypatch.setattr(agent_files, "get_files", lambda o, ids: [])
    res = client.post("/api/chat/stream", json={
        "model": "gpt-oss-120b", "agent": True, "attachments": [FID],
        "messages": [{"role": "user", "content": "要約して"}],
    })
    assert res.status_code == 404


def test_chat_attachments_wire_tools_and_note(files_on, monkeypatch):
    monkeypatch.setattr(agent_files, "get_files", lambda o, ids: [_rec()])
    seen = {}

    def fake_agent(model_key, messages, temperature=None, **kw):
        seen["messages"] = messages
        seen["extra"] = [t.name for t in kw.get("extra_tools") or []]
        yield {"delta": "ok"}

    monkeypatch.setattr(service_main, "stream_agent", fake_agent)
    res = client.post("/api/chat/stream", json={
        "model": "gpt-oss-120b", "agent": True, "auto_tools": True,
        "attachments": [FID, FID],
        "messages": [{"role": "user", "content": "前の話"},
                     {"role": "assistant", "content": "はい"},
                     {"role": "user", "content": "要約して"}],
    })
    assert res.status_code == 200
    assert seen["extra"][:2] == [aft.INSPECT_FILE, aft.TRANSCRIBE_AUDIO]
    msgs = seen["messages"]
    # 一覧は最後の user 発話の直前に差し込まれ、最後は利用者の指示のまま
    assert msgs[-1] == {"role": "user", "content": "要約して"}
    assert msgs[-2]["role"] == "system" and FID in msgs[-2]["content"]


def test_download_content_is_attachment(files_on, monkeypatch):
    monkeypatch.setattr(agent_files, "get_file",
                        lambda o, f: _rec(filename="議事録.txt", media_type="text/plain"))
    monkeypatch.setattr(agent_files, "read_bytes", lambda r: "本文".encode())
    res = client.get(f"/api/files/{FID}/content")
    assert res.status_code == 200 and res.content == "本文".encode()
    assert res.headers["content-disposition"].startswith("attachment;")
    assert "UTF-8''%E8%AD%B0" in res.headers["content-disposition"]
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: None)
    assert client.get(f"/api/files/{FID}/content").status_code == 404
