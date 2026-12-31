"""演示库：一份 SQLite 文件，模拟「ODS → DWD」两层的数据治理现场。

为什么需要它：
用户内网库还没确认，如果连"点一下执行看看效果"都做不到，这个工具就只是张设计图。
演示库让 需求→功能点→用例→SQL→执行判定 整条链路能当场跑出 PASS/FAIL。

DDL 故意写成 Oracle 风格（银行数仓主流），SQLite 对 VARCHAR2 / NUMBER(p,s) / DATE
有类型亲和性，建表不会报错。少量 Oracle 专有语法在演示模式下由 sqlite_compat 兜底。
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

DEMO_DB = Path(__file__).resolve().parent.parent / "data" / "demo.db"

DEMO_DDL = """-- ============================================================
-- 演示环境：对公存款 ODS → DWD 两层结构（Oracle 风格写法）
-- ============================================================

CREATE TABLE ODS_CUST (
  CUST_NO    VARCHAR2(32)  NOT NULL,   -- 客户号
  CUST_NAME  VARCHAR2(120),            -- 客户名称
  ID_NO      VARCHAR2(32),             -- 证件号码
  CUST_TYPE  VARCHAR2(4),              -- 客户类型：1=对公 2=同业
  OPEN_DT    DATE,                     -- 开户日期
  UPD_TIME   DATE,                     -- 更新时间
  PRIMARY KEY (CUST_NO)
);

CREATE TABLE ODS_ACCT (
  ACCT_NO    VARCHAR2(32)  NOT NULL,   -- 账号
  CUST_NO    VARCHAR2(32),             -- 所属客户号
  BAL_AMT    NUMBER(18,2)  DEFAULT 0,  -- 账户余额
  STAT_CD    VARCHAR2(4),              -- 账户状态：1=正常 0=销户 2=冻结
  OPEN_DT    DATE,                     -- 开户日期
  PRIMARY KEY (ACCT_NO)
);

CREATE TABLE DWD_CUST_ACCT_SUM (
  CUST_NO    VARCHAR2(32)  NOT NULL,   -- 客户号
  TOTAL_BAL  NUMBER(18,2)  DEFAULT 0,  -- 客户级余额合计
  ACCT_CNT   NUMBER(10),               -- 名下账户数
  DT         VARCHAR2(8),              -- 数据日期 yyyymmdd
  PRIMARY KEY (CUST_NO, DT)
);
"""

DEMO_REQUIREMENT = """对公存款客户级余额汇总加工需求

1. 从 ODS_ACCT 账户表中剔除已销户账户（STAT_CD='0'）和余额为空的记录，仅保留正常与冻结状态的有效账户。
2. 对 ODS_ACCT 按 CUST_NO 客户号汇总，计算每个客户的余额合计和名下有效账户数。
3. 关联 ODS_CUST 客户表补全客户名称，客户表不存在的账户记录需打标为孤儿数据，不得直接丢弃。
4. 汇总结果写入 DWD_CUST_ACCT_SUM，按客户号与数据日期 DT 做幂等处理，同一天重复跑批不得产生重复记录。
5. 校验汇总后的客户级余额合计与 ODS_ACCT 明细余额之和一致，差额应为 0。
6. 清洗 ODS_CUST 客户名称字段，去除首尾空格，空名称统一填充为「未知客户」。
"""

_SEED = {
    "ODS_CUST": [
        ("C001", "北京华信科技有限公司", "91110000MA01", "1", "2020-03-15", "2024-11-20 10:00:00"),
        ("C002", "上海远洋贸易有限公司", "91310000MA02", "1", "2019-07-01", "2024-11-20 11:30:00"),
        ("C003", "  深圳前海投资有限公司  ", "91440300MA03", "1", "2021-01-20", "2024-11-21 09:15:00"),
    ],
    # 汇总层按"剔除销户账户"口径预先算好：
    # C001 有 2 个有效账户（1000+500），C002 有 2 个（0+2300.50）；
    # C003 名下唯一账户已销户，按口径不落汇总；C999 是孤儿客户，不进汇总。
    # 没有这批数据，只读核查会报"目标表空、加工未执行"，演示效果很糟。
    "DWD_CUST_ACCT_SUM": [
        ("C001", 1500.00, 2, "20241121"),
        ("C002", 2300.50, 2, "20241121"),
    ],
    "ODS_ACCT": [
        ("A001", "C001", 1000.00, "1", "2020-04-01"),
        ("A002", "C001", 500.00, "1", "2021-06-11"),
        ("A003", "C002", 0.00, "1", "2019-08-05"),
        ("A004", "C002", 2300.50, "1", "2022-02-18"),
        ("A005", "C003", 800.00, "0", "2021-03-02"),
        ("A006", "C999", 120.00, "1", "2023-05-09"),
    ],
}


def ensure_demo_db() -> Path:
    """幂等建库：表不存在才建，数据为空才灌种子。"""
    DEMO_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DEMO_DB)
    try:
        cur = conn.cursor()
        for stmt in _split(DEMO_DDL):
            # 幂等建表：DDL 原文保持干净给用户看，这里补上 IF NOT EXISTS
            cur.execute(re.sub(r"(?i)^\s*CREATE\s+TABLE\s+(?!IF\s+NOT\s+EXISTS)",
                               "CREATE TABLE IF NOT EXISTS ", stmt))
        for table, rows in _SEED.items():
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            if cur.fetchone()[0] == 0:
                ph = ", ".join("?" * len(rows[0]))
                cur.executemany(f"INSERT INTO {table} VALUES ({ph})", rows)
        conn.commit()
    finally:
        conn.close()
    return DEMO_DB


def _split(sql: str) -> list[str]:
    out, buf = [], []
    for line in sql.splitlines():
        if line.strip().startswith("--") or not line.strip():
            continue
        buf.append(line)
        if line.rstrip().endswith(";"):
            s = "\n".join(buf).strip().rstrip(";")
            if s:
                out.append(s)
            buf = []
    tail = "\n".join(buf).strip().rstrip(";")
    if tail:
        out.append(tail)
    return out


def db_url() -> str:
    return f"sqlite:///{DEMO_DB}"


_BUILTIN_TABLES = ("ODS_CUST", "ODS_ACCT", "DWD_CUST_ACCT_SUM")


def reset_builtin() -> None:
    """只清空重建内置三张表；演示库里的其他表（演练假表、用户自建表）保留。

    旧实现直接删整个 db 文件再重建，用户往演示库里加过的表会一起消失，
    而按钮文案只说"重置演示库"，看不出代价。
    """
    conn = sqlite3.connect(DEMO_DB)
    try:
        for t in _BUILTIN_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        conn.commit()
    finally:
        conn.close()
    ensure_demo_db()


# ---------------------------------------------------------------- 演示库语法兜底
# 只处理 mock 模板里会出现的少量 Oracle 写法。真实执行不走这里 ——
# 如果哪天需要在这里加越来越多规则，说明方言层设计出问题了，应该回到 dialect.py 解决。
_COMPAT: list[tuple[str, str]] = [
    (r"\bDATE\s+'([^']*)'", r"'\1'"),
    (r"\bFROM\s+DUAL\b", ""),
    (r"\bCURRENT_DATE\b", "DATE('now')"),
    (r"\bNVL\s*\(", "IFNULL("),
]


def _to_char_sub(m: re.Match) -> str:
    """TO_CHAR 单参 → CAST(x AS TEXT)；带常见日期格式 → strftime。

    旧实现把 TO_CHAR( 一律换成 CAST(，两参调用会变成 CAST(x, 'fmt') 直接语法错误。
    """
    inner = m.group(1)
    depth, cut = 0, -1
    for i, ch in enumerate(inner):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            cut = i
            break
    if cut < 0:
        return f"CAST({inner.strip()} AS TEXT)"
    arg, fmt = inner[:cut].strip(), inner[cut + 1:].strip().strip("'\"").upper()
    mapping = {
        "YYYY-MM-DD": "%Y-%m-%d",
        "YYYYMMDD": "%Y%m%d",
        "YYYY-MM-DD HH24:MI:SS": "%Y-%m-%d %H:%M:%S",
    }
    if fmt in mapping:
        return f"strftime('{mapping[fmt]}', {arg})"
    return f"CAST({arg} AS TEXT)"


#: 真实 DDL 的表名带分层 schema（SDM.xxx / WDM.xxx），演示库里的表没有 schema。
#: 演练项目用真实建表语句时，在演示库执行前要剥掉这一层前缀。
_DEMO_SCHEMA_RE = r"(?:SDM|WDM|ODM|ODS|DWD|DWS|DWB|ADM|IDM|FDM|DIM|TMP|APP|ADS)"
_SCHEMA_ID_PATTERNS: list[tuple[str, str]] = [
    (rf'"{_DEMO_SCHEMA_RE}"\s*\.\s*"([A-Za-z_][\w$#]*)"', r'"\1"'),
    (rf'"{_DEMO_SCHEMA_RE}\.([A-Za-z_][\w$#]*)"', r'"\1"'),
    (rf"`{_DEMO_SCHEMA_RE}`\s*\.\s*`([A-Za-z_][\w$#]*)`", r"`\1`"),
    (rf"`{_DEMO_SCHEMA_RE}\.([A-Za-z_][\w$#]*)`", r"`\1`"),
    (rf'(?<![\w."`]){_DEMO_SCHEMA_RE}\.([A-Za-z_][\w$#]*)', r"\1"),
]


def _strip_demo_schema(sql: str) -> str:
    parts = re.split(r"('(?:[^']|'')*')", sql)
    for i in range(0, len(parts), 2):
        for pat, rep in _SCHEMA_ID_PATTERNS:
            parts[i] = re.sub(pat, rep, parts[i], flags=re.I)
    return "".join(parts)


def sqlite_compat(sql: str) -> str:
    if not sql:
        return sql
    out = sql
    for pat, rep in _COMPAT:
        out = re.sub(pat, rep, out, flags=re.I)
    out = re.sub(r"\bTO_CHAR\s*\(((?:[^()]+|\([^()]*\))*)\)", _to_char_sub, out, flags=re.I)
    return _strip_demo_schema(out)
