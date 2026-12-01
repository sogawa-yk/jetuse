"""AGC-03: SQL スクリプトの持ち込み・load_table・ask_database の単体テスト。

DB には触れない。データセット投入・Select AI・読取専用実行は関数単位で差し替える。
"""

import io
import json

import pytest

from jetuse_core import agent_db_tools as adt
from jetuse_core import agent_files, datasets, nl2sql, products, sql_script
from jetuse_core.datasets import explicit_type_error
from jetuse_core.owner_keys import user_owner_key
from jetuse_core.settings import get_settings
from jetuse_core.tools import ToolError

FID = "11111111-2222-3333-4444-555555555555"

SCRIPT = """
-- 支店の売上
CREATE TABLE sales (
  id NUMBER PRIMARY KEY,
  branch VARCHAR2(50 CHAR) NOT NULL,
  amount NUMBER(10,2) DEFAULT 0,
  code CHAR(3),
  sold_on DATE,
  CONSTRAINT sales_ck CHECK (amount >= 0)
);
COMMENT ON TABLE sales IS '支店別売上';
COMMENT ON COLUMN sales.amount IS '金額';
INSERT INTO sales (id, branch, amount, code, sold_on)
  VALUES (1, '東京', 100.5, 'TKY', DATE '2024-01-05');
INSERT INTO sales VALUES (2, 'O''Hare', NULL, 'ORD', TO_DATE('2024/02/01','YYYY/MM/DD')),
  (3, '大阪', 3, 'OSA', NULL);
COMMIT;
"""


# --- SQL スクリプト ------------------------------------------------------------


def test_parse_create_insert_comment():
    parsed = sql_script.parse(SCRIPT)
    t = parsed.tables["SALES"]
    assert t.columns == ["ID", "BRANCH", "AMOUNT", "CODE", "SOLD_ON"]
    assert t.types == ["NUMBER", "VARCHAR2(50 CHAR)", "NUMBER(10,2)", "VARCHAR2(3 CHAR)", "DATE"]
    assert all(explicit_type_error(x) is None for x in t.types)
    assert t.comment == "支店別売上"
    assert len(t.rows) == 3 and t.rows[1][1] == "O'Hare" and t.rows[1][2] is None
    assert any("列コメント" in s for s in parsed.skipped)


def test_to_csv_normalizes_dates():
    t = sql_script.parse(SCRIPT).tables["SALES"]
    lines = sql_script.to_csv(t).decode().splitlines()
    assert lines[0] == "ID,BRANCH,AMOUNT,CODE,SOLD_ON"
    assert lines[1] == "1,東京,100.5,TKY,2024-01-05"
    assert lines[2] == "2,O'Hare,,ORD,2024-02-01"
    assert lines[3] == "3,大阪,3,OSA,"


@pytest.mark.parametrize("bad,reason", [
    ("DROP TABLE sales;", "受け付けない文"),
    ("CREATE TABLE a (x NUMBER); DELETE FROM a;", "受け付けない文"),
    ("BEGIN EXECUTE IMMEDIATE 'drop table a'; END;", "受け付けない文"),
    ("CREATE TABLE a (x NUMBER); INSERT INTO a VALUES (SYSDATE);", "リテラル"),
    ("CREATE TABLE a (x NUMBER); INSERT INTO a SELECT 1 FROM dual;", "VALUES だけ"),
    ("INSERT INTO a VALUES (1);", "CREATE TABLE の無い表"),
    ("CREATE TABLE a (x BLOB);", "対応していない列型"),
    ("CREATE TABLE a (x NUMBER); INSERT INTO a (y) VALUES (1);", "無い列"),
    ("CREATE TABLE a (x NUMBER, y NUMBER); INSERT INTO a VALUES (1);", "列数"),
    ("-- nothing", "CREATE TABLE がありません"),
])
def test_parse_rejects_with_reason(bad, reason):
    with pytest.raises(sql_script.SqlScriptError, match=reason):
        sql_script.parse(bad)


def test_parse_never_executes_and_has_no_db_dependency():
    # 解析モジュールが DB 接続を import していない(利用者の SQL を DB で実行しない構造)
    import jetuse_core.sql_script as mod

    assert "connect" not in vars(mod)


# --- load_table ----------------------------------------------------------------


def _rec(filename):
    return {"file_id": FID, "filename": filename, "media_type": "x", "bytes": 1,
            "object_name": f"agent-files/x/{FID}/data", "origin": "user", "parent_id": None,
            "meta": {}, "created_at": "", "expires_at": ""}


@pytest.fixture
def capture_create(monkeypatch):
    calls = []

    def fake_create(owner, name, data, model=None, warmup=True, lease=None,
                    column_types=None):
        calls.append({"owner": owner, "name": name, "csv": data.decode(),
                      "types": column_types, "warmup": warmup})
        return {"table_name": f"JETUSE_DS_X_{len(calls)}", "display_name": name,
                "columns": ["A"], "row_count": 1}

    monkeypatch.setattr(datasets, "create_dataset", fake_create)
    return calls


def test_load_table_sql_script_goes_through_dataset_path(monkeypatch, capture_create):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec("sales.sql"))
    monkeypatch.setattr(agent_files, "read_bytes", lambda r: SCRIPT.encode())
    out = json.loads(adt.load_table("sub-1", {"file_id": FID}))
    assert out["tables"][0]["display_name"] == "支店別売上"
    call = capture_create[0]
    assert call["owner"] == user_owner_key("sub-1")
    assert call["types"][1] == "VARCHAR2(50 CHAR)"
    assert call["csv"].startswith("ID,BRANCH")


def test_load_table_xlsx_one_table_per_sheet(monkeypatch, capture_create):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "東京"
    ws.append(["月", "売上"])
    ws.append(["1月", 10])
    ws2 = wb.create_sheet("空")
    ws2.append(["見出しだけ"])
    ws3 = wb.create_sheet("大阪")
    ws3.append(["月", "売上"])
    ws3.append(["1月", 7])
    buf = io.BytesIO()
    wb.save(buf)
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec("売上.xlsx"))
    monkeypatch.setattr(agent_files, "read_bytes", lambda r: buf.getvalue())
    out = json.loads(adt.load_table("sub-1", {"file_id": FID}))
    assert [c["name"] for c in capture_create] == ["売上_東京", "売上_大阪"]
    # Select AI の待ちは最後の 1 表でまとめて行う
    assert [c["warmup"] for c in capture_create] == [False, True]
    assert len(out["tables"]) == 2


def test_load_table_tsv_converted_to_csv(monkeypatch, capture_create):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec("a.tsv"))
    monkeypatch.setattr(agent_files, "read_bytes", lambda r: b"x\ty\n1\t2\n")
    adt.load_table("sub-1", {"file_id": FID})
    assert capture_create[0]["csv"].splitlines() == ["x,y", "1,2"]


def test_load_table_rejects_other_types_and_foreign_files(monkeypatch, capture_create):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec("a.mp3"))
    monkeypatch.setattr(agent_files, "read_bytes", lambda r: b"x")
    with pytest.raises(ToolError, match="表にできない"):
        adt.load_table("sub-1", {"file_id": FID})
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: None)
    with pytest.raises(ToolError, match="見つかりません"):
        adt.load_table("sub-1", {"file_id": FID})
    assert capture_create == []


def test_load_table_bad_sql_is_tool_error(monkeypatch, capture_create):
    monkeypatch.setattr(agent_files, "get_file", lambda o, f: _rec("a.sql"))
    monkeypatch.setattr(agent_files, "read_bytes", lambda r: b"DROP TABLE x;")
    with pytest.raises(ToolError, match="SQL スクリプトを取り込めません"):
        adt.load_table("sub-1", {"file_id": FID})
    assert capture_create == []


# --- ask_database ----------------------------------------------------------------


@pytest.fixture
def fake_db(monkeypatch):
    seen = {}

    def gen(question, profile_name=None, model=None):
        seen["profile"] = profile_name
        return "SELECT 1 FROM dual"

    def run(sql, owner_key=None):
        seen["owner_key"] = owner_key
        return {"columns": ["X"], "rows": [["1"]] * 60, "row_count": 60, "truncated": False}

    monkeypatch.setattr(nl2sql, "generate_sql_select_ai", gen)
    monkeypatch.setattr(nl2sql, "execute_readonly", run)
    monkeypatch.setattr(datasets, "ensure_profile", lambda okey: f"PROF_{okey}")
    return seen


def test_ask_database_my_data_uses_owner_profile_and_vpd_context(monkeypatch, fake_db):
    monkeypatch.setattr(datasets, "list_datasets", lambda okey: [{"id": "d"}])
    out = json.loads(adt.ask_database("sub-1", {"question": "支店別の売上は?"}))
    okey = user_owner_key("sub-1")
    assert out["target"] == "my_data"
    assert fake_db == {"profile": f"PROF_{okey}", "owner_key": okey}
    assert len(out["rows"]) == adt.MAX_RESULT_ROWS and out["truncated"] is True


def test_ask_database_falls_back_to_sample_without_owner_context(monkeypatch, fake_db):
    monkeypatch.setattr(datasets, "list_datasets", lambda okey: [])
    out = json.loads(adt.ask_database("sub-1", {"question": "売上上位は?"}))
    assert out["target"] == "sample"
    assert fake_db == {"profile": None, "owner_key": None}


def test_ask_database_rejects_unknown_target(fake_db):
    with pytest.raises(ToolError):
        adt.ask_database("sub-1", {"question": "q", "target": "other"})


def test_db_tools_registration(monkeypatch):
    monkeypatch.setenv("ADB_QUERY_PASSWORD", "")
    get_settings.cache_clear()
    try:
        assert adt.db_tools("u", with_files=True) == []
        monkeypatch.setenv("ADB_QUERY_PASSWORD", "x")
        get_settings.cache_clear()
        assert [t.name for t in adt.db_tools("u", with_files=False)] == [adt.ASK_DATABASE]
        assert [t.name for t in adt.db_tools("u", with_files=True)] == [
            adt.LOAD_TABLE, adt.ASK_DATABASE]
    finally:
        get_settings.cache_clear()


def test_db_tools_map_to_adb_and_select_ai():
    # 完了条件(specs/21 §7 AGC-03): 図に ADB と Select AI が出る
    assert products.products_for_tool("load_table") == [products.AUTONOMOUS_DB]
    assert products.products_for_tool("ask_database") == [
        products.SELECT_AI, products.AUTONOMOUS_DB]
