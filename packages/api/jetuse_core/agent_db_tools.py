"""Oracle Database の強みを見せるエージェントツール(AGC-03・specs/21 §3)。

- `load_table`  : 添付(CSV / TSV / Excel / SQL スクリプト)をその場で DB 表にする
  (Autonomous Database)。
  投入は既存のデータセット経路(`datasets.create_dataset`)だけを通す。表の作成・VPD・
  読取専用ユーザーへの GRANT・Select AI プロファイルの再構築はそちらが行う。
- `ask_database`: 自然言語の質問を Select AI で SQL にし、読取専用ユーザーで実行して結果を返す。
  利用者が取り込んだ表(`my_data`)か、共有のサンプル(SH スキーマ・`sample`)を対象にする。
  取り込んだ表は VPD で利用者ごとに分離される(別の利用者には行が見えない)。

どちらも利用者自身のデータの読み取りと、利用者自身の表の作成だけなので承認は要らない。
"""

import csv
import io
import json
import logging
from typing import Any

from . import agent_files, sql_script
from .owner_keys import user_owner_key
from .tools import ToolDef, ToolError

logger = logging.getLogger("jetuse.agent_db_tools")

LOAD_TABLE = "load_table"
ASK_DATABASE = "ask_database"

MAX_RESULT_ROWS = 50
LOADABLE = {".csv", ".tsv", ".xlsx", ".sql"}


def _xlsx_sheets(content: bytes) -> list[tuple[str, bytes]]:
    """シートごとに CSV にする。空のシートは飛ばす。"""
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    out = []
    try:
        for ws in wb.worksheets[:sql_script.MAX_TABLES]:
            buf = io.StringIO()
            w = csv.writer(buf)
            n = 0
            for row in ws.iter_rows(values_only=True):
                if row is None or all(v is None or str(v).strip() == "" for v in row):
                    continue
                w.writerow(["" if v is None else str(v) for v in row])
                n += 1
            if n >= 2:
                out.append((ws.title, buf.getvalue().encode("utf-8")))
    finally:
        wb.close()
    return out


def _tsv_to_csv(content: bytes) -> bytes:
    text = content.decode("utf-8-sig", errors="replace")
    buf = io.StringIO()
    w = csv.writer(buf)
    for row in csv.reader(io.StringIO(text), delimiter="\t"):
        w.writerow(row)
    return buf.getvalue().encode("utf-8")


def _tables_from_file(rec: dict[str, Any], content: bytes) -> tuple[list[dict], list[str]]:
    """添付を「表の定義」の並びにする: {name, csv, column_types}。"""
    ext = agent_files.ext_of(rec["filename"])
    stem = rec["filename"].rsplit(".", 1)[0]
    if ext == ".csv":
        return [{"name": stem, "csv": content, "column_types": None}], []
    if ext == ".tsv":
        return [{"name": stem, "csv": _tsv_to_csv(content), "column_types": None}], []
    if ext == ".xlsx":
        sheets = _xlsx_sheets(content)
        if not sheets:
            raise ToolError("データの入ったシートがありません(見出し行とデータ行が要ります)")
        return [{"name": f"{stem}_{title}", "csv": data, "column_types": None}
                for title, data in sheets], []
    if ext == ".sql":
        try:
            parsed = sql_script.parse(content.decode("utf-8-sig", errors="replace"))
        except sql_script.SqlScriptError as e:
            raise ToolError(f"SQL スクリプトを取り込めません: {e}") from e
        tables = []
        for t in parsed.tables.values():
            if not t.rows:
                parsed.skipped.append(f"{t.name}(行がありません)")
                continue
            tables.append({
                "name": t.comment or t.name,
                "csv": sql_script.to_csv(t),
                "column_types": t.types,
            })
        if not tables:
            raise ToolError("行のある表がありません(INSERT が要ります)")
        return tables, parsed.skipped
    raise ToolError(f"表にできない形式です: {rec['filename']}(CSV / TSV / Excel / SQL)")


def load_table(owner: str, args: dict) -> str:
    from . import datasets

    rec = agent_files.get_file(owner, args["file_id"])
    if rec is None:
        raise ToolError(f"ファイルが見つかりません: {args['file_id']}")
    tables, skipped = _tables_from_file(rec, agent_files.read_bytes(rec))
    okey = user_owner_key(owner)
    created = []
    for i, t in enumerate(tables):
        try:
            res = datasets.create_dataset(
                okey, t["name"], t["csv"],
                column_types=t["column_types"],
                # ウォームアップ(Select AI が表を認識するまでの待ち)は最後の 1 表でまとめて
                warmup=i == len(tables) - 1,
            )
        except ValueError as e:
            raise ToolError(f"{t['name']} を表にできません: {e}") from e
        created.append({
            "table_name": res["table_name"],
            "display_name": res["display_name"],
            "columns": res["columns"],
            "row_count": res["row_count"],
        })
    return json.dumps({
        "tables": created,
        "skipped": skipped,
        "next": "ask_database(target=my_data) でこの表に自然言語で質問できます",
    }, ensure_ascii=False)


def _has_datasets(okey: str) -> bool:
    from . import datasets

    try:
        return bool(datasets.list_datasets(okey))
    except Exception:
        logger.exception("dataset listing failed")
        return False


def ask_database(owner: str, args: dict) -> str:
    from . import datasets, nl2sql

    question = args["question"]
    okey = user_owner_key(owner)
    target = args.get("target") or ("my_data" if _has_datasets(okey) else "sample")
    if target == "my_data":
        profile = datasets.ensure_profile(okey)
        sql = nl2sql.generate_sql_select_ai(question, profile_name=profile)
        result = nl2sql.execute_readonly(sql, okey)
    elif target == "sample":
        sql = nl2sql.generate_sql_select_ai(question)
        result = nl2sql.execute_readonly(sql, None)
    else:
        raise ToolError("target は my_data か sample です")
    rows = result["rows"][:MAX_RESULT_ROWS]
    return json.dumps({
        "target": target,
        "sql": sql,
        "columns": result["columns"],
        "rows": rows,
        "row_count": result["row_count"],
        "truncated": result["truncated"] or result["row_count"] > len(rows),
    }, ensure_ascii=False)


def db_tools(owner: str, *, with_files: bool) -> list[ToolDef]:
    """DB 系ツール。`load_table` は添付があるときだけ載せる。"""
    from .settings import get_settings

    if not get_settings().adb_query_password:
        return []  # 読取専用ユーザーが無い配備では DB 照会ができない
    tools = []
    if with_files:
        tools.append(ToolDef(
            name=LOAD_TABLE,
            label="DB 表に取り込む(Autonomous Database)",
            description=(
                "添付の CSV / TSV / Excel(シートごと)/ SQL スクリプト(CREATE TABLE と INSERT)を、"
                "その場で Autonomous Database の表にする。表は利用者ごとに分離され、"
                "取り込んだあとは ask_database で自然言語の質問ができる"
            ),
            parameters={
                "type": "object",
                "properties": {"file_id": {
                    "type": "string", "description": "表にする添付の file_id",
                }},
                "required": ["file_id"],
            },
            handler=lambda a: load_table(owner, a),
            requires_approval=False,
        ))
    tools.append(ToolDef(
        name=ASK_DATABASE,
        label="DB に質問(Select AI)",
        description=(
            "Oracle Database に自然言語で質問する。Select AI が SQL を作り、読み取り専用で実行して"
            "SQL と結果の表を返す。target=my_data は利用者が load_table で取り込んだ表、"
            "target=sample は共有のサンプル販売データ(SH)。省略時は取り込んだ表があればそちら"
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "DB への質問(日本語可)"},
                "target": {"type": "string", "description": "my_data または sample"},
            },
            "required": ["question"],
        },
        handler=lambda a: ask_database(owner, a),
        requires_approval=False,
    ))
    return tools
