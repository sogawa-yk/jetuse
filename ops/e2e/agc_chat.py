#!/usr/bin/env python3
"""AGC(チャット一本のエージェント)の API レベル実機 E2E。標準ライブラリだけで動く。

配備済みの JetUse(dev-app は AUTH_REQUIRED=false)に対して、
  1. 音声を添付して「要約して」→ transcribe_audio が呼ばれ、図とカードが Speech と GenAI だけになる
  2. CSV を添付して質問 → load_table と ask_database が呼ばれ、図に ADB と Select AI が出る
を確かめ、結果を JSON で出力する(specs/21 §7 の AGC-01〜03 の完了条件)。

使い方:
  APP_URL=https://<apigw>/ AUDIO=/path/to/speech.m4a python3 ops/e2e/agc_chat.py > result.json
  # macOS で音声を作る例: say -v Kyoko -o /tmp/s.aiff "本日の会議では..." &&
  #   afconvert -f m4af -d aac /tmp/s.aiff /tmp/s.m4a
  任意: TOKEN=<Bearer>(認証ありの配備)、MODEL(既定 gpt-oss-120b)、SKIP=audio|csv

実エンドポイントや OCID を結果ごとコミットしないこと(ops/e2e/README.md「証跡に残すときの注意」)。
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

APP = os.environ["APP_URL"].rstrip("/")
MODEL = os.environ.get("MODEL", "gpt-oss-120b")
TOKEN = os.environ.get("TOKEN", "")
SKIP = set(filter(None, os.environ.get("SKIP", "").split(",")))
CSV = (
    "支店,月,売上\n東京,2024-01,1200\n東京,2024-02,1350\n大阪,2024-01,800\n"
    "大阪,2024-02,950\n名古屋,2024-01,600\n名古屋,2024-02,640\n"
).encode()


def _headers(extra=None):
    h = dict(extra or {})
    if TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    return h


def upload(name: str, data: bytes, mime: str) -> dict:
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{name}\"\r\nContent-Type: {mime}\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{APP}/api/files", data=body, method="POST",
        headers=_headers({"Content-Type": f"multipart/form-data; boundary={boundary}"}),
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def chat(text: str, file_ids: list[str]) -> dict:
    payload = {
        "model": MODEL, "agent": True, "auto_tools": True,
        "attachments": file_ids,
        "messages": [{"role": "user", "content": text}],
    }
    req = urllib.request.Request(
        f"{APP}/api/chat/stream", data=json.dumps(payload).encode(), method="POST",
        headers=_headers({"Content-Type": "application/json"}),
    )
    started = time.time()
    answer, tools, summary, errors = [], [], None, []
    with urllib.request.urlopen(req, timeout=600) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data: {"):
                continue
            ev = json.loads(line[6:])
            if "delta" in ev:
                answer.append(ev["delta"])
            if "tool_call" in ev:
                tools.append(ev["tool_call"].get("name"))
            if "error" in ev:
                errors.append(ev["error"])
            if "run_summary" in ev:
                summary = ev["run_summary"]
    return {
        "seconds": round(time.time() - started, 1),
        "tools": tools,
        "answer": "".join(answer)[:1500],
        "errors": errors,
        "products": (summary or {}).get("products"),
        "cards": [c["label"] for c in (summary or {}).get("cards", [])],
        "steps": [(s["tool"], s["status"], s["duration_ms"]) for s in (summary or {}).get("steps", [])],
        "mermaid": (summary or {}).get("mermaid"),
    }


def check(name: str, ok: bool, detail) -> dict:
    return {"check": name, "pass": bool(ok), "detail": detail}


def main() -> int:
    results = []
    if "audio" not in SKIP:
        path = os.environ["AUDIO"]
        with open(path, "rb") as f:
            up = upload(os.path.basename(path), f.read(), "audio/mp4")
        results.append(check("upload audio", up.get("file_id"), {
            k: up.get(k) for k in ("file_id", "media_type", "bytes", "meta", "retention_days")}))
        run = chat("この音声を文字起こしして、要点を3行で要約してください。", [up["file_id"]])
        results.append(check("audio: transcribe_audio called",
                             "transcribe_audio" in run["tools"], run))
        results.append(check("audio: products are GenAI + Speech only",
                             run["products"] == ["genai", "speech"], run["products"]))
    if "csv" not in SKIP:
        up = upload("支店売上.csv", CSV, "text/csv")
        results.append(check("upload csv", up.get("file_id"), up.get("meta")))
        run = chat("このCSVをDBの表にして、支店別の売上合計を多い順に教えてください。",
                   [up["file_id"]])
        results.append(check("csv: load_table + ask_database called",
                             {"load_table", "ask_database"} <= set(run["tools"]), run))
        results.append(check("csv: products include ADB and Select AI",
                             {"autonomous_db", "select_ai"} <= set(run["products"] or []),
                             run["products"]))
    json.dump(results, sys.stdout, ensure_ascii=False, indent=2)
    print()
    return 0 if all(r["pass"] for r in results) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}: {e.read()[:500]!r}", file=sys.stderr)
        sys.exit(2)
