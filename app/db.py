"""本地存储：SQLite 一份文件装全部业务数据。

选 SQLite 而不是 PostgreSQL：这个工具是个人/小组级的生产力工具，装机成本必须接近零。
内网部署时，拷贝目录 + 启动脚本即可，不需要 DBA 配合建库。
"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from .config import settings
from .models import Base

engine = create_engine(
    f"sqlite:///{settings.db_path}",
    # timeout：并发写时最多等 30 秒，而不是 sqlite3 默认的 5 秒就报 database is locked
    connect_args={"check_same_thread": False, "timeout": 30},
    future=True,
)


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_conn, _rec):
    """连接级设置：外键 + WAL + 忙等待。

    - 外键：SQLite 默认关闭，cascade 删除会静默失效；
    - WAL：读写不互斥，生成（长读）不会把别人的写锁死；
    - busy_timeout：并发写时等一会儿而不是立刻抛 database is locked。
    """
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    try:
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA busy_timeout=30000")
    except Exception:
        pass
    cur.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


#: 结构版本号。1 = 时间列平移；2 = 补列带默认值回填 + 迁移串行化。
#: 只做标记与门禁，不替代逐列 diff（diff 仍是新列的兜底来源）。
SCHEMA_VERSION = 2


def init_db() -> None:
    from sqlalchemy import text as _text
    # BEGIN IMMEDIATE 先拿写锁再"查列→补列"：Web 与 CLI 同时启动时，
    # 两边都看到缺列、都去 ALTER 会撞 duplicate column。锁内检查才是原子的。
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(_text("BEGIN IMMEDIATE"))
        try:
            Base.metadata.create_all(conn)
            _migrate(conn)
            conn.execute(_text(f"PRAGMA user_version={SCHEMA_VERSION}"))
            conn.execute(_text("COMMIT"))
        except BaseException:
            conn.execute(_text("ROLLBACK"))
            raise


def mark_interrupted() -> None:
    """把上次进程退出时还在 running/queued 的记录标成 interrupted。

    只允许 Web 服务启动时调用：CLI 与 Web 共库，CLI 启动也清的话，
    会把 Web 正在跑的任务/执行误标成中断。
    """
    from sqlalchemy import text as _text
    with engine.begin() as conn:
        # 兼容曾漏写终态的回填，仅修正已结束、统计与明细均完整的记录。
        conn.execute(_text("UPDATE runs SET status='done' WHERE trigger='offline' "
                           "AND status IN ('running','interrupted') AND finished_at IS NOT NULL "
                           "AND total>0 AND total=passed+failed+errored+skipped "
                           "AND total=(SELECT COUNT(*) FROM case_results WHERE run_id=runs.id)"))
        conn.execute(_text("UPDATE runs SET status='interrupted' "
                           "WHERE status='running'"))
        conn.execute(_text("UPDATE tasks SET status='interrupted' "
                           "WHERE status IN ('running','queued')"))
        # 旧版按 (pid, kind) 分锁留下的残留行清掉；新式项目锁可能由 CLI 持有，不动
        conn.execute(_text("DELETE FROM generation_locks WHERE kind <> 'project'"))


# 轻量迁移：create_all 不会给已存在的表补新列，而工具已经在用了，
# 不能因为加了容差/报告字段就要求重建库。SQLite 的 ADD COLUMN 足够应付。
_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    "projects": [
        ("deleted_at", "DATETIME"),
        ("default_tol_type", "VARCHAR(10) DEFAULT 'rel'"),
        ("default_tol_value", "FLOAT DEFAULT 0.001"),
        ("llm_base_url", "VARCHAR(300) DEFAULT ''"),
        ("llm_model", "VARCHAR(120) DEFAULT ''"),
        ("llm_api_key_enc", "TEXT DEFAULT ''"),
        ("readonly_mode", "BOOLEAN DEFAULT 1"),
        ("model_profile_id", "INTEGER"),
        ("db_conn", "JSON DEFAULT '{}'"),
        ("db_password_enc", "TEXT DEFAULT ''"),
    ],
    "test_cases": [
        ("tolerance_type", "VARCHAR(10) DEFAULT 'exact'"),
        ("tolerance_value", "FLOAT DEFAULT 0"),
        ("value_basis", "VARCHAR(24) DEFAULT ''"),
    ],
    "runs": [
        ("report_html", "VARCHAR(400) DEFAULT ''"),
        ("report_xlsx", "VARCHAR(400) DEFAULT ''"),
        ("trigger", "VARCHAR(20) DEFAULT 'manual'"),
        ("evidence_ratio", "FLOAT DEFAULT 1.0"),
        ("untraced_notes", "TEXT DEFAULT ''"),
        ("is_demo", "BOOLEAN DEFAULT 0"),
        ("script_snapshot", "JSON DEFAULT '[]'"),
    ],
    "case_results": [
        ("diff", "VARCHAR(300) DEFAULT ''"),
        ("tolerance_desc", "VARCHAR(120) DEFAULT ''"),
        ("assertion_kind", "VARCHAR(20) DEFAULT ''"),
    ],
    "sql_scripts": [
        ("basis", "TEXT DEFAULT ''"),
    ],
}


#: 一次性迁移：历史时间列由 SQLite CURRENT_TIMESTAMP（UTC）写成，需平移成本地时间。
#: 用 PRAGMA user_version 做标记，重复启动不会重复平移。
_TS_COLUMNS = {
    "model_profiles": ("created_at", "updated_at"),
    "projects": ("created_at", "updated_at"),
    "function_points": ("updated_at",),
    "test_cases": ("updated_at",),
    "sql_scripts": ("created_at",),
    "dict_entries": ("created_at", "updated_at"),
    "runs": ("started_at", "finished_at"),
    "tasks": ("created_at", "finished_at"),
}


def _shift_timestamps_to_local(conn, text) -> None:
    version = conn.execute(text("PRAGMA user_version")).scalar() or 0
    if version >= 1:
        return
    offset = datetime.now().astimezone().utcoffset()
    seconds = int(offset.total_seconds()) if offset else 0
    if seconds:
        sign = "+" if seconds > 0 else "-"
        seconds = abs(seconds)
        hours, rem = divmod(seconds, 3600)
        minutes = rem // 60
        mods = []
        if hours:
            mods.append(f"'{sign}{hours} hours'")
        if minutes:
            mods.append(f"'{sign}{minutes} minutes'")
        suffix = (", " + ", ".join(mods)) if mods else ""
        for table, columns in _TS_COLUMNS.items():
            exists = conn.execute(text(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=:t"
            ), {"t": table}).fetchone()
            if not exists:
                continue
            have = {r[1] for r in conn.execute(text(f'PRAGMA table_info("{table}")'))}
            for col in columns:
                if col in have:
                    conn.execute(text(
                        f'UPDATE "{table}" SET "{col}" = '
                        f'datetime("{col}"{suffix}) WHERE "{col}" IS NOT NULL'))
    conn.execute(text("PRAGMA user_version=1"))


def _column_default_sql(col) -> str | None:
    """模型列的标量默认值 → SQL 字面量。ADD COLUMN 带 DEFAULT 时，
    SQLite 会把存量行直接填成默认值，省掉单独的回填 UPDATE。
    可调用默认（datetime.now / dict）无法表达成字面量，保持 NULL。"""
    d = col.default
    if d is None or not getattr(d, "is_scalar", False):
        return None
    v = d.arg
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    return None


def _migrate(conn) -> None:
    from sqlalchemy import text as _text
    added: list[tuple[str, str]] = []
    for table, cols in _MIGRATIONS.items():
        exists = conn.execute(_text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=:t"
        ), {"t": table}).fetchone()
        if not exists:
            continue
        have = {r[1] for r in conn.execute(_text(f'PRAGMA table_info("{table}")'))}
        for col, ddl in cols:
            if col not in have:
                # trigger 是 SQL 保留字，必须加引号
                conn.execute(_text(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {ddl}'))
                added.append((table, col))

    # 全表 diff：_MIGRATIONS 只维护"需要默认值/回填"的列；
    # 其余新增列（含新表）用 SQLAlchemy 的列类型自动补齐，
    # 避免"给 model_profiles/function_points 加列后旧库直接 no such column"。
    for table in Base.metadata.sorted_tables:
        exists = conn.execute(_text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=:t"
        ), {"t": table.name}).fetchone()
        if not exists:
            continue
        have = {r[1] for r in conn.execute(_text(f'PRAGMA table_info("{table.name}")'))}
        for col in table.columns:
            if col.name in have:
                continue
            default = _column_default_sql(col)
            ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" ' \
                  f"{col.type.compile(engine.dialect)}"
            if default is not None:
                ddl += f" DEFAULT {default}"
            conn.execute(_text(ddl))
            added.append((table.name, col.name))

    # 平台连接全局化的一次性迁移：老项目的 query_conn 就是平台连接，
    # 取最近更新的一条作全局初值，升级后不用重配。只读老项目，不改它们。
    if not conn.execute(_text("SELECT COUNT(*) FROM platform_conn")).scalar():
        for qc, pe in conn.execute(_text(
                "SELECT query_conn, query_password_enc FROM projects "
                "WHERE deleted_at IS NULL ORDER BY updated_at DESC")):
            cfg = json.loads(qc) if qc else {}
            if isinstance(cfg, dict) and (cfg.get("host") or "").strip():
                conn.execute(_text(
                    "INSERT INTO platform_conn(id, conn, password_enc, updated_at) "
                    "VALUES(1, :c, :p, :t)"),
                    {"c": qc, "p": pe or "",
                     "t": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
                break

    # 旧用例的容差列刚补上时全是 exact。勾稽类如果按精确判定，
    # 浮点聚合的舍入误差会导致假失败，必须按规则回填一次。
    # 只在列刚新增时执行，避免覆盖用户后续的手工修改。
    if ("test_cases", "tolerance_type") in added:
        conn.execute(_text(
            "UPDATE test_cases SET tolerance_type='rel', tolerance_value=0.001 "
            "WHERE assertion_kind='reconcile'"
        ))
        conn.execute(_text(
            "UPDATE test_cases SET tolerance_type='abs', tolerance_value=0.01 "
            "WHERE assertion_kind='numeric'"
        ))

    _shift_timestamps_to_local(conn, _text)


def get_db():
    """FastAPI 依赖。"""
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()
