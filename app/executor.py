"""SQL 执行器：在目标库上真跑，把断言结果判成 PASS/FAIL。

三条设计底线：
1. **默认回滚**。整轮执行包在一个事务里，跑完一律 rollback，除非显式配置允许提交。
   数据治理测试动辄 INSERT/UPDATE 上百行，靠"人工记得清理"迟早出事。
2. **每个用例一个 SAVEPOINT**。某条造数失败不影响其他用例，但整体仍可一次回滚。
3. **断言只认契约**。读 actual / expected 两列做数值比较，读不到就去找 verdict 列。
   不做"结果集看起来对不对"的模糊判断 —— 那种判断在回归测试里毫无价值。
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from decimal import Decimal

from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import NoSuchModuleError, SQLAlchemyError

from . import readonly_sql, sqlguard, sqllex
from .config import settings
from .dbconn import CONNECT_TIMEOUT_KEYS as _CONNECT_TIMEOUT_KEYS
from .policy import ExecutionPolicy
from .tolerance import Tolerance, parse as parse_tol


@dataclass
class ItemResult:
    case_id: int
    case_code: str
    title: str
    verdict: str = "skip"        # pass / fail / error / skip
    actual: str = ""
    expected: str = ""
    diff: str = ""
    tolerance_desc: str = ""
    assertion_kind: str = ""
    message: str = ""
    elapsed_ms: int = 0


@dataclass
class RunSummary:
    status: str = "done"
    total: int = 0
    passed: int = 0
    failed: int = 0
    errored: int = 0
    skipped: int = 0
    rolled_back: bool = True
    log: str = ""
    results: list[ItemResult] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


class ExecutionBlocked(RuntimeError):
    pass


def _norm_key(name: str) -> str:
    return (name or "").strip().lower()


def _row_get(row, *names):
    """按列名大小写不敏感取值（Oracle 返回大写列名，SQLite 保留原样）。"""
    m = row._mapping
    lut = {_norm_key(k): v for k, v in m.items()}
    for n in names:
        if _norm_key(n) in lut:
            return lut[_norm_key(n)]
    return None


def _show(v) -> str:
    """把值渲染成人能看懂的"缺失/空"标记，避免报告里出现 `期望值 ` 这种半句话。"""
    if v is None:
        return "（缺失）"
    s = str(v).strip()
    return s if s else "（空）"


def _judge(actual, expected, verdict_raw, tol: Tolerance) -> tuple[str, str, str]:
    """返回 (verdict, message, diff_text)。

    判定以**执行器手上的容差**为准，不盲信 SQL 里的 verdict：
    SQL 可能被手改过、可能是容差功能之前生成的旧脚本，拿它当准绳会出现
    "配置改了但判定没变"。但"不盲信"不等于"缺证据也放行"：
      · actual/expected 缺失、为空、不可比较 → error，绝不采信 verdict=PASS；
      · SQL 判 FAIL 而配置判 PASS → error（两侧结论不一致，脚本该重新生成）；
      · SQL 判 PASS 而配置判 FAIL → fail（以执行器为准，并在说明里点名）。
    """
    ok, diff = tol.judge(actual, expected)
    shown = f"实际值 {_show(actual)}，期望值 {_show(expected)}"
    diff_text = "" if diff is None else str(diff)
    v = str(verdict_raw).strip().upper() if verdict_raw is not None else ""

    if ok is None:
        return ("error",
                "无法判定：actual/expected 缺失、为空或不可比较"
                f"（断言契约要求一行 actual/expected/verdict）；{shown}",
                diff_text)

    tag = f"容差 {tol.short()}"
    if ok:
        if v == "FAIL":
            return ("error",
                    f"{shown}，按配置{tag}判定为通过，但 SQL 内建 verdict=FAIL；"
                    "两侧判定不一致，通常是脚本用了旧容差，请重新生成 SQL 后再执行",
                    diff_text)
        return "pass", f"{shown}，{tag}", diff_text

    msg = f"{shown}，超出容差 {tol.short()}"
    if v == "PASS":
        msg += "（SQL 内建 verdict=PASS 与执行器判定不一致，已按执行器判定为失败）"
    return "fail", msg, diff_text


# 各驱动的"连接超时"参数名不一致。旧实现统一传 timeout，那是 sqlite3 的参数，
# PyMySQL / psycopg2 收到会直接抛 TypeError("unexpected keyword argument")。
def _engine_for(dsn: str, dialect_code: str):
    if dsn.startswith("sqlite"):
        # ⚠ 关键修复（2026-11-21）：pysqlite 默认在 DML 前开"隐式事务"，
        # 导致 SQLAlchemy 的显式 BEGIN 不落地，SAVEPOINT 就成了最外层事务，
        # RELEASE SAVEPOINT 直接把数据提交 —— 后面的 ROLLBACK 等于空转。
        # 实测表现：造数插进去 1 行，整批回滚后仍然残留。
        # 官方解法：关掉 pysqlite 的隐式事务管理，由 SQLAlchemy 显式发 BEGIN。
        eng = create_engine(dsn, future=True)

        @event.listens_for(eng, "connect")
        def _no_implicit_tx(dbapi_conn, _rec):
            dbapi_conn.isolation_level = None

        @event.listens_for(eng, "begin")
        def _explicit_begin(conn):
            conn.exec_driver_sql("BEGIN")

        return eng
    args = {}
    key = _CONNECT_TIMEOUT_KEYS.get(dialect_code)
    if key and settings.statement_timeout:
        # 建连也要有上限，否则网络不通时会卡在 TCP 超时上，界面像死了一样
        args[key] = settings.statement_timeout
    try:
        return create_engine(dsn, future=True, pool_pre_ping=True, connect_args=args)
    except (NoSuchModuleError, ImportError, ModuleNotFoundError) as e:
        raise ExecutionBlocked(
            f"{dialect_code} 的数据库驱动未安装：{_clean_err(e)}；"
            "请在运行后端的 Python 环境安装对应驱动后重试"
        ) from e


def _apply_statement_timeout(conn, dialect_code: str,
                             sec: int | None = None) -> str | None:
    """把语句超时真正设到会话上，返回"没设置成功"的说明（成功返回 None）。

    SQLAlchemy 的 execution_options(timeout=) 只是把参数塞进执行上下文，
    对绝大多数驱动不起任何作用 —— 旧实现是"看起来设了，实际没设"。
    真正的开关各库不同：
      - PostgreSQL: SET statement_timeout（毫秒，会话级）
      - MySQL:      SET SESSION MAX_EXECUTION_TIME（毫秒，仅 SELECT）
      - Oracle:     python-oracledb 连接级 call_timeout（毫秒）
      - SQLite:     set_progress_handler（演示库也必须有超时，否则全表笛卡尔积会挂死）
    超时是保护措施，设置失败不阻断执行，但要把原因写进执行日志，不能静默。
    """
    sec = settings.statement_timeout if sec is None else sec
    if not sec:
        return None
    # 开关看实际连接，不看生成方言：mysql 方言跑 SQLite 演示库时，
    # 发 SET SESSION MAX_EXECUTION_TIME 只会报错，超时保护反而没设上
    if conn.engine.dialect.name == "sqlite":
        dialect_code = "sqlite"
    ms = int(sec * 1000)
    try:
        if dialect_code == "postgresql":
            conn.execute(text(f"SET statement_timeout = {ms}"))
        elif dialect_code == "mysql":
            conn.execute(text(f"SET SESSION MAX_EXECUTION_TIME = {ms}"))
        elif dialect_code == "oracle":
            # conn.connection 是 SQLAlchemy 的 _ConnectionFairy，给它赋属性只会写进
            # fairy.__dict__，驱动的 call_timeout 根本没变（超时形同虚设）。
            # 必须落到 DBAPI 连接（oracledb.Connection）本身上。
            fairy = conn.connection
            raw_conn = getattr(fairy, "dbapi_connection", None)
            if raw_conn is None:
                raw_conn = getattr(fairy, "driver_connection", None)
            if raw_conn is None:
                return "语句超时设置失败（oracle）：无法取得 DBAPI 连接对象"
            raw_conn.call_timeout = ms
        elif dialect_code == "sqlite":
            import time as _time
            # deadline 放进可变容器并挂到连接上：进度 handler 读它，每条语句
            # 执行前重置（_reset_stmt_deadline）。否则整批共用一个 deadline，
            # 跑到后面的快语句也会被累计耗时误杀。
            holder = {"sec": sec, "deadline": _time.monotonic() + sec}
            conn.info["dg_deadline"] = holder
            raw = conn.connection.dbapi_connection
            raw.set_progress_handler(
                lambda: 1 if _time.monotonic() > holder["deadline"] else 0, 1000)
        else:
            return f"目标方言 {dialect_code} 暂不支持语句超时"
    except Exception as e:
        return f"语句超时设置失败（{dialect_code}）：{type(e).__name__}: {e}"
    return None


def _reset_stmt_deadline(conn) -> None:
    """SQLite 进度 handler 的超时窗口按"每条语句"重置，不是整批共用一个。

    其它方言的超时是会话/调用级（PG statement_timeout、MySQL MAX_EXECUTION_TIME、
    Oracle call_timeout），驱动天然按语句计时，无需手动重置；只有 SQLite 的
    progress handler 是我们自己装的绝对 deadline，必须每句刷新。
    """
    h = conn.info.get("dg_deadline")
    if h:
        h["deadline"] = time.monotonic() + h["sec"]


def _exec(conn, sql: str) -> None:
    _reset_stmt_deadline(conn)
    conn.execute(text(sql))


_DDL_HEADS = {"CREATE", "ALTER", "DROP", "TRUNCATE", "RENAME", "COMMENT"}


def _lex_dialect(dsn: str, fallback: str) -> str:
    """词法校验用的方言看实际连接，不看生成方言。

    mysql 方言跑 SQLite 演示库时，按 MySQL 的反斜杠转义剥字符串
    会把边界判错 —— 安全闸必须按目标库真实的字符串规则来。
    """
    scheme = dsn.split("://", 1)[0].split("+", 1)[0].lower()
    if scheme in ("sqlite", "mysql", "postgresql", "oracle", "hive", "dm", "mariadb"):
        return scheme
    return fallback


def run_scripts(
    dsn: str,
    dialect_code: str,
    items: list[dict],
    *,
    policy: ExecutionPolicy | None = None,
) -> RunSummary:
    """执行一批用例脚本。

    items 元素需含：case_id / case_code / title / setup_sql / act_sql / assert_sql /
                   teardown_sql / expected_value
    抛出 ExecutionBlocked 表示被安全闸门拦下，未执行任何语句。

    安全策略只从 policy 读取：执行器不再接受 rollback / allow_drop_table 这类
    带默认值的开关，避免"调用方忘了传 = 默认放开"。
    """
    policy = policy or ExecutionPolicy()
    summary = RunSummary(total=len(items), rolled_back=policy.rollback)
    logs: list[str] = []
    warnings: list[str] = []

    ok, why = sqlguard.check_dsn_host(dsn, settings.allowed_hosts)
    if not ok:
        raise ExecutionBlocked(why)

    lex = _lex_dialect(dsn, dialect_code)
    fields = policy.executed_fields
    # 先整批过一遍安全闸门，任何一条被拦就整批不执行 —— 不让"部分执行"留下半截数据
    for it in items:
        for field_name in fields:
            sql = it.get(field_name, "") or ""
            if policy.readonly:
                hits = readonly_sql.find_forbidden(sql, lex)
                if hits:
                    raise ExecutionBlocked(
                        f"只读模式：用例 {it.get('case_code', '')} 的 {field_name} "
                        f"含非查询关键字（{'、'.join(hits)}），整批已拒绝执行"
                    )
            g = sqlguard.inspect(
                sql, allow_dml=policy.allow_dml, allow_ddl=policy.allow_ddl,
                allow_drop_table=policy.allow_drop_table, readonly=policy.readonly,
                dialect=lex)
            if g.blocked:
                raise ExecutionBlocked(
                    f"{it.get('case_code','')} 的 {field_name} 被安全拦截：" + "；".join(g.reasons)
                )
            for w in g.warnings:
                if w not in warnings:
                    warnings.append(w)
        stmt_count = sum(
            len(sqlguard.split_sql(it.get(f, "") or "", lex)) for f in fields
        )
        if stmt_count > policy.max_statements:
            raise ExecutionBlocked(
                f"{it.get('case_code','')} 语句数 {stmt_count} 超过上限 {policy.max_statements}"
            )

    if warnings:
        logs.append("[安全提示] " + "；".join(warnings))

    engine = _engine_for(dsn, dialect_code)
    try:
        conn = engine.connect()
    except SQLAlchemyError as e:
        engine.dispose()
        raise ExecutionBlocked(f"连接目标库失败：{_clean_err(e)}") from e
    trans = None
    # 无论提交还是回滚，都要显式开事务：SAVEPOINT 必须挂在外层事务下，
    # 否则 RELEASE SAVEPOINT 会直接落库（SQLite 尤其明显）。
    # rollback=False 时不是"不开事务"，而是"最后提交"——之前把它写成不开事务，
    # 结果是连接关闭时未提交的事务被丢弃，数据根本没进库。
    from . import dialect as _dialect
    dialect = _dialect.get(dialect_code)
    supports_tx = dialect.supports_transaction
    ddl_seen: list[str] = []
    try:
        if supports_tx:
            trans = conn.begin()
        timeout_note = _apply_statement_timeout(
            conn, dialect_code, policy.statement_timeout)
        if timeout_note:
            logs.append(f"[超时] {timeout_note}")
        for idx, it in enumerate(items):
            res = ItemResult(
                case_id=int(it.get("case_id") or 0),
                case_code=it.get("case_code") or "",
                title=it.get("title") or "",
            )
            tol = parse_tol(it.get("tolerance_type"), it.get("tolerance_value"))
            res.tolerance_desc = tol.describe()
            res.assertion_kind = it.get("assertion_kind") or ""
            t0 = time.perf_counter()
            save = None
            rollback_failed = False
            try:
                if trans is not None:
                    # 每个用例一个 SAVEPOINT：某条造数失败只回滚它自己，不污染整批
                    save = conn.begin_nested()
                if policy.run_setup and not policy.assert_only and it.get("setup_sql"):
                    for s in sqlguard.split_sql(it["setup_sql"], lex):
                        if sqllex.first_keyword(s, lex) in _DDL_HEADS:
                            ddl_seen.append(s)
                        _exec(conn, s)
                if not policy.assert_only and it.get("act_sql"):
                    for s in sqlguard.split_sql(it["act_sql"], lex):
                        if sqllex.first_keyword(s, lex) in _DDL_HEADS:
                            ddl_seen.append(s)
                        _exec(conn, s)

                assert_sql = it.get("assert_sql") or ""
                if not assert_sql.strip():
                    res.verdict = "skip"
                    res.message = "无断言 SQL"
                else:
                    stmts = sqlguard.split_sql(assert_sql, lex)
                    if not stmts:
                        res.verdict = "skip"
                        res.message = "断言 SQL 为空"
                    elif len(stmts) != 1:
                        # 多语句时旧实现只跑最后一条，前面的语句（可能夹带 UPDATE/DELETE）
                        # 照样会执行。断言按契约就是一条查询，多余的一律拒绝。
                        res.verdict = "error"
                        res.message = (f"断言只允许一条查询语句，当前包含 {len(stmts)} 条；"
                                       "整条用例未执行断言")
                    else:
                        assert_one = stmts[0]
                        head = sqllex.first_keyword(assert_one, lex)
                        hits = readonly_sql.find_forbidden(assert_one, lex)
                        if hits or head not in ("SELECT", "WITH"):
                            res.verdict = "error"
                            res.message = (
                                "断言必须是只读查询（SELECT / WITH），检测到："
                                + ("、".join(hits) if hits else head[:24])
                            )
                        else:
                            _reset_stmt_deadline(conn)
                            row = conn.execute(text(assert_one)).fetchone()
                            if row is None:
                                res.verdict = "error"
                                res.message = "断言查询未返回任何行（契约要求返回一行 actual/expected/verdict）"
                            else:
                                actual = _row_get(row, "actual", "实际值", "实际")
                                expected = _row_get(row, "expected", "期望值", "期望")
                                verdict_raw = _row_get(row, "verdict", "结论")
                                if expected is None:
                                    expected = it.get("expected_value")
                                res.actual = "" if actual is None else str(actual)
                                res.expected = "" if expected is None else str(expected)
                                res.verdict, res.message, res.diff = _judge(
                                    actual, expected, verdict_raw, tol
                                )

                if not policy.assert_only and it.get("teardown_sql"):
                    for s in sqlguard.split_sql(it["teardown_sql"], lex):
                        if sqllex.first_keyword(s, lex) in _DDL_HEADS:
                            ddl_seen.append(s)
                        _exec(conn, s)

                if save is not None:
                    save.commit()
            except SQLAlchemyError as e:
                res.verdict = "error"
                res.message = _clean_err(e)
                if save is not None:
                    try:
                        save.rollback()
                    except Exception as re:
                        # SAVEPOINT 回滚失败：事务已不可用（PG 尤其），继续跑只会
                        # 让后续每条都报错或留下半截数据。中止整批，剩余标跳过。
                        rollback_failed = True
                        res.message += f"；SAVEPOINT 回滚失败（{type(re).__name__}），整批中止"
            except Exception as e:  # 断言解析等非数据库异常
                res.verdict = "error"
                res.message = f"{type(e).__name__}: {e}"
                if save is not None:
                    try:
                        save.rollback()
                    except Exception as re:
                        rollback_failed = True
                        res.message += f"；SAVEPOINT 回滚失败（{type(re).__name__}），整批中止"
            finally:
                res.elapsed_ms = int((time.perf_counter() - t0) * 1000)

            summary.results.append(res)
            if res.verdict == "pass":
                summary.passed += 1
            elif res.verdict == "fail":
                summary.failed += 1
            elif res.verdict == "error":
                summary.errored += 1
            else:
                summary.skipped += 1
            logs.append(f"[{res.verdict.upper()}] {res.case_code} {res.title} — {res.message}")
            if rollback_failed:
                for rest in items[idx + 1:]:
                    summary.results.append(ItemResult(
                        case_id=int(rest.get("case_id") or 0),
                        case_code=rest.get("case_code") or "",
                        title=rest.get("title") or "",
                        verdict="skip",
                        message="前序用例 SAVEPOINT 回滚失败，事务已不可用，整批中止，本条未执行",
                    ))
                    summary.skipped += 1
                logs.append("[中止] SAVEPOINT 回滚失败，事务已不可用，剩余用例未执行")
                break
    finally:
        try:
            # DDL 在多数库上隐式提交：即使 ROLLBACK，对象变更也已生效。
            # 这种情况下不能把 rolled_back 报成 True，否则报告是在做假承诺。
            ddl_effective = bool(ddl_seen) and dialect.ddl_implicit_commit
            if trans is not None:
                if policy.rollback:
                    trans.rollback()
                    if ddl_effective:
                        logs.append("— 已执行 ROLLBACK，但本次含 DDL：DDL 已隐式提交，无法回滚 —")
                    else:
                        logs.append("— 已回滚全部变更（默认不落库）—")
                else:
                    trans.commit()
                    logs.append("— 已提交全部变更（未启用回滚）—")
                summary.rolled_back = policy.rollback and not ddl_effective
            else:
                logs.append("— 目标库不支持事务，变更已直接生效 —")
                summary.rolled_back = False
            if ddl_effective:
                logs.append("[注意] 本次批次包含建/改/删对象语句，请人工确认目标库对象状态")
        finally:
            conn.close()
            engine.dispose()

    summary.log = "\n".join(logs)
    return summary


def _clean_err(e: Exception) -> str:
    """把 SQLAlchemy 的长堆栈压成一句有用的话。"""
    s = str(getattr(e, "orig", e))
    s = " ".join(s.split())
    return s[:400]
