"""チャット添付(AGC-01・specs/21 §1)。

`POST /api/files` で受けたファイルを Object Storage に置き、file_id を返す。
チャット要求の `attachments` にこの file_id を入れると、エージェントが添付ツールで読む。
"""

import asyncio
import logging
import pathlib
import urllib.parse
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile

from jetuse_core import agent_files
from jetuse_core.auth import AuthContext, require_user

logger = logging.getLogger("jetuse.service")
router = APIRouter()


def _require_available() -> None:
    if not agent_files.available():
        raise HTTPException(
            status_code=503,
            detail="チャット添付は未設定です(AGENT_FILES_BUCKET または SPEECH_BUCKET)",
        )


def _purge_quietly() -> None:
    """期限切れの掃除は添付のついでに少しずつ行う。失敗しても添付は止めない。"""
    try:
        agent_files.purge_expired()
    except Exception:
        logger.exception("agent files purge failed (ignored)")


@router.post("/api/files")
async def upload_file(
    file: UploadFile, user: Annotated[AuthContext, Depends(require_user)]
):
    _require_available()
    name = pathlib.Path(file.filename or "untitled").name
    try:
        agent_files.media_type_for(name)
    except agent_files.UnsupportedFileError as e:
        allowed = "/".join(sorted(x.lstrip(".") for x in agent_files.MEDIA_TYPES))
        raise HTTPException(status_code=422, detail=f"{e}. allowed: {allowed}") from e
    content = await file.read(agent_files.MAX_BYTES + 1)
    if len(content) > agent_files.MAX_BYTES:
        raise HTTPException(status_code=413, detail="file too large (max 100MB)")
    if not content:
        raise HTTPException(status_code=422, detail="empty file")
    try:
        rec = await asyncio.to_thread(agent_files.save_file, user.subject, name, content)
    except Exception as e:
        logger.exception("agent file save failed")
        raise HTTPException(
            status_code=503, detail=f"ファイルを保存できません: {str(e)[:200]}"
        ) from e
    await asyncio.to_thread(_purge_quietly)
    out = agent_files.public_view(rec)
    out["retention_days"] = agent_files.retention_days()
    return out


@router.get("/api/files")
async def list_files(user: Annotated[AuthContext, Depends(require_user)]):
    _require_available()
    rows = await asyncio.to_thread(agent_files.list_files, user.subject)
    return {
        "files": [agent_files.public_view(r) for r in rows],
        "retention_days": agent_files.retention_days(),
    }


@router.get("/api/files/{file_id}")
async def get_file(file_id: str, user: Annotated[AuthContext, Depends(require_user)]):
    _require_available()
    rec = await asyncio.to_thread(agent_files.get_file, user.subject, file_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="file not found")
    return agent_files.public_view(rec)


@router.get("/api/files/{file_id}/content")
async def get_file_content(
    file_id: str, user: Annotated[AuthContext, Depends(require_user)]
):
    """本体を返す(ツールが作った文字起こし・読み取り結果などを利用者が持ち帰るため)。"""
    _require_available()
    rec = await asyncio.to_thread(agent_files.get_file, user.subject, file_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="file not found")
    data = await asyncio.to_thread(agent_files.read_bytes, rec)
    ascii_name = rec["filename"].encode("ascii", "replace").decode().replace('"', "_")
    quoted = urllib.parse.quote(rec["filename"])
    return Response(
        content=data,
        media_type=rec["media_type"],
        headers={
            "Content-Disposition":
                f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/api/files/{file_id}")
async def delete_file(file_id: str, user: Annotated[AuthContext, Depends(require_user)]):
    _require_available()
    if not await asyncio.to_thread(agent_files.delete_file, user.subject, file_id):
        raise HTTPException(status_code=404, detail="file not found")
    return {"deleted": file_id}
