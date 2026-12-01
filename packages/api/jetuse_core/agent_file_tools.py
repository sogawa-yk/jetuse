"""チャット添付を扱うエージェントツール(AGC-01・specs/21 §2)。

粒度は「1 ツール = 1 製品の 1 機能」。要約はツールにせず、オーケストレーター LLM に任せる。

- `inspect_file`     : 添付の種類・長さ・列・シート・頁数(Object Storage / 台帳)
- `transcribe_audio` : 音声・動画の文字起こし(OCI Speech・Whisper・話者分離)。
  全文は中間ファイル(origin=tool)として台帳に載せ、次のツールへ file_id で渡せるようにする。

どちらも所有者の file_id しか読まない(`agent_files.get_file` が owner で絞る)。
読み取りと、利用者自身のファイルからの派生物の作成だけなので承認は要らない。
"""

import json
import logging
import re
import time
from typing import Any

from . import agent_files
from .settings import get_settings
from .tools import ToolDef, ToolError

logger = logging.getLogger("jetuse.agent_file_tools")

INSPECT_FILE = "inspect_file"
TRANSCRIBE_AUDIO = "transcribe_audio"

# モデルへ返す文字起こしの上限。超えた分は中間ファイル(file_id)にだけ残す。
MAX_TRANSCRIPT_CHARS = 20_000
POLL_SECONDS = 5
SPEECH_MODEL = "WHISPER_MEDIUM"  # SPIKE-06 で大阪・日本語・話者分離を確認済み(minutes と同じ)

_LANG_RE = re.compile(r"^[a-z]{2,3}(-[A-Z]{2})?$")

# テストで差し替える
_sleep = time.sleep
_monotonic = time.monotonic


def _speech_client():
    import oci

    from .oci_auth import sdk_signer_args

    region = get_settings().oci_region
    args = sdk_signer_args(region)
    args["config"]["region"] = region
    return oci.ai_speech.AIServiceSpeechClient(**args)


def _require_file(owner: str, file_id: str) -> dict[str, Any]:
    rec = agent_files.get_file(owner, file_id)
    if rec is None:
        # 他人の file_id・期限切れ・存在しないは区別しない
        raise ToolError(f"ファイルが見つかりません: {file_id}")
    return rec


# --- inspect_file -------------------------------------------------------------


def inspect_file(owner: str, args: dict) -> str:
    rec = _require_file(owner, args["file_id"])
    view = agent_files.public_view(rec)
    view["transcribable"] = agent_files.ext_of(rec["filename"]) in agent_files.TRANSCRIBABLE
    return json.dumps(view, ensure_ascii=False)


# --- transcribe_audio ---------------------------------------------------------


def _output_prefix(rec: dict[str, Any]) -> str:
    return agent_files.object_dir(rec["object_name"]) + "speech"


def _create_job(rec: dict[str, Any], language: str) -> str:
    import oci.ai_speech.models as sm

    os_client = agent_files.os_client()
    ns = os_client.get_namespace().data
    bucket = agent_files.bucket()
    details = sm.CreateTranscriptionJobDetails(
        compartment_id=get_settings().compartment_ocid,
        display_name=f"jetuse-agent-{rec['file_id']}",
        input_location=sm.ObjectListInlineInputLocation(
            location_type="OBJECT_LIST_INLINE_INPUT_LOCATION",
            object_locations=[sm.ObjectLocation(
                namespace_name=ns, bucket_name=bucket, object_names=[rec["object_name"]],
            )],
        ),
        output_location=sm.OutputLocation(
            namespace_name=ns, bucket_name=bucket, prefix=_output_prefix(rec),
        ),
        model_details=sm.TranscriptionModelDetails(
            model_type=SPEECH_MODEL,
            language_code=language,
            transcription_settings=sm.TranscriptionSettings(
                diarization=sm.Diarization(is_diarization_enabled=True)
            ),
        ),
    )
    return _speech_client().create_transcription_job(details).data.id


def _job_state(rec: dict[str, Any], job_id: str) -> str:
    """ジョブの状態。**そのファイルのために作ったジョブか**も確かめる。

    job_id はモデル経由で戻ってくる値なので、他人のジョブ id を渡されても
    結果を読ませない(出力先がこのファイルの置き場であることを照合する)。
    """
    job = _speech_client().get_transcription_job(job_id).data
    prefix = getattr(getattr(job, "output_location", None), "prefix", "") or ""
    if not prefix.startswith(_output_prefix(rec)):
        raise ToolError("この file_id の文字起こしジョブではありません")
    return job.lifecycle_state


def _fetch_utterances(rec: dict[str, Any]) -> tuple[list[dict], int]:
    from .minutes import _to_utterances

    client = agent_files.os_client()
    ns = client.get_namespace().data
    bucket = agent_files.bucket()
    objs = client.list_objects(
        ns, bucket, prefix=_output_prefix(rec), fields="name"
    ).data.objects
    names = sorted(o.name for o in objs if o.name.endswith(".json"))
    if not names:
        raise RuntimeError("文字起こし結果が見つかりません")
    data = json.loads(client.get_object(ns, bucket, names[-1]).data.content)
    tr = (data.get("transcriptions") or [{}])[0]
    return _to_utterances(tr.get("tokens") or []), int(tr.get("speakerCount") or 0)


def format_transcript(utterances: list[dict]) -> str:
    lines = []
    for u in utterances:
        m, s = divmod(int(u["start"]), 60)
        lines.append(f"[{m:02d}:{s:02d}] 話者{int(u['speaker']) + 1}: {u['text']}")
    return "\n".join(lines)


def _finish(owner: str, rec: dict[str, Any]) -> str:
    utterances, speakers = _fetch_utterances(rec)
    text = format_transcript(utterances)
    stem = rec["filename"].rsplit(".", 1)[0]
    out = agent_files.save_file(
        owner, f"{stem}-transcript.txt", text.encode("utf-8"),
        origin="tool", parent_id=rec["file_id"], media_type="text/plain",
        meta={"lines": len(utterances), "speaker_count": speakers,
              "product": "oci-speech", "model": SPEECH_MODEL},
    )
    truncated = len(text) > MAX_TRANSCRIPT_CHARS
    return json.dumps({
        "status": "completed",
        "transcript_file_id": out["file_id"],
        "speaker_count": speakers,
        "utterances": len(utterances),
        "transcript": text[:MAX_TRANSCRIPT_CHARS],
        "truncated": truncated,
    }, ensure_ascii=False)


def transcribe_audio(owner: str, args: dict) -> str:
    rec = _require_file(owner, args["file_id"])
    if agent_files.ext_of(rec["filename"]) not in agent_files.TRANSCRIBABLE:
        raise ToolError(f"文字起こしできない形式です: {rec['filename']}")
    language = args.get("language") or "ja"
    if not _LANG_RE.match(language):
        raise ToolError(f"言語コードが不正です: {language}")

    job_id = args.get("job_id") or _create_job(rec, language)
    deadline = _monotonic() + max(0, get_settings().agent_transcribe_wait_seconds)
    while True:
        state = _job_state(rec, job_id)
        if state == "SUCCEEDED":
            return _finish(owner, rec)
        if state not in ("ACCEPTED", "IN_PROGRESS"):
            return json.dumps(
                {"status": "failed", "job_id": job_id, "error": f"transcription {state}"},
                ensure_ascii=False,
            )
        if _monotonic() >= deadline:
            # 待ち切れない長さ。ターンを止めずに続きの取り方をモデルへ返す(AGC-06 で本対策)
            return json.dumps({
                "status": "running",
                "job_id": job_id,
                "message": "文字起こしはまだ実行中です。少し待ってから同じ file_id と "
                           "この job_id で transcribe_audio をもう一度呼んでください。",
            }, ensure_ascii=False)
        _sleep(POLL_SECONDS)


# --- レジストリ ---------------------------------------------------------------

_FILE_ID_PARAM = {"type": "string", "description": "添付または前のツールが返した file_id"}


def file_tools(owner: str) -> list[ToolDef]:
    """その利用者の添付を読むツール。配備先で使えない製品のツールは載せない。"""
    s = get_settings()
    if not agent_files.available():
        return []
    tools = [
        ToolDef(
            name=INSPECT_FILE,
            label="ファイルを調べる",
            description=(
                "添付ファイルの種類・サイズ・尺(音声/動画)・行数と列(CSV)・シート(Excel)・"
                "頁数(PDF)・先頭の内容を返す。どのツールで処理するか決める前に使う"
            ),
            parameters={
                "type": "object",
                "properties": {"file_id": _FILE_ID_PARAM},
                "required": ["file_id"],
            },
            handler=lambda a: inspect_file(owner, a),
            requires_approval=False,
        ),
    ]
    if s.compartment_ocid:
        tools.append(ToolDef(
            name=TRANSCRIBE_AUDIO,
            label="文字起こし(OCI Speech)",
            description=(
                "音声・動画ファイルを OCI Speech(Whisper)で文字起こしする。話者を分けた"
                "全文を返し、全文は transcript_file_id として保存する。数分かかる。"
                "status=running が返ったら、返った job_id を付けてもう一度呼ぶ"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "file_id": _FILE_ID_PARAM,
                    "language": {
                        "type": "string",
                        "description": "話されている言語のコード(既定 ja。英語は en)",
                    },
                    "job_id": {
                        "type": "string",
                        "description": "前回 status=running で返った job_id(続きを取るときだけ)",
                    },
                },
                "required": ["file_id"],
            },
            handler=lambda a: transcribe_audio(owner, a),
            requires_approval=False,
        ))
    return tools
