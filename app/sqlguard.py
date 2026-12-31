"""SQL 静态安全闸门。

为什么必须有这一层：
这个工具要连真库执行生成的 SQL，而 SQL 是模型产出的 —— 模型完全可能写出
"顺手清理一下"的 DELETE 不带 WHERE，或者一条 DROP TABLE。
在银行环境里，一次这样的执行就是事故。所以执行前必须过静态检查，
而不是指望 prompt 里写了几句"不要删表"。

分级原则：
- block：直接拒绝，不给执行机会（整表删除、权限变更、DDL 结构破坏）
- warn：允许但回传给前端提示（DROP TABLE 在 Hive 造数清理里是合理操作）
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import sqllex


@dataclass
class GuardResult:
    blocked: bool = False
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    statements: list[str] = field(default_factory=list)


def split_sql(sql: str, dialect: str = "") -> list[str]:
    """按分号切语句（实现统一到 sqllex.split_statements）。"""
    return sqllex.split_statements(sql, dialect)


def _strip_literals(sql: str, dialect: str = "") -> str:
    """去掉字符串与注释、保留引号标识符（实现统一到 sqllex）。"""
    return sqllex.strip_literals(sql, dialect)


def _top_level(sql: str, dialect: str = "") -> str:
    """剥掉括号内容（子查询、函数参数），只留顶层骨架。

    整句搜 WHERE 会把 `UPDATE t SET x=(SELECT ... WHERE ...)` 里的子查询条件
    当成顶层条件放行 —— 那实际是一次整表更新。
    """
    code = sqllex.code_only(sql, dialect=dialect)
    while True:
        stripped = re.sub(r"\([^()]*\)", " ", code)
        if stripped == code:
            return code
        code = stripped


def _has_where(sql: str, dialect: str = "") -> bool:
    return re.search(r"\bWHERE\b", _top_level(sql, dialect), re.IGNORECASE) is not None


_BLOCK_PATTERNS: list[tuple[str, str]] = [
    (r"\bDROP\s+(DATABASE|SCHEMA)\b", "禁止删除数据库/模式"),
    (r"\bTRUNCATE\s+TABLE\b", "禁止 TRUNCATE 清表"),
    (r"\bTRUNCATE\s+\w", "禁止 TRUNCATE 清表"),
    (r"\bGRANT\b|\bREVOKE\b", "禁止权限变更"),
    (r"\bALTER\s+SYSTEM\b", "禁止修改数据库系统参数"),
    (r"\bSHUTDOWN\b", "禁止关闭数据库"),
    (r"\bCREATE\s+USER\b|\bALTER\s+USER\b|\bDROP\s+USER\b", "禁止用户管理操作"),
    (r"\bINSERT\s+INTO\s+\S+\s+SELECT\b.*\bFROM\s+\S+\s*;?\s*$", None),  # 占位，下面单独判断
]
_BLOCK_PATTERNS = [(p, msg) for p, msg in _BLOCK_PATTERNS if msg]

_WARN_PATTERNS: list[tuple[str, str]] = [
    (r"\bDROP\s+TABLE\b", "包含 DROP TABLE：会删除整张表，仅测试库可用"),
    (r"\bDELETE\s+FROM\b", "包含 DELETE：确认 WHERE 条件精确命中造数行，不要误删业务数据"),
    (r"\bCREATE\s+(OR\s+REPLACE\s+)?TABLE\b", "包含建表语句：会在目标库留下对象"),
    (r"\bUPDATE\s+\w", "包含 UPDATE：确认影响行数符合预期"),
]


_DML_HEADS = {"INSERT", "UPDATE", "DELETE", "MERGE", "REPLACE", "UPSERT"}

#: `WHERE 1=1` 这类恒真条件等于没有 WHERE
_TRIVIAL_WHERE_RE = re.compile(
    r"\bWHERE\s+(?:1\s*=\s*1|'1'\s*=\s*'1'|TRUE\b)\s*(?:ORDER\b|LIMIT\b|;|$)",
    re.I)
_DDL_HEADS = {"CREATE", "ALTER", "DROP", "TRUNCATE", "RENAME", "COMMENT"}
_READONLY_HEADS = {"SELECT", "WITH"}
#: allow_dml=False 时可放行的只读类语句头（SELECT/WITH 还需进一步扫描）
_QUERY_HEADS = {"SELECT", "WITH", "EXPLAIN", "SHOW", "DESCRIBE", "DESC",
                "VALUES", "TABLE"}


def inspect(sql: str, *, allow_dml: bool = True, allow_ddl: bool = False,
            allow_drop_table: bool = False, readonly: bool = False,
            dialect: str = "") -> GuardResult:
    """检查一段（可能多语句的）SQL。

    策略默认是"安全"的：DDL 与 DROP TABLE 默认禁止。造数模式需要 DDL 时，
    必须由调用方显式传入 allow_ddl=True（service 从 DG_ALLOW_DDL 读取并注入），
    而不是像以前那样靠函数默认参数就放开了。
    dialect 传实际执行方言，字符串转义/dollar-quote 按方言判定。
    """
    res = GuardResult()
    stmts = split_sql(sql or "", dialect)
    res.statements = stmts

    for s in stmts:
        bare = _strip_literals(s, dialect)
        head = sqllex.first_keyword(s, dialect)
        reason: str | None = None

        if readonly:
            # 只读模式：先看首关键字，再扫一遍整句的写关键字，
            # 防 `WITH x AS (SELECT ...) DELETE FROM t` 这种绕过。
            if head not in _READONLY_HEADS:
                reason = f"只读模式只允许 SELECT/WITH（当前 {head or '未知'} 语句）"
            else:
                hits = sqllex.find_keywords(s, sqllex.WRITE_KEYWORDS, dialect)
                hits += [f for f in sqllex.find_dangerous_functions(s, dialect)
                         if f not in hits]
                if hits:
                    reason = "只读模式检测到写操作关键字/危险函数：" + "、".join(hits)

        if reason is None and head in _DML_HEADS and not allow_dml:
            reason = f"当前策略禁止 DML（{head}）"
        # allow_dml=False 不能只看语句头：WITH ... DELETE、SELECT ... FOR UPDATE、
        # LOAD DATA / CALL / SET 等语句头不是 DML 关键字，实际却在写库或加锁。
        if reason is None and not allow_dml:
            if head == "WITH":
                hits = sqllex.find_keywords(s, sqllex.WRITE_KEYWORDS, dialect)
                if hits:
                    reason = "当前策略禁止 DML（WITH 语句内含写操作：" + "、".join(hits) + "）"
            elif head == "SELECT":
                if re.search(r"\bFOR\s+(?:NO\s+KEY\s+)?(?:UPDATE|KEY\s+SHARE|SHARE)\b",
                             bare, re.I):
                    reason = "当前策略禁止 DML（SELECT ... FOR UPDATE 具有写/加锁语义）"
                elif re.search(r"\bSELECT\b[\s\S]*\bINTO\b", bare, re.I):
                    reason = "当前策略禁止 DML（SELECT ... INTO 会写表）"
            elif head not in _QUERY_HEADS and head not in _DDL_HEADS:
                # LOAD / CALL / EXEC / SET / COPY / LOCK / PRAGMA / ATTACH / VACUUM ...
                reason = f"当前策略禁止非查询语句（{head or '未知'}）"
        if reason is None and head in _DDL_HEADS and not allow_ddl:
            reason = f"当前策略禁止 DDL（{head}）；如确需在测试库建/改对象，请设置 DG_ALLOW_DDL=true"
        if reason is None and re.search(r"\bDROP\s+TABLE\b", bare, re.I) and not allow_drop_table:
            reason = "当前策略禁止 DROP TABLE（会删除整张表）"
        if reason is None and re.search(r"\bSELECT\b[\s\S]*\bINTO\b", bare, re.I) and not allow_ddl:
            reason = "当前策略禁止 SELECT ... INTO（会写表）"

        # 无 WHERE 的整表改写：DELETE/UPDATE 对称处理，不依赖"表名后必须紧跟分号"的正则
        if reason is None:
            if head in ("DELETE", "UPDATE"):
                if not _has_where(bare, dialect):
                    reason = ("禁止无条件 DELETE（整表清空）" if head == "DELETE"
                              else "禁止无 WHERE 的 UPDATE（整表更新）")
                elif _TRIVIAL_WHERE_RE.search(_top_level(bare, dialect)):
                    reason = ("禁止伪条件 DELETE（WHERE 恒为真，等同整表清空）"
                              if head == "DELETE"
                              else "禁止伪条件 UPDATE（WHERE 恒为真，等同整表更新）")

        if reason:
            res.blocked = True
            res.reasons.append(f"{reason}：{_short(s)}")

        for pat, msg in _BLOCK_PATTERNS:
            if re.search(pat, bare, re.IGNORECASE | re.S):
                res.blocked = True
                res.reasons.append(f"{msg}：{_short(s)}")

        for pat, msg in _WARN_PATTERNS:
            if re.search(pat, bare, re.IGNORECASE | re.S):
                if msg not in res.warnings:
                    res.warnings.append(msg)
                break

    # 去重保序
    res.reasons = list(dict.fromkeys(res.reasons))
    res.warnings = list(dict.fromkeys(res.warnings))
    return res


def _short(s: str, n: int = 120) -> str:
    one = " ".join(s.split())
    return one if len(one) <= n else one[:n] + "…"


def check_dsn_host(dsn: str, allowed: list[str]) -> tuple[bool, str]:
    """连接串主机白名单校验。

    工具不应该成为"任意库的万能客户端"。默认只放行 localhost，
    要连测试库必须在配置里显式加主机名。
    """
    if not dsn:
        return False, "连接串为空"
    if dsn.startswith("sqlite"):
        # SQLite 必须锁死到内置演示库。不校验路径等于给了任意本地文件读写能力 ——
        # 执行器会 DELETE / INSERT，打中应用自己的 app.db 就是一次数据毁灭。
        import os

        from .config import DATA_DIR
        demo_path = os.path.abspath(str(DATA_DIR / "demo.db"))
        raw = dsn.split("///", 1)[-1]
        target = os.path.abspath(raw)
        if target == demo_path:
            return True, ""
        return False, f"SQLite 只允许连接内置演示库（{demo_path}）"
    from . import dbconn
    host = dbconn.parse_host(dsn)
    if not host:
        return False, "无法从连接串解析主机名"
    # 查询参数里的 host/server 会覆盖 URL 主机（驱动 connect_args），
    # 白名单校验的 host 和实际连的 host 必须是同一个
    try:
        from sqlalchemy.engine import make_url
        query = make_url(dsn).query
        if any(k.lower() in ("host", "hostname", "server", "address") for k in query):
            return False, "连接串查询参数不允许覆盖主机（host/server）"
    except Exception:
        return False, "连接串无法解析"
    if host in ("localhost", "127.0.0.1", "::1"):
        return True, ""
    if allowed and host in [h.lower() for h in allowed]:
        return True, ""
    return False, f"主机 {host} 不在白名单内（当前允许：{', '.join(allowed) or '仅 localhost'}）"
