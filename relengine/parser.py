"""极简 SQL 分词/解析器，只支持演示所需子集。

支持语句：
  BEGIN [WORK] / COMMIT [WORK] / ROLLBACK [WORK]
  SET CONSTRAINTS { ALL | 约束名 } { IMMEDIATE | DEFERRED }
  INSERT INTO 表 [(列,...)] VALUES (值,...)
  UPDATE 表 SET 列=值,... [WHERE 列=值 [AND ...]]
  DELETE FROM 表 [WHERE 列=值 [AND ...]]
  SELECT * FROM 表 [WHERE 列=值 [AND ...]]

值：整数、带单引号字符串（'' 转义）、NULL。标识符与关键字大小写不敏感，
字符串值保持原样。
"""

from dataclasses import dataclass, field
from typing import Any

class SQLSyntaxError(Exception):
    pass


@dataclass
class Parsed:
    verb: str
    table: str | None = None
    columns: list[str] = field(default_factory=list)
    values: list[Any] = field(default_factory=list)
    assignments: list[tuple[str, Any]] = field(default_factory=list)
    where: list[tuple[str, Any]] = field(default_factory=list)
    target: str | None = None        # SET CONSTRAINTS 的 ALL / 约束名
    mode: str | None = None          # IMMEDIATE / DEFERRED


def _tokenize(sql: str) -> list[tuple[str, str]]:
    import re

    token_spec = [
        ("STRING", r"'(?:[^']|'')*'"),
        ("NUMBER", r"-?\d+"),
        ("IDENT", r"[A-Za-z_][A-Za-z0-9_]*"),
        ("STAR", r"\*"),
        ("EQ", r"="),
        ("COMMA", r","),
        ("LPAREN", r"\("),
        ("RPAREN", r"\)"),
        ("SKIP", r"[ \t\r\n]+"),
    ]
    pattern = "|".join(f"(?P<{name}>{body})" for name, body in token_spec)
    rx = re.compile(pattern)
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(sql):
        m = rx.match(sql, pos)
        if not m:
            raise SQLSyntaxError(f"无法解析的字符：{sql[pos:pos + 20]!r}")
        kind = m.lastgroup
        text = m.group()
        pos = m.end()
        if kind == "SKIP":
            continue
        tokens.append((kind, text))
    return tokens


def _unquote(s: str) -> str:
    return s[1:-1].replace("''", "'")


class _Cursor:
    def __init__(self, tokens):
        self.toks = tokens
        self.i = 0

    def peek(self, offset=0):
        j = self.i + offset
        return self.toks[j] if j < len(self.toks) else (None, None)

    def next(self):
        t = self.peek()
        self.i += 1
        return t

    def eat_kw(self, *kw):
        kind, text = self.peek()
        if kind == "IDENT" and text.upper() in kw:
            self.i += 1
            return text.upper()
        raise SQLSyntaxError(f"期望关键字 {kw}，实际得到 {text!r}")

    def eat_ident(self):
        kind, text = self.next()
        if kind != "IDENT":
            raise SQLSyntaxError(f"期望标识符，实际得到 {text!r}")
        return text.lower()

    def eat_punct(self, punct):
        kind, text = self.next()
        if text != punct:
            raise SQLSyntaxError(f"期望 {punct}，实际得到 {text!r}")

    def value(self):
        kind, text = self.next()
        if kind == "NUMBER":
            return int(text)
        if kind == "STRING":
            return _unquote(text)
        if kind == "IDENT" and text.upper() == "NULL":
            return None
        raise SQLSyntaxError(f"期望值，实际得到 {text!r}")

    def end(self):
        if self.i != len(self.toks):
            raise SQLSyntaxError(f"语句尾部有多余 token：{self.toks[self.i:]}")


def parse(sql: str) -> Parsed:
    toks = _tokenize(sql.rstrip(";").strip())
    if not toks:
        raise SQLSyntaxError("空语句")
    cur = _Cursor(toks)
    head = cur.eat_kw(
        "BEGIN", "COMMIT", "ROLLBACK", "SET", "INSERT", "UPDATE", "DELETE", "SELECT"
    )
    p = Parsed(verb=head)

    if head in ("BEGIN", "COMMIT", "ROLLBACK"):
        if cur.peek()[1] and cur.peek()[1].upper() == "WORK":
            cur.next()
        cur.end()
        return p

    if head == "SET":
        cur.eat_kw("CONSTRAINTS")
        kind, text = cur.next()
        if kind != "IDENT":
            raise SQLSyntaxError("SET CONSTRAINTS 后应为 ALL 或约束名")
        p.target = text.upper() if text.upper() == "ALL" else text.lower()
        p.mode = cur.eat_kw("IMMEDIATE", "DEFERRED")
        cur.end()
        return p

    if head == "INSERT":
        cur.eat_kw("INTO")
        p.table = cur.eat_ident()
        if cur.peek()[0] == "LPAREN":
            cur.next()
            while True:
                p.columns.append(cur.eat_ident())
                if cur.peek()[0] == "COMMA":
                    cur.next()
                    continue
                cur.eat_punct(")")
                break
        cur.eat_kw("VALUES")
        cur.eat_punct("(")
        while True:
            p.values.append(cur.value())
            if cur.peek()[0] == "COMMA":
                cur.next()
                continue
            cur.eat_punct(")")
            break
        cur.end()
        return p

    if head == "UPDATE":
        p.table = cur.eat_ident()
        cur.eat_kw("SET")
        while True:
            col = cur.eat_ident()
            cur.eat_punct("=")
            p.assignments.append((col, cur.value()))
            if cur.peek()[0] == "COMMA":
                cur.next()
                continue
            break
        _parse_where(cur, p)
        return p

    if head == "DELETE":
        cur.eat_kw("FROM")
        p.table = cur.eat_ident()
        _parse_where(cur, p)
        return p

    # SELECT * FROM t [WHERE ...]
    if cur.next()[0] != "STAR":
        raise SQLSyntaxError("本解析器只支持 SELECT *")
    cur.eat_kw("FROM")
    p.table = cur.eat_ident()
    _parse_where(cur, p)
    return p


def _parse_where(cur: _Cursor, p: Parsed):
    if cur.peek()[1] is None:
        cur.end()
        return
    cur.eat_kw("WHERE")
    while True:
        col = cur.eat_ident()
        cur.eat_punct("=")
        p.where.append((col, cur.value()))
        if cur.peek()[1] and cur.peek()[1].upper() == "AND":
            cur.next()
            continue
        break
    cur.end()
