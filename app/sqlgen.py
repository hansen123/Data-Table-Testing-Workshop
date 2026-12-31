"""SQL 生成原语：标识符引用、字面量、伪表、断言契约包装。

这些函数原先各有一份在 mock_engine 和 readonly_sql 里，且 readonly_sql 反向
从 mock_engine 导入。现在收敛到只依赖 dialect 的一层，两个生成器都从这里取：
依赖方向固定为 mock_engine / readonly_sql → sqlgen，不再互相引用。
"""
from __future__ import annotations

from .tolerance import Tolerance


#: 常见 SQL 保留字。这些列名不加引号会拼出非法 SQL（Oracle 的 LEVEL/DATE 尤其常见）。
RESERVED = frozenset({
    "ACCESS", "CHECK", "CLOSE", "COLUMN", "COMMENT", "CONSTRAINT", "DATE",
    "DEFAULT", "END", "FALSE", "FOREIGN", "GROUP", "INDEX", "KEY", "LEVEL",
    "MODE", "NULL", "NUMBER", "OPEN", "ORDER", "PERCENT", "PRIMARY", "PUBLIC",
    "RANGE", "REFERENCES", "RESOURCE", "ROLE", "ROW", "ROWS", "SESSION", "SIZE",
    "START", "TABLE", "TIME", "TIMESTAMP", "TRUE", "TYPE", "UNIQUE", "USER",
    "VALUE",
})


def quote(name: str, dialect: str) -> str:
    """标识符引用：保留字加引号，其余按方言决定大小写。

    Oracle/达梦：保留字用双引号并转大写（未加引号建的表列名本来就是大写）；
    MySQL/Hive：保留字用反引号，其余原样；
    PostgreSQL：保留字用双引号保留原大小写（PG 对未加引号的标识符折叠为小写）。
    """
    up = (name or "").upper()
    if up in RESERVED:
        if dialect in ("mysql", "hive"):
            return f"`{name}`"
        if dialect == "postgresql":
            return f'"{name}"'
        if dialect in ("oracle", "dm"):
            return f'"{up}"'
        return f'"{name}"'
    if dialect in ("mysql", "hive"):
        return name
    return up


def literal(v, kind: str, dialect: str) -> str:
    if v is None:
        return "NULL"
    if kind == "number":
        return str(v)
    if kind == "date":
        return f"DATE '{v}'" if dialect in ("oracle", "dm") else f"'{v}'"
    s = str(v).replace("'", "''")
    return f"'{s}'"


def dual(dialect: str) -> str:
    return " FROM DUAL" if dialect in ("oracle", "dm") else ""


def contract_wrap(actual_expr: str, expected_expr: str, dialect: str,
                  tol: Tolerance) -> str:
    """统一断言契约：一行三列 actual / expected / verdict。

    容差条件只从 Tolerance 生成，禁止在这里写第二套阈值；
    tol 缺失时直接报错，而不是退化成 ABS(...) < 0.01。
    """
    if tol is None:
        raise ValueError("生成断言 SQL 必须提供 Tolerance")
    cond = tol.sql_condition("t.actual", "t.expected")
    return (
        f"SELECT t.actual, t.expected,\n"
        f"       CASE WHEN {cond} THEN 'PASS' ELSE 'FAIL' END AS verdict\n"
        f"FROM (\n"
        f"  SELECT\n"
        f"    ({actual_expr}) AS actual,\n"
        f"    ({expected_expr}) AS expected\n"
        f"  {dual(dialect)}\n"
        f") t;"
    )
