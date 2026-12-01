"""チャット添付の台帳と実体(AGC-01・specs/21 §1)。

- 実体は Object Storage `agent-files/{owner_hash}/{file_id}/data{ext}`。
  owner キーはそのまま object 名に入れず sha1 にする(sub に記号が混じっても名前が壊れない)。
- 台帳は ADB の `AGENT_FILES`。所有者分離は `WHERE owner_sub = :o`。他人の file_id は
  「存在しない」扱い(`get_file` が None を返す)。
- 添付時に中身を一度だけ読み、尺・行数・列・シート・頁数を `meta` に入れておく。
  `inspect_file` ツールは台帳を引くだけにする(ツールのたびに実体を落とさない)。
- 保持期間は既定 7 日(`AGENT_FILES_RETENTION_DAYS`)。期限切れは `purge_expired` が消す。
"""

import contextlib
import csv
import io
import json
import logging
import pathlib
import re
import subprocess
import tempfile
import uuid
from typing import Any

from .db import connect
from .owner_keys import owner_hash
from .settings import get_settings

logger = logging.getLogger("jetuse.agent_files")

MAX_BYTES = 100 * 1024 * 1024
OBJECT_PREFIX = "agent-files"

# 添付を受ける拡張子 → media_type。ここに無いものは 422(何が来るか分からない物を
# 置き場に溜めない)。音声・動画は OCI Speech が読める形式に寄せる。
AUDIO_TYPES = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
}
VIDEO_TYPES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}
DOC_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
TEXT_TYPES = {
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".json": "application/json",
    ".sql": "application/sql",
}
SHEET_TYPES = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
MEDIA_TYPES = {**AUDIO_TYPES, **VIDEO_TYPES, **DOC_TYPES, **TEXT_TYPES, **SHEET_TYPES}

# 文字起こしに回せる拡張子(OCI Speech の入力)。動画も音声トラックを読める。
TRANSCRIBABLE = set(AUDIO_TYPES) | {".mp4"}

# meta に入れるテキストの先頭(エージェントが中身の当たりを付けるため)。
PREVIEW_LINES = 10
PREVIEW_CHARS = 1500
# 一度に掃除する期限切れの件数(添付のたびに少しずつ消す)。
PURGE_BATCH = 20

_FILE_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_DURATION_RE = re.compile(r"^\s*Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", re.M)


class UnsupportedFileError(ValueError):
    pass


def is_file_id(value: str) -> bool:
    return bool(_FILE_ID_RE.match(value))


def bucket() -> str:
    """添付の置き場。未設定なら議事録と同じバケット(`agent-files/` 配下に分けて置く)。"""
    s = get_settings()
    return s.agent_files_bucket or s.speech_bucket


def available() -> bool:
    return bool(bucket())


def media_type_for(filename: str) -> str:
    ext = pathlib.Path(filename).suffix.lower()
    mt = MEDIA_TYPES.get(ext)
    if not mt:
        raise UnsupportedFileError(f"unsupported file type '{ext or filename}'")
    return mt


def ext_of(filename: str) -> str:
    return pathlib.Path(filename).suffix.lower()


def object_name(owner: str, file_id: str, ext: str) -> str:
    return f"{OBJECT_PREFIX}/{owner_hash(owner)}/{file_id}/data{ext}"


def object_dir(object_name_: str) -> str:
    """そのファイルの置き場(`.../{file_id}/`)。Speech の出力もこの下に置く。"""
    return object_name_.rsplit("/", 1)[0] + "/"


def os_client():
    """配備リージョンを向いた Object Storage クライアント(video.os_client と同じ理由)。"""
    import oci

    from .oci_auth import sdk_signer_args

    region = get_settings().oci_region
    args = sdk_signer_args(region)
    args["config"]["region"] = region
    return oci.object_storage.ObjectStorageClient(**args)


# --- 中身の要約(純粋 + ffmpeg) ---------------------------------------------


def _text_meta(ext: str, content: bytes) -> dict[str, Any]:
    text = content.decode("utf-8-sig", errors="replace")
    lines = text.splitlines()
    meta: dict[str, Any] = {
        "lines": len(lines),
        "preview": "\n".join(lines[:PREVIEW_LINES])[:PREVIEW_CHARS],
    }
    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        rows = list(csv.reader(io.StringIO("\n".join(lines[:1])), delimiter=delim))
        if rows:
            meta["columns"] = [c.strip() for c in rows[0]][:200]
        meta["rows"] = max(len(lines) - 1, 0)
    return meta


def _xlsx_meta(content: bytes) -> dict[str, Any]:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    try:
        sheets = []
        for ws in wb.worksheets[:50]:
            header = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ())
            sheets.append({
                "name": ws.title,
                "rows": ws.max_row,
                "columns": [str(v) for v in header if v is not None][:200],
            })
        return {"sheets": sheets}
    finally:
        wb.close()


def _pdf_meta(content: bytes) -> dict[str, Any]:
    from pypdf import PdfReader

    return {"pages": len(PdfReader(io.BytesIO(content)).pages)}


def parse_duration_ms(stderr: str) -> int | None:
    m = _DURATION_RE.search(stderr)
    if not m:
        return None
    return round((int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) * 1000)


def _media_meta(ext: str, content: bytes) -> dict[str, Any]:
    """音声・動画の尺。ffmpeg が無い/読めない場合は空(添付自体は通す)。"""
    from .video_frames import ffmpeg_exe

    with tempfile.TemporaryDirectory(prefix="jetuse-agentfile-") as d:
        path = pathlib.Path(d) / f"source{ext}"
        path.write_bytes(content)
        proc = subprocess.run(  # noqa: S603  引数は定数と一時ファイルのみ
            [ffmpeg_exe(), "-hide_banner", "-i", str(path)],
            capture_output=True, timeout=60, check=False,
        )
    stderr = (proc.stderr or b"").decode("utf-8", "replace")
    duration = parse_duration_ms(stderr)
    return {"duration_ms": duration} if duration is not None else {}


def describe(filename: str, content: bytes) -> dict[str, Any]:
    """添付の要約を作る。**失敗しても添付は止めない**(要約が無いだけにする)。"""
    ext = ext_of(filename)
    try:
        if ext in TEXT_TYPES:
            return _text_meta(ext, content)
        if ext in SHEET_TYPES:
            return _xlsx_meta(content)
        if ext == ".pdf":
            return _pdf_meta(content)
        if ext in AUDIO_TYPES or ext in VIDEO_TYPES:
            return _media_meta(ext, content)
    except Exception as e:  # 壊れたファイル・ffmpeg 不在など
        logger.warning("agent file describe failed: %s (%s)", filename, e)
        return {"describe_error": str(e)[:200]}
    return {}


# --- 台帳 ------------------------------------------------------------------


def retention_days() -> int:
    return max(1, int(get_settings().agent_files_retention_days))


def _row_to_dict(r) -> dict[str, Any]:
    meta = r[7]
    if hasattr(meta, "read"):
        meta = meta.read()
    return {
        "file_id": r[0],
        "filename": r[1],
        "media_type": r[2],
        "bytes": int(r[3]),
        "object_name": r[4],
        "origin": r[5],
        "parent_id": r[6],
        "meta": json.loads(meta) if meta else {},
        "created_at": r[8],
        "expires_at": r[9],
    }


_SELECT = (
    "SELECT id, filename, media_type, bytes, object_name, origin, parent_id, meta, "
    "TO_CHAR(created_at, 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), "
    "TO_CHAR(expires_at, 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') FROM agent_files"
)


def save_file(
    owner: str,
    filename: str,
    content: bytes,
    *,
    origin: str = "user",
    parent_id: str | None = None,
    media_type: str | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """実体を置いて台帳に載せる。台帳に失敗したら実体を消す(孤児を残さない)。"""
    mt = media_type or media_type_for(filename)
    ext = ext_of(filename) or ".bin"
    fid = str(uuid.uuid4())
    obj = object_name(owner, fid, ext)
    if meta is None:
        meta = describe(filename, content)
    client = os_client()
    ns = client.get_namespace().data
    bkt = bucket()
    client.put_object(ns, bkt, obj, content, content_type=mt)
    try:
        with connect() as conn:
            conn.cursor().execute(
                """
                INSERT INTO agent_files(id, owner_sub, filename, media_type, bytes,
                                        object_name, origin, parent_id, meta, expires_at)
                VALUES (:id, :o, :fn, :mt, :b, :obj, :origin, :parent, :meta,
                        SYS_EXTRACT_UTC(SYSTIMESTAMP) + NUMTODSINTERVAL(:days, 'DAY'))
                """,
                id=fid, o=owner, fn=filename[:400], mt=mt[:255], b=len(content),
                obj=obj, origin=origin, parent=parent_id,
                meta=json.dumps(meta, ensure_ascii=False), days=retention_days(),
            )
            conn.commit()
    except Exception:
        with contextlib.suppress(Exception):
            client.delete_object(ns, bkt, obj)
        raise
    rec = get_file(owner, fid)
    if rec is None:  # 直前に入れた行が引けないのは DB の異常
        raise RuntimeError("agent file vanished after insert")
    return rec


def get_file(owner: str, file_id: str) -> dict[str, Any] | None:
    """所有者の生きているファイルだけを返す。他人のもの・期限切れは None。"""
    if not is_file_id(file_id):
        return None
    with connect() as conn:
        cur = conn.cursor()
        cur.execute(
            _SELECT + " WHERE id = :id AND owner_sub = :o"
            " AND expires_at > SYS_EXTRACT_UTC(SYSTIMESTAMP)",
            id=file_id, o=owner,
        )
        row = cur.fetchone()
    return _row_to_dict(row) if row else None


def get_files(owner: str, file_ids: list[str]) -> list[dict[str, Any]]:
    """まとめて引く。順序は引数どおり。見つからないものは落とす(呼び出し側が数を比べる)。"""
    out = []
    for fid in dict.fromkeys(file_ids):
        rec = get_file(owner, fid)
        if rec:
            out.append(rec)
    return out


def list_files(owner: str, limit: int = 50) -> list[dict[str, Any]]:
    with connect() as conn:
        cur = conn.cursor()
        cur.execute(
            _SELECT + " WHERE owner_sub = :o AND expires_at > SYS_EXTRACT_UTC(SYSTIMESTAMP)"
            " ORDER BY created_at DESC FETCH FIRST :n ROWS ONLY",
            o=owner, n=limit,
        )
        return [_row_to_dict(r) for r in cur.fetchall()]


def read_bytes(rec: dict[str, Any]) -> bytes:
    client = os_client()
    ns = client.get_namespace().data
    return client.get_object(ns, bucket(), rec["object_name"]).data.content


def _delete_objects_under(client, ns: str, bkt: str, prefix: str) -> None:
    objs = client.list_objects(ns, bkt, prefix=prefix, fields="name").data.objects
    for o in objs:
        client.delete_object(ns, bkt, o.name)


def delete_file(owner: str, file_id: str) -> bool:
    rec = get_file(owner, file_id)
    if rec is None:
        return False
    with connect() as conn:
        conn.cursor().execute(
            "DELETE FROM agent_files WHERE id = :id AND owner_sub = :o", id=file_id, o=owner
        )
        conn.commit()
    try:
        client = os_client()
        _delete_objects_under(
            client, client.get_namespace().data, bucket(), object_dir(rec["object_name"])
        )
    except Exception:
        logger.exception("agent file objects cleanup failed (ignored)")
    return True


def purge_expired(limit: int = PURGE_BATCH) -> int:
    """期限切れの行と実体を消す(全所有者)。実体を先に消し、消せた分だけ行を消す。

    行を先に消すと、実体の削除に失敗したときに場所を知る手掛かりが無くなる。
    """
    with connect() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, object_name FROM agent_files"
            " WHERE expires_at <= SYS_EXTRACT_UTC(SYSTIMESTAMP)"
            " ORDER BY expires_at FETCH FIRST :n ROWS ONLY",
            n=limit,
        )
        rows = cur.fetchall()
    if not rows:
        return 0
    client = os_client()
    ns = client.get_namespace().data
    bkt = bucket()
    done: list[str] = []
    for fid, obj in rows:
        try:
            _delete_objects_under(client, ns, bkt, object_dir(obj))
            done.append(fid)
        except Exception:
            logger.exception("agent file purge failed: %s", fid)
    if done:
        with connect() as conn:
            conn.cursor().executemany(
                "DELETE FROM agent_files WHERE id = :1", [(d,) for d in done]
            )
            conn.commit()
    return len(done)


def public_view(rec: dict[str, Any]) -> dict[str, Any]:
    """API とエージェントに見せる形(object_name は出さない)。"""
    return {k: rec[k] for k in (
        "file_id", "filename", "media_type", "bytes", "origin", "parent_id",
        "meta", "created_at", "expires_at",
    )}


def attachment_note(files: list[dict[str, Any]]) -> str:
    """エージェントへ添える添付の一覧(中身は渡さない — 中身はツールで読む)。"""
    lines = [
        "利用者は次のファイルを添付しています。中身はツール(inspect_file など)で読んでください。"
        "ツールには file_id を渡します。",
    ]
    for f in files:
        lines.append(
            f"- file_id={f['file_id']} name={f['filename']} type={f['media_type']}"
            f" bytes={f['bytes']}"
        )
    return "\n".join(lines)
