"""SQL 方言适配层。

为什么单独抽一层：
内网数据库类型还没定（可能是 Oracle 数仓、达梦国产化替代、或 Hive 大数据平台）。
若把方言差异写进 prompt 字符串里，换库就要改提示词、改测试、改前端 —— 耦合点太多。
这里把「方言知识」收敛成一张规则卡：既注入 prompt 约束模型，又在执行前做静态体检，
一个 DG 配置项切换，其余代码不动。

规则卡不是语法大全，只覆盖造数与断言真正会踩的坑（空值、日期、取行、类型、标识符）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import sqllex


@dataclass
class Dialect:
    code: str                      # 内部标识
    label: str                     # 显示名
    sqlalchemy_driver: str         # SQLAlchemy URL scheme，用于连库执行
    default_port: int | None
    supports_dml: bool = True      # 是否支持 UPDATE/DELETE（Hive 类为 False）
    supports_transaction: bool = True   # 是否支持事务回滚
    # DDL 是否隐式提交（Oracle/MySQL/达梦/Hive 是，PostgreSQL 否）。
    # 含 DDL 的执行即使 ROLLBACK，对象变更也已生效，报告不能再说"已回滚"。
    ddl_implicit_commit: bool = True
    rules: list[str] = field(default_factory=list)
    # 反模式 token：出现即说明 SQL 可能写成了别的方言
    foreign_tokens: dict[str, str] = field(default_factory=dict)
    ddl_example: str = ""

    def rule_card(self) -> str:
        """渲染成注入 prompt 的规则卡文本。"""
        lines = [f"【目标数据库：{self.label}】"]
        lines += [f"- {r}" for r in self.rules]
        if not self.supports_dml:
            lines.append("- ⚠ 该库不支持常规 UPDATE/DELETE：造数只能用 INSERT 或 INSERT OVERWRITE，"
                         "断言只能查不能改")
        if not self.supports_transaction:
            lines.append("- ⚠ 该库不支持事务回滚：造数必须可重复执行（先删后插或按分区覆盖），"
                         "不能依赖回滚来清理环境")
        return "\n".join(lines)


_ORACLE = Dialect(
    code="oracle",
    label="Oracle",
    sqlalchemy_driver="oracle+oracledb",
    default_port=1521,
    rules=[
        "空值函数用 NVL(a, b)，不要用 IFNULL，不要用 ISNULL",
        "日期：取当前时间 SYSDATE；转字符串 TO_CHAR(d, 'YYYY-MM-DD')；转日期 TO_DATE('2024-01-01','YYYY-MM-DD')",
        "取前 N 行用 FETCH FIRST n ROWS ONLY，不要用 LIMIT",
        "拼接用 ||，不要用 CONCAT 的多参形式",
        "类型转换用 TO_NUMBER / TO_CHAR / CAST；隐式转换不可靠",
        "常量查询必须带 FROM DUAL",
        "⚠ 空串 '' 等价于 NULL：`col = ''` 永假，判空必须写 `col IS NULL`；造数不能插 ''",
        "标识符默认转大写；用双引号包裹才大小写敏感，非必要不要加双引号",
        "UPSERT 用 MERGE INTO ... USING (SELECT ... FROM DUAL) ON (...) WHEN MATCHED THEN UPDATE ... WHEN NOT MATCHED THEN INSERT ...",
        "字符串比较区分大小写；忽略大小写要显式 UPPER(col) = UPPER('x')",
        "DATE 类型自带时分秒：按天比较要 TRUNC(d) 或 >= TRUNC(d) AND < TRUNC(d)+1",
    ],
    foreign_tokens={
        "LIMIT": "Oracle 不支持 LIMIT，请用 FETCH FIRST n ROWS ONLY",
        "IFNULL(": "Oracle 用 NVL",
        "`": "Oracle 不用反引号，用双引号或裸标识符",
        "ON CONFLICT": "Oracle 用 MERGE INTO",
        "INSERT IGNORE": "Oracle 无此语法，用 MERGE 或 NOT EXISTS 判重",
        "::": "Oracle 不支持 PostgreSQL 的 :: 强转，用 CAST",
    },
    ddl_example="""CREATE TABLE DWD.CUST_ACCT (
  ACCT_NO     VARCHAR2(32)  NOT NULL,
  CUST_NO     VARCHAR2(32),
  BAL_AMT     NUMBER(18,2)  DEFAULT 0,
  STAT_CD     VARCHAR2(4),
  OPEN_DT     DATE,
  CONSTRAINT PK_CUST_ACCT PRIMARY KEY (ACCT_NO)
);""",
)

_MYSQL = Dialect(
    code="mysql",
    label="MySQL",
    sqlalchemy_driver="mysql+pymysql",
    default_port=3306,
    rules=[
        "空值函数用 IFNULL(a, b) 或 COALESCE(a, b)",
        "日期：NOW() / CURDATE()；格式化 DATE_FORMAT(d, '%Y-%m-%d')；解析 STR_TO_DATE(s, '%Y-%m-%d')",
        "取前 N 行用 LIMIT n",
        "拼接用 CONCAT(a, b) 或 CONCAT_WS('-', a, b)",
        "类型转换用 CAST(x AS SIGNED/DECIMAL(18,2)/CHAR)",
        "常量查询不需要 FROM DUAL，直接 SELECT 1",
        "标识符用反引号包裹关键字，普通字段不加引号",
        "UPSERT 用 INSERT ... ON DUPLICATE KEY UPDATE col = VALUES(col)",
        "⚠ 默认 collation 常不区分大小写，比较是否区分需显式 BINARY col = BINARY 'x'",
        "⚠ 严格模式外，'' 与 0 在数值上下文会互转，断言要显式 CAST",
        "UPDATE/DELETE 必须带 WHERE，否则整表被改",
    ],
    foreign_tokens={
        "NVL(": "MySQL 用 IFNULL / COALESCE",
        "FROM DUAL": "MySQL 可直接 SELECT，无需 DUAL（写了也能跑，但属冗余）",
        "SYSDATE": "MySQL 用 NOW()",
        "TO_CHAR(": "MySQL 用 DATE_FORMAT",
        "TO_DATE(": "MySQL 用 STR_TO_DATE",
        "MERGE INTO": "MySQL 用 INSERT ... ON DUPLICATE KEY UPDATE",
        "||": "MySQL 默认 || 是逻辑或，拼接用 CONCAT",
    },
    ddl_example="""CREATE TABLE dwd_cust_acct (
  acct_no  VARCHAR(32)   NOT NULL,
  cust_no  VARCHAR(32),
  bal_amt  DECIMAL(18,2) DEFAULT 0,
  stat_cd  VARCHAR(4),
  open_dt  DATE,
  PRIMARY KEY (acct_no)
);""",
)

_PG = Dialect(
    code="postgresql",
    ddl_implicit_commit=False,
    label="PostgreSQL",
    sqlalchemy_driver="postgresql+psycopg2",
    default_port=5432,
    rules=[
        "空值函数用 COALESCE(a, b)",
        "日期：now() / CURRENT_DATE；格式化 to_char(d, 'YYYY-MM-DD')；解析 to_date(s, 'YYYY-MM-DD')",
        "取前 N 行用 LIMIT n",
        "拼接用 || 或 concat()",
        "类型转换用 CAST(x AS numeric(18,2))，也可用 x::numeric",
        "常量查询不需要 FROM，直接 SELECT 1",
        "标识符不加引号时自动转小写；建表时用了双引号，查询就必须一直带双引号（强烈建议不加）",
        "UPSERT 用 INSERT ... ON CONFLICT (key) DO UPDATE SET col = EXCLUDED.col",
        "⚠ 类型严格：'123' = 123 会直接报错，必须显式 CAST",
        "UPDATE/DELETE 必须带 WHERE",
    ],
    foreign_tokens={
        "NVL(": "PostgreSQL 用 COALESCE",
        "IFNULL(": "PostgreSQL 用 COALESCE",
        "FROM DUAL": "PostgreSQL 无 DUAL，直接 SELECT",
        "SYSDATE": "PostgreSQL 用 now()",
        "TO_CHAR(d,": "PostgreSQL 用 to_char（小写亦可，但参数风格为 to_char(d,'YYYY-MM-DD')）",
        "MERGE INTO": "PostgreSQL 用 INSERT ... ON CONFLICT",
        "`": "PostgreSQL 用双引号",
    },
    ddl_example="""CREATE TABLE dwd_cust_acct (
  acct_no  varchar(32)   NOT NULL PRIMARY KEY,
  cust_no  varchar(32),
  bal_amt  numeric(18,2) DEFAULT 0,
  stat_cd  varchar(4),
  open_dt  date
);""",
)

_DM = Dialect(
    code="dm",
    label="达梦 DM8",
    sqlalchemy_driver="dm+dmPython",
    default_port=5236,
    rules=[
        "语法高度兼容 Oracle：NVL、TO_CHAR、TO_DATE、DUAL、ROWNUM 均可直接用",
        "取前 N 行用 FETCH FIRST n ROWS ONLY，或 ROWNUM <= n",
        "常量查询带 FROM DUAL",
        "拼接用 ||",
        "⚠ 建库时 CASE_SENSITIVE 参数决定标识符是否区分大小写；默认区分，未加引号的标识符转大写",
        "⚠ 达梦对空串与 NULL 的处理随兼容模式变化：安全写法一律用 IS NULL 判空",
        "UPSERT 用 MERGE INTO",
        "分页/取行不要用 LIMIT（部分版本支持但不建议，跨版本不稳）",
    ],
    foreign_tokens={
        "LIMIT": "达梦建议用 FETCH FIRST n ROWS ONLY",
        "IFNULL(": "达梦用 NVL",
        "`": "达梦用双引号",
        "ON CONFLICT": "达梦用 MERGE INTO",
        "::": "达梦用 CAST",
    },
    ddl_example="""CREATE TABLE DWD.CUST_ACCT (
  ACCT_NO  VARCHAR(32)  NOT NULL,
  CUST_NO  VARCHAR(32),
  BAL_AMT  DECIMAL(18,2) DEFAULT 0,
  STAT_CD  VARCHAR(4),
  OPEN_DT  DATE,
  PRIMARY KEY (ACCT_NO)
);""",
)

_HIVE = Dialect(
    code="hive",
    label="Hive / Spark SQL",
    sqlalchemy_driver="hive+pyhive",
    default_port=10000,
    supports_dml=False,
    supports_transaction=False,
    rules=[
        "空值函数用 NVL(a, b) 或 COALESCE(a, b)",
        "日期：CURRENT_DATE / current_timestamp()；格式化 date_format(d, 'yyyy-MM-dd')",
        "取前 N 行用 LIMIT n",
        "拼接用 concat(a, b) 或 concat_ws('-', a, b)",
        "类型转换用 CAST(x AS DECIMAL(18,2))",
        "常量查询直接 SELECT 1，无 DUAL",
        "⚠ 不支持 UPDATE / DELETE / MERGE：造数只能用 CREATE TABLE AS SELECT、INSERT INTO、INSERT OVERWRITE",
        "⚠ 不支持事务回滚：造数必须自带清理或幂等（DROP TABLE IF EXISTS 后重建 / 按分区 INSERT OVERWRITE）",
        "⚠ 分区表写入必须指定分区，否则报错或写错分区",
        "行级去重用 ROW_NUMBER() OVER (PARTITION BY key ORDER BY ts DESC) 再筛 rn = 1",
        "边界值造数用 SELECT 常量 UNION ALL，靠列别名对齐",
    ],
    foreign_tokens={
        "UPDATE ": "Hive 不支持 UPDATE，改用 INSERT OVERWRITE 重写分区",
        "DELETE FROM": "Hive 不支持 DELETE，改用 INSERT OVERWRITE 过滤后重写",
        "MERGE INTO": "Hive 不支持 MERGE",
        "NVL2": "Hive 无 NVL2，用 CASE WHEN",
        "FROM DUAL": "Hive 无 DUAL",
    },
    ddl_example="""CREATE TABLE dwd_cust_acct (
  acct_no  STRING,
  cust_no  STRING,
  bal_amt  DECIMAL(18,2),
  stat_cd  STRING,
  open_dt  DATE
)
PARTITIONED BY (dt STRING)
STORED AS PARQUET;""",
)

_ANSI = Dialect(
    code="ansi",
    ddl_implicit_commit=False,
    label="标准 SQL（通用）",
    sqlalchemy_driver="",
    default_port=None,
    rules=[
        "只用 ANSI 标准函数，避免厂商私有的 NVL / IFNULL：空值一律 COALESCE",
        "取前 N 行用 FETCH FIRST n ROWS ONLY",
        "常量查询直接 SELECT 1",
        "拼接用 ||（多数标准库支持）",
        "类型转换用 CAST(x AS DECIMAL(18,2))",
        "⚠ 目标库确定后应切换具体方言：通用写法能跑，但造数效率与错误处理不如方言写法精准",
    ],
    foreign_tokens={
        "NVL(": "标准 SQL 用 COALESCE",
        "IFNULL(": "标准 SQL 用 COALESCE",
        "LIMIT": "标准 SQL 用 FETCH FIRST n ROWS ONLY",
        "SYSDATE": "标准 SQL 用 CURRENT_TIMESTAMP",
        "`": "标准 SQL 用双引号",
    },
    ddl_example="""CREATE TABLE dwd_cust_acct (
  acct_no  VARCHAR(32)   NOT NULL,
  cust_no  VARCHAR(32),
  bal_amt  DECIMAL(18,2) DEFAULT 0,
  stat_cd  VARCHAR(4),
  open_dt  DATE,
  PRIMARY KEY (acct_no)
);""",
)

_SQLITE = Dialect(
    code="sqlite",
    label="SQLite（演示/演练库）",
    sqlalchemy_driver="sqlite",
    default_port=None,
    ddl_implicit_commit=False,
    rules=[
        "空值函数用 IFNULL(a, b) 或 COALESCE(a, b)，没有 NVL",
        "日期按 TEXT 存：当前日期 DATE('now')；格式化 strftime('%Y-%m-%d', d)；转日期 DATE('2024-01-01')",
        "取前 N 行用 LIMIT n，没有 FETCH FIRST",
        "拼接用 ||；没有多参 CONCAT，也没有 CONCAT_WS",
        "类型转换用 CAST(x AS REAL / INTEGER / TEXT)，没有 TO_NUMBER / TO_CHAR",
        "常量查询直接 SELECT 1，无 DUAL",
        "字符串长度用 LENGTH()，没有 CHAR_LENGTH；忽略大小写比较用 COLLATE NOCASE",
        "空值安全相等用 a IS b，没有 <=> 运算符",
        "多列组合去重/计数用 GROUP BY 或 EXISTS 子查询；COUNT(DISTINCT ...) 只接受单列",
        "行级去重用 ROW_NUMBER() OVER (PARTITION BY key ORDER BY ts DESC) 再筛 rn = 1",
        "UPSERT 用 INSERT ... ON CONFLICT(key) DO UPDATE SET ...",
        "标识符用双引号；表名/列名大小写不敏感",
    ],
    foreign_tokens={
        "NVL(": "SQLite 用 IFNULL 或 COALESCE",
        "SYSDATE": "SQLite 用 DATE('now') / CURRENT_TIMESTAMP",
        "FROM DUAL": "SQLite 无 DUAL",
        "FETCH FIRST": "SQLite 用 LIMIT n",
        "TO_CHAR(": "SQLite 用 CAST(x AS TEXT) 或 strftime",
        "TO_NUMBER(": "SQLite 用 CAST(x AS REAL)",
        "CONCAT_WS(": "SQLite 无 CONCAT_WS，用 || 逐段拼接",
        "CHAR_LENGTH(": "SQLite 用 LENGTH()",
        "<=>": "SQLite 空值安全相等用 IS",
        "MERGE INTO": "SQLite 用 INSERT ... ON CONFLICT",
        "INSERT IGNORE": "SQLite 用 INSERT OR IGNORE",
        "::": "SQLite 不支持 :: 强转，用 CAST",
    },
    ddl_example="""CREATE TABLE dwd_cust_acct (
  acct_no  TEXT NOT NULL,
  cust_no  TEXT,
  bal_amt  REAL DEFAULT 0,
  stat_cd  TEXT,
  open_dt  TEXT,
  PRIMARY KEY (acct_no)
);""",
)

DIALECTS: dict[str, Dialect] = {
    d.code: d for d in (_ORACLE, _MYSQL, _PG, _DM, _HIVE, _ANSI, _SQLITE)
}


def get(code: str) -> Dialect:
    return DIALECTS.get((code or "").lower(), _ANSI)


def lint(sql: str, code: str) -> list[str]:
    """方言体检：扫描 SQL 里不属于目标方言的特征 token。

    这是廉价但高性价比的一步 —— 模型经常"嘴上答应 Oracle，手上写 LIMIT"。
    在生成后立刻标出来，比执行时报错再回查快得多。
    """
    d = get(code)
    found: list[str] = []
    if not sql:
        return found
    # 去掉注释和字符串字面量，避免在注释里提到 LIMIT 也报警；
    # 保留反引号等标识符，反模式 token 本身需要看到它们。
    stripped = sqllex.code_only(sql, keep_identifiers=True, dialect=code)
    upper = stripped.upper()
    for token, hint in d.foreign_tokens.items():
        probe = token.upper()
        if probe in ("`",):
            hit = token in stripped
        elif probe.endswith("(") or probe.endswith(" ") or probe in ("::",):
            hit = probe in upper
        else:
            hit = re.search(r"\b" + re.escape(probe) + r"\b", upper) is not None
        if hit:
            found.append(hint)
    # 去重保序
    seen: set[str] = set()
    out = []
    for f in found:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out
