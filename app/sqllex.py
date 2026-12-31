"""SQL 词法预处理（全仓唯一实现）。

为什么必须收敛到一处：
之前至少四份实现（readonly_sql._code_only、sqlguard.split_sql/_strip_literals、
audit._strip_noise、pipeline 的正则、dialect.lint），各自处理的语法不同：
一份认 dollar-quote，另一份不认；一份剥双引号标识符，另一份保留。
结果是"生成侧认为干净、审计侧认为脏"，或者反过来的误杀。

这里只做三件事：
1. 把注释、字符串字面量抹成空格（可选保留带引号标识符，供表名提取用）；
2. 按分号切语句（正确跳过字符串/注释/dollar-quote 里的分号）；
3. 在"只剩代码"的文本上做关键字与表名匹配。

不做 SQL 解析器：这套工具只需要"够用的词法边界"，不需要完整 AST。
"""
from __future__ import annotations

import re

#: 写操作/改配置关键字（只读校验与策略判断共用一份）
WRITE_KEYWORDS = (
    "INSERT", "UPDATE", "DELETE", "MERGE", "UPSERT",
    "DROP", "TRUNCATE", "ALTER", "CREATE", "RENAME",
    "GRANT", "REVOKE", "CALL", "EXEC", "EXECUTE",
    "COMMIT", "ROLLBACK",
    "INTO", "COPY", "LOCK", "SET", "ATTACH", "DETACH", "PRAGMA", "VACUUM",
)

#: 伪表/系统表：不是业务对象，表名校验时应排除
PSEUDO_TABLES = frozenset({
    "DUAL", "SYSIBM.SYSDUMMY1", "V$VERSION", "SYSTABLES", "SQLITE_MASTER",
})

_DOLLAR_TAG_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")

#: 字符串里反斜杠算转义的方言。标准 SQL（Oracle/PG/SQLite/达梦）里 \' 不是转义，
#: 若按 MySQL 规则扫，字符串边界错位会把后面的写语句吞进"字符串"里漏检。
#: 未知方言按标准 SQL 处理：宁可多拦（误报），不可漏拦。
_BACKSLASH_ESC = frozenset({"mysql", "hive", "mariadb"})
#: dollar-quote 只有 PostgreSQL 有；其他方言里 $tag$ 不是引号。
_DOLLAR_QUOTE = frozenset({"postgresql"})

#: 藏在 SELECT 里的危险函数：函数名本身是代码，参数里的写语句被字符串剥掉后
#: 关键字扫描看不见，必须按函数名拦。只读核查一律拒绝。
DANGEROUS_FUNCTIONS = (
    "DBLINK_EXEC", "DBLINK_SEND_QUERY", "LO_IMPORT", "LO_EXPORT",
    "PG_READ_FILE", "PG_READ_BINARY_FILE", "PG_LS_DIR", "PG_EXECUTE_SERVER_PROGRAM",
    "LOAD_FILE", "SYS_EXEC", "SYS_EVAL",
    "UTL_FILE", "UTL_HTTP", "UTL_TCP", "HTTPURITYPE",
    "DBMS_SCHEDULER", "DBMS_JOB", "DBMS_XMLGEN", "DBMS_PIPE",
)


def _scan(sql: str, *, keep_identifiers: bool, dialect: str = "") -> str:
    """单遍扫描：注释/字符串→空格，带引号标识符按需保留。"""
    d = (dialect or "").lower()
    backslash = d in _BACKSLASH_ESC
    dollar = d in _DOLLAR_QUOTE
    out: list[str] = []
    i, n = 0, len(sql or "")
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue

        if ch == "/" and nxt == "*":
            i += 2
            while i < n and not (sql[i] == "*" and i + 1 < n and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
            continue

        if ch == "'":
            i += 1
            while i < n:
                if backslash and sql[i] == "\\" and i + 1 < n:   # MySQL 反斜杠转义
                    i += 2
                    continue
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":   # '' 转义
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" ")
            continue

        if ch == "$" and dollar:
            m = _DOLLAR_TAG_RE.match(sql, i)
            if m:
                tag = m.group(0)
                end = sql.find(tag, m.end())
                if end != -1:
                    i = end + len(tag)
                    out.append(" ")
                    continue
            out.append(ch)
            i += 1
            continue

        if ch in ('"', "`", "["):
            close = "]" if ch == "[" else ch
            j = i + 1
            while j < n:
                if sql[j] == close:
                    if close != "]" and j + 1 < n and sql[j + 1] == close:
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j] if keep_identifiers else " ")
            i = j
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def code_only(sql: str, *, keep_identifiers: bool = False, dialect: str = "") -> str:
    """只保留可执行代码；字符串、注释、dollar-quote 全部抹成空格。

    keep_identifiers=True 时保留 "X" / `X` / [X]，供表名/字段名提取使用。
    dialect 决定字符串转义规则，安全校验必须传实际执行方言。
    """
    return _scan(sql, keep_identifiers=keep_identifiers, dialect=dialect)


def strip_literals(sql: str, dialect: str = "") -> str:
    """去掉字符串与注释，保留带引号标识符（表名提取/字段名核对用）。"""
    return _scan(sql, keep_identifiers=True, dialect=dialect)


def split_statements(sql: str, dialect: str = "") -> list[str]:
    """按分号切语句，忽略字符串/注释/dollar-quote 里的分号。

    返回的语句保留原始大小写与引号（执行器要原样执行），但已经去掉注释。
    """
    if not sql:
        return []
    d = (dialect or "").lower()
    backslash = d in _BACKSLASH_ESC
    dollar = d in _DOLLAR_QUOTE
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    in_str = in_line = in_block = False
    dollar_tag = ""

    while i < n:
        if dollar_tag:
            if sql.startswith(dollar_tag, i):
                buf.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = ""
            else:
                buf.append(sql[i])
                i += 1
            continue
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if in_line:
            if ch == "\n":
                in_line = False
                buf.append(ch)
            i += 1
            continue
        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
                i += 2
                continue
            i += 1
            continue
        if in_str:
            buf.append(ch)
            if backslash and ch == "\\" and i + 1 < n:   # 反斜杠转义：原样带上下一个字符
                buf.append(nxt)
                i += 2
                continue
            if ch == "'":
                if nxt == "'":
                    buf.append(nxt)
                    i += 2
                    continue
                in_str = False
            i += 1
            continue

        if ch == "-" and nxt == "-":
            in_line = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block = True
            i += 2
            continue
        if ch == "'":
            in_str = True
            buf.append(ch)
            i += 1
            continue
        if ch == "$" and dollar:
            m = _DOLLAR_TAG_RE.match(sql, i)
            if m:
                dollar_tag = m.group(0)
                buf.append(sql[i:m.end()])
                i = m.end()
                continue
        if ch == ";":
            s = "".join(buf).strip()
            if s:
                out.append(s)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


_QUOTED = r'(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$#]*)'
_TABLE_RE = re.compile(
    rf"\b(?:FROM|JOIN)\s+({_QUOTED}(?:\s*\.\s*{_QUOTED})*)", re.I)
_CTE_RE = re.compile(
    rf"(?:WITH\b|,)\s*({_QUOTED})\s*(?:\([^)]*\)\s*)?AS\s*\(", re.I)


def _norm_name(raw: str) -> str:
    parts = [p.strip().strip('"`[]') for p in raw.split(".")]
    return ".".join(p.upper() for p in parts if p)


def tables_in_sql(sql: str, dialect: str = "") -> set[str]:
    """FROM / JOIN 里读取的物理表名（排除 CTE、伪表、表函数）。"""
    body = strip_literals(sql or "", dialect)
    ctes = {_norm_name(m.group(1)) for m in _CTE_RE.finditer(body)}
    found: set[str] = set()
    for m in _TABLE_RE.finditer(body):
        if body[m.end():m.end() + 2].lstrip().startswith("("):
            continue                       # FROM generate_series(...)
        name = _norm_name(m.group(1))
        if not name:
            continue
        if name not in PSEUDO_TABLES and name.rsplit(".", 1)[-1] not in PSEUDO_TABLES:
            if name not in ctes and name.rsplit(".", 1)[-1] not in ctes:
                found.add(name)
    return found


def find_keywords(sql: str, keywords, dialect: str = "") -> list[str]:
    """在"只剩代码"的文本里找关键字，返回命中的关键字（保持传入顺序）。"""
    if not sql:
        return []
    code = code_only(sql, dialect=dialect).upper()
    hits: list[str] = []
    for kw in keywords:
        if re.search(rf"\b{re.escape(kw)}\b", code):
            hits.append(kw)
    return hits


def find_dangerous_functions(sql: str, dialect: str = "") -> list[str]:
    """找藏在查询里的危险函数调用（dblink_exec/lo_import/UTL_FILE 等）。

    它们的写操作在字符串参数里，关键字扫描看不见，只能按函数名拦。
    """
    if not sql:
        return []
    code = code_only(sql, dialect=dialect).upper()
    # 兼容 Oracle 包调用写法：UTL_FILE.FOPEN(...) / DBMS_JOB.SUBMIT(...)
    return [f for f in DANGEROUS_FUNCTIONS
            if re.search(rf"\b{f}\b\s*(?:\.\s*[A-Za-z_]\w*\s*)?\(", code)]


def first_keyword(sql: str, dialect: str = "") -> str:
    """语句的首个关键字（大写）；用于"是否只读查询"这类粗判。"""
    code = code_only(sql, dialect=dialect).strip()
    m = re.match(r"[A-Za-z]+", code)
    return m.group(0).upper() if m else ""
