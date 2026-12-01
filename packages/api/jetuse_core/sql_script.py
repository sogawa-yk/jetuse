"""SQL スクリプトの持ち込み(AGC-03・specs/21 §3.1)。

**利用者の SQL は DB で実行しない。** CREATE TABLE と INSERT だけを字句で読み、
表ごとの「列名 + 行」に直して、CSV と同じデータセット投入経路(`datasets.create_dataset`)に渡す。
こうすると、表の作成・VPD・読取専用ユーザーへの GRANT・Select AI プロファイルの再構築は
既存の検証済みの経路だけを通る。

- 受ける文: `CREATE TABLE`(列名と型)、`INSERT INTO ... [(列,...)] VALUES (...)[, (...)]`
  (複数行 VALUES を含む)、`COMMENT ON`(読み捨てて報告)、`COMMIT`。
- それ以外の文(DROP / UPDATE / DELETE / GRANT / PL/SQL ブロック など)は**拒否して理由を返す**。
- 値はリテラルだけ: 文字列 `'...'`(`''` で引用符)、数値、`NULL`、`DATE '...'`、
  `TIMESTAMP '...'`、`TO_DATE('...', '...')`。式や関数呼び出しは拒否する。
"""

import re
from dataclasses import dataclass, field

MAX_STATEMENTS = 20_000
MAX_TABLES = 10


class SqlScriptError(ValueError):
    pass


@dataclass
class ParsedTable:
    name: str
    columns: list[str] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    rows: list[list[str | None]] = field(default_factory=list)
    comment: str = ""


@dataclass
class ParsedScript:
    tables: dict[str, ParsedTable]
    skipped: list[str]


# --- 字句 --------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<line_comment>--[^\n]*)
  | (?P<block_comment>/\*.*?\*/)
  | (?P<string>'(?:[^']|'')*')
  | (?P<qident>"[^"]+")
  | (?P<number>[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)
  | (?P<ident>[A-Za-z_][A-Za-z0-9_$#]*(?:\.[A-Za-z_"][A-Za-z0-9_$#"]*)?)
  | (?P<punct>[(),;])
  | (?P<other>.)
    """,
    re.X | re.S,
)


def _tokens(text: str) -> list[tuple[str, str]]:
    out = []
    for m in _TOKEN_RE.finditer(text):
        kind = m.lastgroup or "other"
        if kind in ("ws", "line_comment", "block_comment"):
            continue
        out.append((kind, m.group()))
    return out


def _statements(text: str) -> list[list[tuple[str, str]]]:
    stmts: list[list[tuple[str, str]]] = []
    cur: list[tuple[str, str]] = []
    for tok in _tokens(text):
        if tok == ("punct", ";"):
            if cur:
                stmts.append(cur)
            cur = []
            continue
        if tok == ("other", "/") and not cur:
            continue  # SQL*Plus の区切り行
        cur.append(tok)
    if cur:
        stmts.append(cur)
    if len(stmts) > MAX_STATEMENTS:
        raise SqlScriptError(f"文が多すぎます(上限 {MAX_STATEMENTS})")
    return stmts


def _ident(tok: tuple[str, str]) -> str:
    kind, v = tok
    if kind == "qident":
        return v.strip('"')
    if kind == "ident":
        return v.split(".")[-1].strip('"').upper()
    raise SqlScriptError(f"識別子が必要です: {v}")


def _words(stmt: list[tuple[str, str]], n: int) -> list[str]:
    return [v.upper() for _, v in stmt[:n]]


def _preview(stmt: list[tuple[str, str]]) -> str:
    return " ".join(v for _, v in stmt[:8])[:80]


# --- 型の対応 ------------------------------------------------------------------

_VARCHAR_RE = re.compile(r"^(N?VARCHAR2?|N?CHAR|VARCHAR)$")


def _map_type(words: list[str]) -> str:
    """列定義の型を、データセット投入が受ける型(`datasets.explicit_type_error`)へ寄せる。"""
    head = words[0] if words else ""
    nums = [int(w) for w in words[1:] if w.isdigit()]
    if _VARCHAR_RE.match(head):
        return f"VARCHAR2({min(max(nums[0] if nums else 255, 1), 1000)} CHAR)"
    if head in ("NUMBER", "NUMERIC", "DECIMAL"):
        if nums:
            p = min(nums[0], 38)
            s = min(nums[1], 38) if len(nums) > 1 else None
            return f"NUMBER({p},{s})" if s is not None else f"NUMBER({p})"
        return "NUMBER"
    if head in ("INTEGER", "INT", "SMALLINT", "FLOAT", "BINARY_DOUBLE", "BINARY_FLOAT"):
        return "NUMBER"
    if head == "DATE":
        return "DATE"
    if head.startswith("TIMESTAMP"):
        return "TIMESTAMP"
    if head in ("CLOB", "NCLOB", "LONG"):
        return "VARCHAR2(1000 CHAR)"
    raise SqlScriptError(f"対応していない列型です: {' '.join(words[:3])}")


# --- 文ごとの解析 ----------------------------------------------------------------


def _split_parens(stmt: list[tuple[str, str]], start: int) -> tuple[list[list], int]:
    """stmt[start] が '(' のとき、対応する ')' までをカンマで分けて返す。"""
    if stmt[start] != ("punct", "("):
        raise SqlScriptError("'(' が必要です")
    depth = 0
    parts: list[list] = [[]]
    i = start
    while i < len(stmt):
        tok = stmt[i]
        if tok == ("punct", "("):
            depth += 1
            if depth > 1:
                parts[-1].append(tok)
        elif tok == ("punct", ")"):
            depth -= 1
            if depth == 0:
                return parts, i
            parts[-1].append(tok)
        elif tok == ("punct", ",") and depth == 1:
            parts.append([])
        else:
            parts[-1].append(tok)
        i += 1
    raise SqlScriptError("括弧が閉じていません")


_CONSTRAINT_WORDS = {"CONSTRAINT", "PRIMARY", "FOREIGN", "UNIQUE", "CHECK"}


def _create_table(stmt, tables: dict[str, ParsedTable]) -> None:
    i = 2
    if _words(stmt, 4)[1:3] == ["GLOBAL", "TEMPORARY"]:
        raise SqlScriptError("一時表は扱えません")
    name = _ident(stmt[i])
    if name in tables:
        raise SqlScriptError(f"同じ表が 2 回作られています: {name}")
    if len(tables) >= MAX_TABLES:
        raise SqlScriptError(f"表が多すぎます(上限 {MAX_TABLES})")
    parts, _ = _split_parens(stmt, i + 1)
    t = ParsedTable(name=name)
    for part in parts:
        if not part:
            continue
        if part[0][1].upper() in _CONSTRAINT_WORDS:
            continue  # 表制約は読み捨てる(データの持ち込みには要らない)
        col = _ident(part[0])
        words = [v.upper() for _, v in part[1:]
                 if v not in ("(", ")", ",")]
        typ = [w for w in words if w not in ("CHAR", "BYTE")] if words[:1] != ["CHAR"] else words
        t.columns.append(col)
        t.types.append(_map_type(typ[:3]))
    if not t.columns:
        raise SqlScriptError(f"列がありません: {name}")
    tables[name] = t


def _literal(part: list[tuple[str, str]]) -> str | None:
    if len(part) == 1:
        kind, v = part[0]
        if kind == "string":
            return v[1:-1].replace("''", "'")
        if kind == "number":
            return v
        if kind == "ident" and v.upper() == "NULL":
            return None
    if len(part) == 2 and part[0][1].upper() in ("DATE", "TIMESTAMP") \
            and part[1][0] == "string":
        return part[1][1][1:-1]
    if len(part) >= 4 and part[0][1].upper() in ("TO_DATE", "TO_TIMESTAMP") \
            and part[1] == ("punct", "(") and part[2][0] == "string":
        return part[2][1][1:-1]
    raise SqlScriptError(f"値はリテラルだけを受けます: {' '.join(v for _, v in part)[:60]}")


def _insert(stmt, tables: dict[str, ParsedTable]) -> None:
    name = _ident(stmt[2])
    t = tables.get(name)
    if t is None:
        raise SqlScriptError(f"CREATE TABLE の無い表への INSERT です: {name}")
    i = 3
    cols = t.columns
    if stmt[i] == ("punct", "("):
        parts, end = _split_parens(stmt, i)
        cols = [_ident(p[0]) for p in parts]
        unknown = [c for c in cols if c not in t.columns]
        if unknown:
            raise SqlScriptError(f"{name} に無い列です: {unknown}")
        i = end + 1
    if i >= len(stmt) or stmt[i][1].upper() != "VALUES":
        raise SqlScriptError("INSERT は VALUES だけを受けます(INSERT ... SELECT は不可)")
    i += 1
    while i < len(stmt):
        parts, end = _split_parens(stmt, i)
        if len(parts) != len(cols):
            raise SqlScriptError(f"{name} の列数と値の数が合いません")
        values = dict(zip(cols, (_literal(p) for p in parts), strict=True))
        t.rows.append([values.get(c) for c in t.columns])
        i = end + 1
        if i < len(stmt) and stmt[i] == ("punct", ","):
            i += 1


def _comment(stmt, tables: dict[str, ParsedTable]) -> bool:
    """COMMENT ON TABLE x IS '...' は表の説明として取っておく。列コメントは読み捨てる。"""
    w = _words(stmt, 3)
    if w[2:3] == ["TABLE"] and len(stmt) >= 6 and stmt[-1][0] == "string":
        name = _ident(stmt[3])
        if name in tables:
            tables[name].comment = stmt[-1][1][1:-1].replace("''", "'")
            return True
    return False


def parse(text: str) -> ParsedScript:
    tables: dict[str, ParsedTable] = {}
    skipped: list[str] = []
    for n, stmt in enumerate(_statements(text), start=1):
        w = _words(stmt, 3)
        try:
            if w[:2] == ["CREATE", "TABLE"]:
                _create_table(stmt, tables)
            elif w[:2] == ["INSERT", "INTO"]:
                _insert(stmt, tables)
            elif w[:2] == ["COMMENT", "ON"]:
                if not _comment(stmt, tables):
                    skipped.append(f"#{n} {_preview(stmt)}(列コメントは取り込みません)")
            elif w[:1] in (["COMMIT"], ["SET"], ["PROMPT"]):
                continue
            else:
                raise SqlScriptError(
                    "受け付けない文です(CREATE TABLE / INSERT / COMMENT ON だけを受けます)"
                )
        except SqlScriptError as e:
            raise SqlScriptError(f"{n} 文目「{_preview(stmt)}」: {e}") from None
        except IndexError:
            raise SqlScriptError(f"{n} 文目「{_preview(stmt)}」: 文が途中で終わっています") \
                from None
    if not tables:
        raise SqlScriptError("CREATE TABLE がありません")
    return ParsedScript(tables=tables, skipped=skipped)


def _norm(typ: str, v: str | None) -> str:
    """DATE / TIMESTAMP の値を ISO 形式に寄せる(投入側は fromisoformat で読む)。"""
    if v is None:
        return ""
    if typ in ("DATE", "TIMESTAMP"):
        iso = v.strip().replace("/", "-")
        return iso[:10] if typ == "DATE" else iso
    return v


def to_csv(t: ParsedTable) -> bytes:
    """データセット投入用の CSV にする。"""
    import csv
    import io

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(t.columns)
    for r in t.rows:
        w.writerow([_norm(typ, v) for typ, v in zip(t.types, r, strict=True)])
    return buf.getvalue().encode("utf-8")
