"""只读核查 SQL 生成。

场景：口径文档改完，要在已有数据上回归验证加工结果是否仍符合口径。
这种场景下**不允许任何增删改** —— 造数既慢（每次都要重建一批数据），
又危险（脚本一旦连错库就是生产事故），而且测的其实是"造出来的数"
而不是"真实数据加工得对不对"。

所以这一套断言全部建立在「在现有数据上查异常」的思路：
    违规条数应为 0 / 差额应为 0 / 重复数应为 0
期望值恒为 0，不需要预知数据长什么样。

与 mock_engine 的区别：
    mock_engine  → 造数 + 断言（测试库做边界测试时用）
    readonly_sql → 纯查询核查（默认，口径回归验证用）
"""
from __future__ import annotations

import re

from . import schema_probe as probes, sqlgen, sqllex
from .ddl import Column, Table

#: 只读脚本里绝对不允许出现的关键字。生成后与执行前各校验一次，
#: 双保险 —— 生成逻辑出 bug 时，执行器这一层要能兜住。
#: INTO 覆盖 SELECT ... INTO / SELECT ... INTO OUTFILE；COPY/LOCK/ATTACH 是
#: 各家的写库或改配置语句，同样不能出现在只读核查里。
#: 只读脚本里绝对不允许出现的关键字。定义在 sqllex，执行器/导出/审计共用同一份。
FORBIDDEN_KEYWORDS = sqllex.WRITE_KEYWORDS


def _code_only(sql: str) -> str:
    """兼容旧调用：只保留可执行代码（实现已统一到 sqllex）。"""
    return sqllex.code_only(sql)


def find_forbidden(sql: str, dialect: str = "") -> list[str]:
    """找出 SQL 里出现的非查询关键字与危险函数。返回命中列表（空 = 干净）。

    必须剥掉注释和字符串字面量再判断：注释里写"不要 DELETE 数据"
    不该被拦，字符串值 'DELETE' 也不是语句。
    dialect 必须传实际执行方言：字符串转义规则按方言不同，
    按错的方言剥字面量会把写语句吞进"字符串"里漏检。
    """
    hits = sqllex.find_keywords(sql, FORBIDDEN_KEYWORDS, dialect)
    for fn in sqllex.find_dangerous_functions(sql, dialect):
        if fn not in hits:
            hits.append(fn)
    return hits


SCRIPT_FIELDS = ("setup_sql", "act_sql", "assert_sql", "teardown_sql")


def project_violations(project) -> list[str]:
    """只读项目里全部脚本的非查询命中，按用例汇总。

    导出、交付、执行三个出口共用：只要有一处漏改，只读承诺就是假的。
    """
    bad: list[str] = []
    dialect = getattr(project, "dialect", "") or ""
    for fp in getattr(project, "points", []) or []:
        for c in fp.cases:
            sc = getattr(c, "script", None)
            if not sc:
                continue
            hits: list[str] = []
            for fld in SCRIPT_FIELDS:
                for kw in find_forbidden(getattr(sc, fld, "") or "", dialect):
                    if kw not in hits:
                        hits.append(kw)
            if hits:
                bad.append(f"{c.case_code}（{'、'.join(hits)}）")
    return bad


def _q(name: str, dialect: str) -> str:
    return sqlgen.quote(name, dialect)


def _lit(v, kind: str, dialect: str) -> str:
    return sqlgen.literal(v, kind, dialect)


def _dual(dialect: str) -> str:
    return sqlgen.dual(dialect)


def _wrap(actual_expr: str, expected_expr: str, dialect: str, tol) -> str:
    """统一契约：一行三列 actual / expected / verdict（实现统一在 sqlgen）。"""
    return sqlgen.contract_wrap(actual_expr, expected_expr, dialect, tol)


def _tn(t: Table, dialect: str) -> str:
    return _q(t.full_name, dialect)


# ---------------------------------------------------------------- 各类核查

def _pk_cols(t: Table) -> list[Column]:
    return probes.pk_cols(t)


def _common_key(t: Table, src: Table | None) -> tuple[Column | None, Column | None]:
    return probes.common_key(t, src)


def _not_null(t: Table, dialect: str, tol) -> tuple[str, str, str] | None:
    """必填字段不能有空值。"""
    cols = [c for c in t.columns if not c.nullable]
    if not cols:
        return None
    cond = " OR ".join(f"{_q(c.name, dialect)} IS NULL" for c in cols)
    sql = _wrap(f"SELECT COUNT(*) FROM {_tn(t, dialect)} WHERE {cond}", "0", dialect, tol)
    shown = "、".join(c.name for c in cols[:4]) + ("…" if len(cols) > 4 else "")
    return sql, "0", f"必填字段 {shown} 不得为空，空值条数应为 0"


def _unique(t: Table, dialect: str, tol) -> tuple[str, str, str] | None:
    """主键/业务键不能重复。

    用 GROUP BY ... HAVING 而不是 COUNT(DISTINCT CONCAT(...))：
    多列拼接各家写法不同（Oracle 用 ||、MySQL 用 CONCAT），
    GROUP BY 是唯一在所有方言里都成立的写法。
    """
    keys = _pk_cols(t)
    if not keys:
        return None
    klist = ", ".join(_q(c.name, dialect) for c in keys)
    inner = (f"SELECT {klist} FROM {_tn(t, dialect)} "
             f"GROUP BY {klist} HAVING COUNT(*) > 1")
    sql = _wrap(f"SELECT COUNT(*) FROM ({inner}) d", "0", dialect, tol)
    return sql, "0", f"业务键（{'、'.join(c.name for c in keys)}）不得重复，重复组数应为 0"


def _domain(t: Table, dialect: str, tol) -> tuple[str, str, str] | None:
    """码值字段的取值必须在数据字典给定的值域内。"""
    checks = []
    shown = []
    for c in t.columns:
        if not c.domain_values:
            continue
        # 不再静默截断 40 个：银行码值表常见 60+ 个值，截断会把合法值判成越界。
        # 超过上限时宁可整条跳过并在说明里写明，也不生成一个"部分值域"的错误断言。
        limit = 200
        values = list(c.domain_values)
        if len(values) > limit:
            shown.append(f"{c.name}（值域 {len(values)} 个超过 {limit}，已跳过）")
            continue
        vals = ", ".join(_lit(v, "string", dialect) for v in values)
        checks.append(f"{_q(c.name, dialect)} NOT IN ({vals})")
        shown.append(c.name)
    if not checks:
        return None
    # 空值不算违规 —— 是否允许为空由 not_null 那条管
    cond = "(" + " OR ".join(checks) + ")"
    sql = _wrap(
        f"SELECT COUNT(*) FROM {_tn(t, dialect)} WHERE {cond}",
        "0", dialect, tol,
    )
    return sql, "0", (f"码值字段（{'、'.join(shown[:4])}{'…' if len(shown) > 4 else ''}）"
                      f"取值必须在数据字典值域内，越界条数应为 0（空值不在此列）")


def _timeliness(t: Table, dialect: str, tol) -> tuple[str, str, str] | None:
    """时序合法性：结束日期不得早于开始日期。"""
    start, end = probes.timeliness_cols(t)
    if start is None or end is None:
        return None
    cond = (f"{_q(end.name, dialect)} IS NOT NULL AND "
            f"{_q(start.name, dialect)} IS NOT NULL AND "
            f"{_q(end.name, dialect)} < {_q(start.name, dialect)}")
    sql = _wrap(f"SELECT COUNT(*) FROM {_tn(t, dialect)} WHERE {cond}", "0", dialect, tol)
    return sql, "0", f"时序：{end.name} 不得早于 {start.name}，逆序条数应为 0"


def _coverage(t: Table, src: Table | None, dialect: str, tol) -> tuple[str, str, str] | None:
    """孤儿数据检查：目标表的业务键必须来自源表，不能凭空多出来。

    为什么不是"源表键必须全部落表"：加工几乎都有过滤条件（销户账户不汇总、
    无效记录剔除），源表 100 个客户落表 80 个是正常的，按"全覆盖"判会天天误报。
    反过来，目标表出现源表没有的键，一定是加工逻辑出了问题（关联兜底造了假客户、
    或者拿错了源表），这个才值得报警。
    """
    if src is None:
        return None
    join_key, src_key = _common_key(t, src)
    if join_key is None or src_key is None:
        return None

    cond = (f"{_q(join_key.name, dialect)} NOT IN "
            f"(SELECT {_q(src_key.name, dialect)} FROM {_q(src.full_name, dialect)} "
            f"WHERE {_q(src_key.name, dialect)} IS NOT NULL)")
    sql = _wrap(
        f"SELECT COUNT(DISTINCT {_q(join_key.name, dialect)}) "
        f"FROM {_q(t.full_name, dialect)} WHERE {cond}",
        "0", dialect, tol,
    )
    return sql, "0", (f"孤儿数据：{t.name}.{join_key.name} 必须来自 {src.name}，"
                      f"源表中不存在的键数应为 0")


def _flag_col(t: Table) -> Column | None:
    return probes.flag_col(t)


def _named_flag_col(fp: dict, t: Table) -> Column | None:
    return probes.named_flag_col(fp, t)


def _pivot_cols(t: Table) -> tuple[Column | None, Column | None]:
    return probes.pivot_cols(t)


def _metric_code(fp: dict, code_col: Column | None) -> str:
    return probes.metric_code(fp, code_col)


def _direction(t: Table, src: Table | None, fp: dict, dialect: str,
               tol) -> tuple[str, str, str] | None:
    """打标方向：源表有记录则目标必须标记为 1，源表无记录的不得标记为 1。

    两侧都要查。只查目标表的话，"该标的没标"永远发现不了；
    只查源表的话，"凭空多出来的标记"永远发现不了。
    宽表按标记列，纵表按指标名 + 指标结果列。
    """
    if src is None:
        return None
    join_key, src_key = _common_key(t, src)
    if join_key is None or src_key is None:
        return None

    tn = _q(t.full_name, dialect)
    srn = _q(src.full_name, dialect)
    tkq = _q(join_key.name, dialect)
    skq = _q(src_key.name, dialect)
    src_keys = f"SELECT {skq} FROM {srn} WHERE {skq} IS NOT NULL"

    def wide(flag: Column) -> tuple[str, str, str]:
        fq = _q(flag.name, dialect)
        missing = (
            f"SELECT COUNT(*) FROM (SELECT DISTINCT {skq} FROM {srn} "
            f"WHERE {skq} IS NOT NULL) s "
            f"LEFT JOIN {tn} g ON g.{tkq} = s.{skq} "
            f"WHERE g.{tkq} IS NULL OR g.{fq} IS NULL OR g.{fq} <> 1"
        )
        orphan = (f"SELECT COUNT(*) FROM {tn} "
                  f"WHERE {fq} = 1 AND {tkq} NOT IN ({src_keys})")
        sql = _wrap(f"({missing}) + ({orphan})", "0", dialect, tol)
        return sql, "0", (f"打标方向：源表有记录的 {join_key.name} 在 {t.name}.{flag.name} 必须为 1，"
                          f"源表无记录的不得为 1，不一致条数应为 0；"
                          f"未含打标附加条件，有过滤时需在 SQL 中补 WHERE")

    # 逻辑里点名的标记列优先级最高：混合表里它才是本次指标对应的列
    named = _named_flag_col(fp, t)
    if named is not None:
        return wide(named)

    code, val = _pivot_cols(t)
    if code is not None and val is not None:
        code_val = _metric_code(fp, code)
        if not code_val:
            return None
        code_q, val_q = _q(code.name, dialect), _q(val.name, dialect)
        code_lit = _lit(code_val, "string", dialect)
        missing = (
            f"SELECT COUNT(*) FROM (SELECT DISTINCT {skq} FROM {srn} "
            f"WHERE {skq} IS NOT NULL) s "
            f"LEFT JOIN {tn} g ON g.{tkq} = s.{skq} AND g.{code_q} = {code_lit} "
            f"WHERE g.{tkq} IS NULL OR g.{val_q} IS NULL OR g.{val_q} <> 1"
        )
        orphan = (f"SELECT COUNT(*) FROM {tn} WHERE {code_q} = {code_lit} "
                  f"AND {val_q} = 1 AND {tkq} NOT IN ({src_keys})")
        sql = _wrap(f"({missing}) + ({orphan})", "0", dialect, tol)
        return sql, "0", (f"打标方向：源表有记录的 {join_key.name} 在指标 {code_val} 上结果必须为 1，"
                          f"源表无记录的不得为 1，不一致条数应为 0；"
                          f"未含打标附加条件，有过滤时需在 SQL 中补 WHERE")

    flag = _flag_col(t)
    if flag is not None:
        return wide(flag)
    return None


def _reconcile(t: Table, src: Table | None, dialect: str, tol) -> tuple[str, str, str] | None:
    """勾稽：明细金额合计与汇总金额合计一致。

    只在两端都存在"同名金额字段"时才生成 —— 字段名不同的情况下，
    猜映射关系等于编造，宁可不出这条断言。
    """
    def amt(c: Table) -> Column | None:
        for x in c.columns:
            if x.kind == "number" and re.search(r"(AMT|BAL|金额|余额|AMOUNT)", x.name, re.I):
                return x
        return None

    a, b = amt(t), amt(src) if src else None
    if src is None or a is None or b is None:
        return None
    if a.name.upper() != b.name.upper():
        return None
    col = _q(a.name, dialect)
    actual = f"SELECT COALESCE(SUM({col}), 0) FROM {_tn(t, dialect)}"
    expected = f"SELECT COALESCE(SUM({col}), 0) FROM {_q(src.full_name, dialect)}"
    sql = _wrap(actual, expected, dialect, tol)
    # 期望值是源表实时合计，生成阶段不可能知道；留空，由执行结果或回填表带回。
    # 早先在这里写死 "0"，会让离线回填拿 0 去比目标表合计，勾稽条目必然误判 FAIL。
    return sql, "", (f"勾稽：{t.name}.{a.name} 合计应与 {src.name}.{b.name} 合计一致，"
                     f"差额按容差判定（大表建议加日期范围条件）")


def _row_positive(t: Table, dialect: str, tol) -> tuple[str, str, str] | None:
    """金额类字段不应为负（余额、数量等业务上非负的列）。

    没有源表可比时的兜底检查 —— 至少能发现加工过程中把金额算成负数的问题。
    """
    col = None
    for c in t.columns:
        if c.kind == "number" and re.search(r"(BAL|CNT|数量|余额|笔数|户数)", c.name, re.I):
            col = c
            break
    if col is None:
        return None
    cond = f"{_q(col.name, dialect)} < 0"
    sql = _wrap(f"SELECT COUNT(*) FROM {_tn(t, dialect)} WHERE {cond}", "0", dialect, tol)
    return sql, "0", f"{col.name} 不应为负，负数条数应为 0"
