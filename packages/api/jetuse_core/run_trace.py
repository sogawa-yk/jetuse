"""実行トレースと、構成図・製品カード(AGC-02・specs/21 §5)。

エージェントループが出す既存イベント(`tool_call` / `tool_result` / `delta` / `usage`)を
**横から観測して**トレースを組み立てる。`stream_agent` の中身は変えない
(既存イベントは変えない — specs/21 §5.4)。

- 各ツールの開始・終了で `trace_step` を足す(画面で図が育つ)。
- ストリームの最後に `run_summary` を 1 回足す(Mermaid の図と製品カード)。
- **図とカードはトレースから決定的に作る。** LLM に図や製品説明を書かせない。
  使っていない製品は図に載らない(ノードは実際に呼んだツールからしか生まれない)。
"""

import json
import logging
import re
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from . import products

logger = logging.getLogger("jetuse.run_trace")

_FILE_ID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
SUMMARY_CHARS = 200

# テストで差し替える
_now = time.monotonic


@dataclass
class Step:
    step: int
    tool: str
    label: str
    product_ids: list[str]
    call_id: str | None
    input_file_ids: list[str]
    started: float
    started_at: float
    output_file_ids: list[str] = field(default_factory=list)
    duration_ms: int | None = None
    status: str = "running"
    summary: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "tool": self.tool,
            "label": self.label,
            "product_ids": self.product_ids,
            "input_file_ids": self.input_file_ids,
            "output_file_ids": self.output_file_ids,
            "duration_ms": self.duration_ms,
            "status": self.status,
            "summary": self.summary,
        }


def _file_ids_in(text: str | None) -> list[str]:
    return list(dict.fromkeys(_FILE_ID_RE.findall(text or "")))


def _output_status(preview: str) -> str:
    """ツール出力の先頭から状態を読む。読めなければ ok(ツールは返った)。"""
    try:
        data = json.loads(preview)
    except (TypeError, ValueError):
        return "error" if '"error"' in (preview or "")[:40] else "ok"
    if isinstance(data, dict):
        if "error" in data:
            return "error"
        if data.get("status") in ("running", "failed"):
            return data["status"]
    return "ok"


def _reported_products(preview: str) -> list[str]:
    """ツール出力の `product_ids`(カタログにあるものだけ)。無ければ空。"""
    try:
        data = json.loads(preview)
    except (TypeError, ValueError):
        m = re.search(r'"product_ids":\s*\[([^\]]*)\]', preview or "")
        if not m:
            return []
        data = {"product_ids": re.findall(r'"([a-z_]+)"', m.group(1))}
    ids = data.get("product_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list):
        return []
    return [p for p in ids if isinstance(p, str) and p in products.PRODUCTS]


class RunTracer:
    """1 ターン分のトレース。`wrap()` に上流のイベント列を通す。"""

    def __init__(
        self,
        model_label: str,
        *,
        rag_backend: str = "vector_store",
        run_id: str | None = None,
        attachments: list[str] | None = None,
    ) -> None:
        self.run_id = run_id or str(uuid.uuid4())
        self.model_label = model_label
        self.rag_backend = rag_backend
        self.attachments = list(attachments or [])
        self.steps: list[Step] = []
        self._open: dict[str, Step] = {}
        self.answered = False
        self.pending = False
        self.started = _now()
        self.total_ms: int | None = None

    def _products(self, tool: str) -> list[str]:
        if tool == "rag_search" and self.rag_backend == "adb":
            return [products.AUTONOMOUS_DB]
        return products.products_for_tool(tool)

    def _start(self, tc: dict) -> Step:
        name = tc.get("name") or "tool"
        if tc.get("label", "").startswith("MCP:"):
            prods = [products.EXTERNAL]
        else:
            prods = self._products(name)
        st = Step(
            step=len(self.steps) + 1,
            tool=name,
            label=tc.get("label") or name,
            product_ids=prods,
            call_id=tc.get("call_id"),
            input_file_ids=_file_ids_in(tc.get("arguments")),
            started=_now(),
            started_at=time.time(),
        )
        self.steps.append(st)
        if st.call_id:
            self._open[st.call_id] = st
        return st

    def _finish(self, tr: dict) -> Step | None:
        st = self._open.pop(tr.get("call_id") or "", None)
        if st is None:
            return None
        preview = tr.get("preview") or ""
        st.duration_ms = round((_now() - st.started) * 1000)
        st.output_file_ids = [f for f in _file_ids_in(preview) if f not in st.input_file_ids]
        st.status = _output_status(preview)
        reported = _reported_products(preview)
        if reported:
            # ツールが「実際に使った製品」を返したら、それを優先する(翻訳の LLM 切り替えなど)
            st.product_ids = reported
        st.summary = preview[:SUMMARY_CHARS]
        return st

    def _close_builtins(self) -> Iterator[dict]:
        """OCI 側で実行された built-in(結果イベントが来ない)を、回答が始まった時点で閉じる。"""
        for st in self.steps:
            if st.status == "running" and st.call_id is None:
                st.duration_ms = round((_now() - st.started) * 1000)
                st.status = "ok"
                yield {"trace_step": {"phase": "end", **st.public()}}

    def wrap(self, events: Iterator[dict]) -> Iterator[dict]:
        for ev in events:
            yield ev
            if not isinstance(ev, dict):
                continue
            if "tool_call" in ev:
                tc = ev["tool_call"] or {}
                if tc.get("status") == "pending_approval":
                    # 承認待ちでターンが閉じる。続きは次の要求なので、ここでは図を出さない
                    self.pending = True
                    continue
                st = self._start(tc)
                yield {"trace_step": {"phase": "start", **st.public()}}
            elif "tool_result" in ev:
                st = self._finish(ev["tool_result"] or {})
                if st is not None:
                    yield {"trace_step": {"phase": "end", **st.public()}}
            elif "delta" in ev and ev["delta"]:
                if not self.answered:
                    self.answered = True
                    yield from self._close_builtins()
        yield from self._close_builtins()
        self.total_ms = round((_now() - self.started) * 1000)
        if not self.pending:
            yield {"run_summary": self.summary()}

    # --- 図とカード(純粋) ----------------------------------------------------

    def used_products(self) -> list[str]:
        """呼んだ順の製品 id。GenAI(オーケストレーター)は常に先頭。"""
        out = [products.GENAI]
        for st in self.steps:
            for p in st.product_ids:
                if p not in out:
                    out.append(p)
        return out

    def mermaid(self) -> str:
        return build_mermaid(self.steps, self.model_label, self.attachments)

    def cards(self) -> list[dict[str, Any]]:
        cards = []
        for pid in self.used_products():
            p = products.PRODUCTS[pid]
            steps = [s for s in self.steps if pid in s.product_ids]
            if pid == products.GENAI:
                role = f"{self.model_label} が指示を読み、使う製品を選び、回答を書きました。"
                ms = None
            else:
                names = "・".join(dict.fromkeys(s.label for s in steps))
                role = f"{names} を {len(steps)} 回呼びました。"
                ms = sum(s.duration_ms or 0 for s in steps)
            cards.append({
                "id": pid,
                "label": p["label"],
                "oci": p["oci"],
                "icon": p["icon"],
                "one_liner": p["one_liner"],
                "strengths": p["strengths"],
                "doc_url": p["doc_url"],
                "demo_limits": p["demo_limits"],
                "role": role,
                "duration_ms": ms,
            })
        return cards

    def summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "model": self.model_label,
            "steps": [s.public() for s in self.steps],
            "products": self.used_products(),
            "mermaid": self.mermaid(),
            "cards": self.cards(),
            "duration_ms": self.total_ms,
        }


def _esc(text: str) -> str:
    """Mermaid のラベルに入れる文字列。引用符と山括弧は表示用の文字に置き換える。"""
    return (text.replace('"', "'").replace("<", "‹").replace(">", "›")
            .replace("\n", " "))[:60]


def build_mermaid(steps: list[Step], model_label: str, attachments: list[str]) -> str:
    """トレースから Mermaid の flowchart を作る(決定的)。

    ノード = 利用者 / JetUse / GenAI(オーケストレーター)/ 呼んだ製品。
    エッジ = 呼び出し順(JetUse → 製品、番号付き)と、file_id の受け渡し
    (ある手の出力 file_id が後の手の入力に現れたら、製品どうしに線を引く)。
    """
    lines = [
        "flowchart LR",
        '  user(["利用者"])',
        '  app["JetUse エージェント"]',
        f'  {products.GENAI}["{_esc(products.PRODUCTS[products.GENAI]["label"])}'
        f'<br/>{_esc(model_label)}"]',
    ]
    upload = "添付" if attachments else "指示"
    lines.append(f'  user -->|"{upload}"| app')
    lines.append(f'  app <-->|"判断・回答"| {products.GENAI}')
    declared: set[str] = {products.GENAI}
    if attachments:
        os_label = _esc(products.PRODUCTS[products.OBJECT_STORAGE]["label"])
        lines.append(f'  {products.OBJECT_STORAGE}[("{os_label}")]')
        lines.append(f'  app -->|"添付を保存"| {products.OBJECT_STORAGE}')
        declared.add(products.OBJECT_STORAGE)
    for st in steps:
        for pid in st.product_ids:
            if pid not in declared:
                p = products.PRODUCTS[pid]
                shape = ('[("', '")]') if pid in (products.OBJECT_STORAGE, products.AUTONOMOUS_DB) \
                    else ('["', '"]')
                lines.append(f"  {pid}{shape[0]}{_esc(p['label'])}{shape[1]}")
                declared.add(pid)
            lines.append(f'  app -->|"{st.step}. {_esc(st.label)}"| {pid}')
    # file_id の受け渡し
    produced: dict[str, list[str]] = {}
    for st in steps:
        for fid in st.input_file_ids:
            for src in produced.get(fid, []):
                for dst in st.product_ids:
                    if src != dst:
                        lines.append(f'  {src} -.->|"file"| {dst}')
            if attachments and fid in attachments:
                for dst in st.product_ids:
                    if dst != products.OBJECT_STORAGE:
                        lines.append(f'  {products.OBJECT_STORAGE} -.->|"file"| {dst}')
        for fid in st.output_file_ids:
            produced.setdefault(fid, []).extend(st.product_ids)
    lines.append('  app -->|"回答"| user')
    # 同じ線が複数回出ないようにする(順序は保つ)
    return "\n".join(dict.fromkeys(lines))


# --- 永続化(RUN_TRACES) -------------------------------------------------------


def save(owner: str, conversation_id: str | None, tracer: RunTracer) -> None:
    """1 手 1 行で RUN_TRACES に書く。LLM(オーケストレーター)も tool=llm の 1 行に数える。

    失敗してもチャットは止めない(呼び出し側で握りつぶす前提だが、ここでも例外を外へ出さない)。
    """
    from .db import connect

    rows = [{
        "step": 0, "tool": "llm", "products": [products.GENAI],
        "inputs": [], "outputs": [], "duration_ms": tracer.total_ms,
        "status": "ok" if tracer.answered else "no_answer", "summary": tracer.model_label,
    }] + [{
        "step": s.step, "tool": s.tool, "products": s.product_ids,
        "inputs": s.input_file_ids, "outputs": s.output_file_ids,
        "duration_ms": s.duration_ms, "status": s.status, "summary": s.summary,
    } for s in tracer.steps]
    try:
        with connect() as conn:
            conn.cursor().executemany(
                """
                INSERT INTO run_traces(run_id, owner_sub, conversation_id, step, tool,
                                       product_ids, input_file_ids, output_file_ids,
                                       duration_ms, status, summary)
                VALUES (:run_id, :o, :cid, :step, :tool, :products, :inputs, :outputs,
                        :duration_ms, :status, :summary)
                """,
                [{
                    "run_id": tracer.run_id, "o": owner, "cid": conversation_id,
                    "step": r["step"], "tool": r["tool"][:100],
                    "products": json.dumps(r["products"]),
                    "inputs": json.dumps(r["inputs"]),
                    "outputs": json.dumps(r["outputs"]),
                    "duration_ms": r["duration_ms"], "status": r["status"][:16],
                    "summary": (r["summary"] or "")[:1000],
                } for r in rows],
            )
            conn.commit()
    except Exception:
        logger.exception("run trace persist failed (ignored)")
