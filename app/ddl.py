"""DDL 轻量解析。

定位：不做完整 SQL 语法树（那需要引入 sqlglot 一类依赖，内网离线不好装），
只抽工具真正要用的东西 —— 表名、字段名、类型类别、主键、非空、注释。

两类用途：
1. mock 引擎靠它推出"这张表能测什么"，让没接模型时也能演示完整链路；
2. 前端展示解析概览，让用户确认表结构贴对了（贴错 DDL 是这类工具最常见的低级错误）。

失败不抛异常：解析不出来就返回空列表，原文照样传给模型。宁可不解析，不能阻塞主流程。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# 类型 → 类别。造边界值时按类别给不同取值。
_TYPE_KIND_RULES: list[tuple[str, str]] = [
    (r"^(DECIMAL|NUMERIC|NUMBER|INT|INTEGER|BIGINT|SMALLINT|TINYINT|FLOAT|DOUBLE|REAL|MONEY)", "number"),
    (r"^(VARCHAR|VARCHAR2|CHAR|NCHAR|NVARCHAR|NVARCHAR2|TEXT|STRING|CLOB|LONGTEXT|TINYTEXT)", "string"),
    (r"^(DATETIME|TIMESTAMP|DATE|TIME)", "date"),
    (r"^(BOOL|BOOLEAN|BIT)", "bool"),
    (r"^(BLOB|RAW|BYTEA|BINARY|VARBINARY|IMAGE)", "binary"),
]

_TYPE_KIND_RULES = [(p, k) for p, k in _TYPE_KIND_RULES]
# DATE 单独判：Oracle 的 DATE 含时分秒，MySQL 的 DATE 不含，但都归 date 类足够
_DATE_EXACT = {"DATE", "TIME"}


@dataclass
class Column:
    name: str
    type_raw: str
    kind: str = "other"          # number / string / date / bool / binary / other
    nullable: bool = True
    default: str | None = None
    comment: str = ""
    is_pk: bool = False
    precision: int | None = None   # VARCHAR(n) / DECIMAL(p,s) 的 p
    scale: int | None = None
    # ---- 数据字典信息（DDL 语法本身表达不了，靠注释里的结构化标记传递）----
    #: 值域原始说明，如 "0=销户,1=正常,2=冻结"
    domain: str = ""
    #: 从值域里解析出的合法取值，造数时直接取用
    domain_values: list[str] = field(default_factory=list)
    #: 数值型值域的上下界（"0~100" 这种）。枚举和范围是两回事：
    #: 把 "0~100" 当成一个枚举值去插 NUMBER 列，会造出字符串 '0~100'，必然报错
    range_lo: float | None = None
    range_hi: float | None = None
    #: 外键关联，如 "ODS_CUST.CUST_NO"
    fk: str = ""


@dataclass
class Table:
    schema: str
    name: str
    columns: list[Column] = field(default_factory=list)
    primary_key: list[str] = field(default_factory=list)
    comment: str = ""
    partitioned_by: list[str] = field(default_factory=list)

    @property
    def full_name(self) -> str:
        return f"{self.schema}.{self.name}" if self.schema else self.name

    @property
    def col_names(self) -> list[str]:
        return [c.name for c in self.columns]


def _split_top_level(body: str) -> list[str]:
    """按顶层逗号切分列定义，忽略括号内和字符串内的逗号（DECIMAL(18,2) 是经典陷阱）。"""
    parts, buf, depth, in_str = [], [], 0, False
    for ch in body:
        if ch == "'" and depth >= 0:
            in_str = not in_str
        if not in_str:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
                continue
        buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _classify(type_raw: str) -> str:
    t = type_raw.strip().upper()
    base = re.split(r"[\s(]", t)[0]
    if base in _DATE_EXACT:
        return "date"
    for pat, kind in _TYPE_KIND_RULES:
        if re.match(pat, t):
            return kind
    return "other"


def _parse_type(type_raw: str, col: Column) -> None:
    m = re.search(r"\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)", type_raw)
    if m:
        col.precision = int(m.group(1))
        if m.group(2):
            col.scale = int(m.group(2))


def _strip_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    sql = re.sub(r"--[^\n]*", " ", sql)
    return sql


#: 数据字典标记。DDL 语法表达不了"值域"和"外键指向"，只能在注释里带约定标记：
#:   -- 账户状态 [值域:0=销户,1=正常,2=冻结] [关联:ODS_CUST.CUST_NO]
_MARK_RE = re.compile(r"\[\s*(值域|关联)\s*[:：]\s*([^\]]*)\]")

#: 数值区间写法：0~100、0-100、[0,100]、(0,100)、>=0、>1
_RANGE_RE = re.compile(r"^[\[\(]?\s*(-?\d+(?:\.\d+)?)\s*[~\-–至到]\s*(-?\d+(?:\.\d+)?)\s*[\]\)]?$")

#: 标识符：支持反引号/双引号包裹，以及 `SCHEMA.TABLE` 整段包裹（Hive/Inceptor 导出 DDL）。
_IDENT_TOKEN = r'(?:`[^`]+`|"[^"]+"|[A-Za-z_][\w$#]*)'
_QUALIFIED_NAME = rf"{_IDENT_TOKEN}(?:\s*\.\s*{_IDENT_TOKEN})?"


def _split_object_name(raw: str) -> tuple[str, str]:
    cleaned = re.sub(r'[`"\s]', "", raw or "")
    parts = [p for p in cleaned.split(".") if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return "", parts[0]
    return parts[-2], parts[-1]


def _scan_inline_notes(text: str) -> dict[tuple[str, str], str]:
    """在剥注释之前，把每列的行内注释捞出来。

    _strip_comments 会把 `-- xxx` 整个换成空格，长度不保留，没法靠下标对齐。
    而值域信息只能通过行内注释传递（CHECK 约束在真实数仓里几乎没人写），
    所以必须先扫一遍原文。按行扫描 + 跟踪当前表名，键是 (表名, 列名)。
    """
    notes: dict[tuple[str, str], str] = {}
    table_notes: dict[str, str] = {}
    cur = ""
    for line in text.splitlines():
        m = re.match(
            r"\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+|TEMP\s+|EXTERNAL\s+)?"
            r"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?\s*(" + _QUALIFIED_NAME + r")\s*\(",
            line, re.IGNORECASE,
        )
        if m:
            cur = _split_object_name(m.group(1))[1].upper()
            continue
        if cur and re.match(r"^\s*\)", line):
            cur = ""
            continue
        if not cur:
            # 表外的注释行可能是表注释头："-- ODS_ACCT　对公账户表"
            tb = re.match(r"^\s*--\s*([A-Za-z_][\w$#]*)\s*[\u3000\s]+\s*(\S.*)$", line)
            if tb:
                table_notes[tb.group(1).upper()] = tb.group(2).strip()
            continue
        nm = re.search(r"--\s*(.+)$", line)
        cm = re.match(r'\s*[`"]?([A-Za-z_][\w$#]*)[`"]?\s+\S', line)
        if nm and cm:
            notes[(cur, cm.group(1).upper())] = nm.group(1).strip()
    _scan_inline_notes.table_comments = table_notes  # type: ignore[attr-defined]
    return notes


def _parse_domain(domain: str) -> tuple[list[str], float | None, float | None]:
    """把值域串拆成「枚举取值」和「数值区间」两种。

    数据字典里的"值域"实际混着两类东西：
      0=销户,1=正常     → 枚举，造数时取这几个码值
      0~100             → 区间，造数时取上下界内的数
    混为一谈的后果：把 "0~100" 当成一个码值插进 NUMBER 列，插进去的是字符串
    '0~100'，Oracle 直接抛 ORA-01722 无效数字，整批测试卡在第一步。
    """
    values: list[str] = []
    lo = hi = None
    if not domain:
        return values, lo, hi

    # 分隔符要覆盖真实写法：逗号、分号、斜杠、顿号，以及 Excel 里的换行。
    # 真实数据字典里"1 综合额度授信\n2 低风险额度授信"是最常见的一种，
    # 漏掉换行就等于整列值域读不出来
    for part in re.split(r"[,，;；/|、\r\n]+", domain):
        part = part.strip()
        if not part:
            continue
        m = _RANGE_RE.match(part)
        if m and lo is None:
            lo, hi = float(m.group(1)), float(m.group(2))
            continue
        # 三种写法都取码值部分：
        #   "0=销户"        → 按等号切
        #   "1 综合额度授信" → 按空格切（码值和含义之间用空格）
        #   "X 未知"        → 同上
        left = re.split(r"\s*[=:：]\s*|\s+", part)[0].strip()
        if not left or len(left) > 40:
            continue
        # 带中文或比较符的是说明文字，不是码值。
        # "可大于 1"、"≥1" 这类漏进来会往 NUMBER 列插非法值
        if re.search(r"[\u4e00-\u9fa5~><≥≤≦≧]", left):
            continue
        values.append(left)
        # 币种这种两百多项的值域，造数只用得到前几个；
        # 全存下来会让内存和提示词都变得很重
        if len(values) >= 12:
            break
    return values, lo, hi


def _parse_marks(comment: str) -> tuple[str, str, list[str], str, float | None, float | None]:
    """从注释里拆出 (干净注释, 值域原串, 枚举取值, 外键, 区间下界, 区间上界)。

    标记会从注释正文里剔掉 —— 它要进报告和提示词，留着这些方括号是干扰。
    """
    if not comment:
        return "", "", [], "", None, None
    domain, fk = "", ""
    for m in _MARK_RE.finditer(comment):
        kind, body = m.group(1), m.group(2).strip()
        if kind == "值域":
            domain = body
        else:
            fk = body
    clean = _MARK_RE.sub("", comment)
    clean = re.sub(r"\s{2,}", " ", clean).strip()

    values, lo, hi = _parse_domain(domain)
    return clean, domain, values, fk, lo, hi


_TABLE_RE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+|TEMP\s+|EXTERNAL\s+)?TABLE\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?\s*"
    rf"({_QUALIFIED_NAME})"
    r"\s*\(",
    re.IGNORECASE,
)

#: CREATE VIEW 的字段定义在 SELECT 别名里（WDM 视图常见），解析别名即可满足表/字段校验。
_VIEW_RE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?\s*"
    rf"({_QUALIFIED_NAME})"
    r"\s*(?:\([^)]*\))?\s+AS\s+",
    re.IGNORECASE,
)


def _match_paren(sql: str, open_idx: int) -> int:
    """从 open_idx 处的 '(' 找到配对的 ')'，考虑字符串字面量。返回 ')' 下标，找不到返回 -1。"""
    depth, i, in_str = 0, open_idx, False
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            # 处理 '' 转义
            if in_str and i + 1 < len(sql) and sql[i + 1] == "'":
                i += 2
                continue
            in_str = not in_str
        elif not in_str:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return -1


def _select_alias(item: str) -> str:
    item = (item or "").strip()
    m = re.search(r'\bAS\s+[`"]?([A-Za-z_][\w$#]*)[`"]?\s*$', item, re.IGNORECASE)
    if m:
        return m.group(1)
    if re.fullmatch(
        r'(?:[`"]?[A-Za-z_][\w$#]*[`"]?\s*\.\s*)?[`"]?[A-Za-z_][\w$#]*[`"]?',
        item,
    ):
        return _split_object_name(item)[1]
    return ""


def _view_columns(sql: str, select_idx: int) -> list[Column]:
    """从 CREATE VIEW ... AS SELECT 的顶层选择列表提取别名作为列名。"""
    n = len(sql)
    i = select_idx
    while i < n and sql[i].isspace():
        i += 1
    if sql[i:i + 6].upper() != "SELECT":
        return []
    i += 6
    body_start = j = i
    depth = 0
    in_single = in_double = in_backtick = False
    from_idx = -1
    while j < n:
        ch = sql[j]
        if in_single:
            if ch == "'":
                if j + 1 < n and sql[j + 1] == "'":
                    j += 2
                    continue
                in_single = False
            j += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            j += 1
            continue
        if in_backtick:
            if ch == "`":
                in_backtick = False
            j += 1
            continue
        if ch == "'":
            in_single = True
            j += 1
            continue
        if ch == '"':
            in_double = True
            j += 1
            continue
        if ch == "`":
            in_backtick = True
            j += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                break
        elif depth == 0 and sql[j:j + 4].upper() == "FROM":
            before = sql[j - 1] if j > 0 else " "
            after = sql[j + 4] if j + 4 < n else " "
            if not (before.isalnum() or before in "_$#`\"") and not (
                    after.isalnum() or after in "_$#`\""):
                from_idx = j
                break
        j += 1
    if from_idx < 0:
        return []
    body = re.sub(r"^\s*DISTINCT\s+", "", sql[body_start:from_idx],
                  count=1, flags=re.IGNORECASE)
    cols: list[Column] = []
    for item in _split_top_level(body):
        alias = _select_alias(item)
        if alias:
            cols.append(Column(name=alias, type_raw="", kind="other"))
    return cols


def parse_ddl(text: str) -> list[Table]:
    if not text or not text.strip():
        return []
    inline_notes = _scan_inline_notes(text)
    table_comments: dict[str, str] = getattr(_scan_inline_notes, "table_comments", {}) or {}
    sql = _strip_comments(text)
    tables: list[Table] = []

    objs: list[tuple[int, str, re.Match]] = []
    objs.extend((m.start(), "table", m) for m in _TABLE_RE.finditer(sql))
    objs.extend((m.start(), "view", m) for m in _VIEW_RE.finditer(sql))
    objs.sort(key=lambda x: x[0])

    for _, kind, m in objs:
        schema, name = _split_object_name(m.group(1))
        if kind == "view":
            cols = _view_columns(sql, m.end())
            if cols:
                tables.append(Table(schema=schema, name=name, columns=cols))
            continue

        body_start = m.end() - 1
        body_end = _match_paren(sql, body_start)
        if body_end < 0:
            continue
        body = sql[body_start + 1: body_end]
        after = sql[body_end + 1: body_end + 800]

        tbl = Table(schema=schema, name=name)
        for seg in _split_top_level(body):
            up = seg.upper()
            # 表级约束
            if re.match(r"^(CONSTRAINT\s+\S+\s+)?PRIMARY\s+KEY", up):
                cols = re.search(r"\(([^)]*)\)", seg)
                if cols:
                    tbl.primary_key = [c.strip().strip('"`[]') for c in cols.group(1).split(",") if c.strip()]
                continue
            if re.match(r"^(CONSTRAINT\s+\S+\s+)?(UNIQUE|FOREIGN\s+KEY|CHECK|KEY|INDEX)\b", up):
                continue
            col = _parse_seg(seg)
            if col:
                tbl.columns.append(col)

        # 主键标记回填（列级 PRIMARY KEY 已在 _parse_seg 处理，此处补表级）
        pk_set = {p.upper() for p in tbl.primary_key}
        for c in tbl.columns:
            if c.name.upper() in pk_set:
                c.is_pk = True
                c.nullable = False

        # 行内注释里的数据字典信息
        for c in tbl.columns:
            note = inline_notes.get((tbl.name.upper(), c.name.upper()))
            if not note:
                continue
            clean, domain, values, fk, lo, hi = _parse_marks(note)
            if clean and not c.comment:
                c.comment = clean
            c.domain, c.domain_values, c.fk = domain, values, fk
            c.range_lo, c.range_hi = lo, hi

        # 分区字段（Hive）
        pm = re.search(r"PARTITIONED\s+BY\s*\(([^)]*)\)", after, re.IGNORECASE)
        if pm:
            for seg in _split_top_level(pm.group(1)):
                nm = seg.strip().split()[0].strip('"`') if seg.strip() else ""
                if nm:
                    tbl.partitioned_by.append(nm)

        # Hive 表级 COMMENT '...'（紧跟字段列表右括号之后）
        tcm = re.match(r"\s*COMMENT\s+'((?:[^']|'')*)'", after, re.IGNORECASE)
        if tcm and not tbl.comment:
            tbl.comment = tcm.group(1).replace("''", "'")

        # 表注释：头部 "-- 表名　中文名" 这种写法要认。
        # 不认的话，本工具导出的 DDL 再读回来时表中文名全丢，
        # 报告里"中文名"一列全是空的 —— 生成和解析必须是可往返的。
        if not tbl.comment:
            tbl.comment = table_comments.get(tbl.name.upper(), "")

        if tbl.columns:
            tables.append(tbl)

    # 表注释 / 字段注释
    for cm in re.finditer(
        r"COMMENT\s+ON\s+(TABLE|COLUMN)\s+([\w.$#`\"]+)\s+IS\s+'((?:[^']|'')*)'",
        text, re.IGNORECASE,
    ):
        kind, target, comment = cm.group(1).upper(), cm.group(2), cm.group(3).replace("''", "'")
        target = re.sub(r'[`"]', "", target)
        if kind == "TABLE":
            for t in tables:
                if t.full_name.upper() == target.upper() or t.name.upper() == target.upper():
                    t.comment = comment
        else:
            tname, _, cname = target.rpartition(".")
            for t in tables:
                if t.full_name.upper() == tname.upper() or t.name.upper() == tname.upper():
                    for c in t.columns:
                        if c.name.upper() == cname.upper():
                            clean, domain, values, fk, lo, hi = _parse_marks(comment)
                            c.comment = clean
                            # COMMENT ON 是权威来源，但只有它带了标记才覆盖行内注释里的值域
                            if domain:
                                c.domain, c.domain_values = domain, values
                                c.range_lo, c.range_hi = lo, hi
                            if fk:
                                c.fk = fk
    return tables


def _parse_seg(seg: str) -> Column | None:
    seg = seg.strip().rstrip(",")
    if not seg:
        return None
    up = seg.upper()
    # 约束关键字必须带词边界。用 startswith("INDEX") 会把 INDEX_ENNM（指标英文名）、
    # INDEX_RESULT 这类**正常字段名**当成索引定义跳过，字段凭空消失。
    # 表级约束都是 "KEY (...)" / "INDEX ..." 这种关键字后面跟空白或括号的形态，
    # 而字段名后面一定跟类型，不会出现这两种。
    if re.match(r"^(PRIMARY\s+KEY|UNIQUE\b|FOREIGN\s+KEY|CHECK\s*\(|CONSTRAINT\b|"
                r"KEY\s*\(|INDEX\s+(?!_)|FULLTEXT\b|SPATIAL\b)", up):
        return None
    m = re.match(r'^[`"]?([A-Za-z_][\w$#]*)[`"]?\s+([A-Za-z_][\w$#]*(?:\s*\([^)]*\))?(?:\s+UNSIGNED)?)', seg)
    if not m:
        return None
    name, type_raw = m.group(1), m.group(2)
    col = Column(name=name, type_raw=type_raw, kind=_classify(type_raw))
    _parse_type(type_raw, col)
    col.nullable = "NOT NULL" not in up
    col.is_pk = "PRIMARY KEY" in up
    if col.is_pk:
        col.nullable = False
    dm = re.search(r"DEFAULT\s+('[^']*'|[\w.()+-]+)", seg, re.IGNORECASE)
    if dm:
        col.default = dm.group(1)
    # 行内注释（MySQL）
    im = re.search(r"COMMENT\s+'((?:[^']|'')*)'", seg, re.IGNORECASE)
    if im:
        col.comment = im.group(1).replace("''", "'")
    return col


#: 结果表候选的字段特征。只用于"目标表为空时把候选表带进上下文"，
#: 不直接改写 target_table —— 猜出来的表名不能冒充需求依据。
_FLAG_COL_RE = re.compile(r"(_FLG|_FLAG|_YN|_IND)$", re.IGNORECASE)
_METRIC_COL_RE = re.compile(r"(INDEX_ENNM|INDEX_RESULT|METRIC_|INDCN_)", re.IGNORECASE)
_CUST_KEY_RE = re.compile(r"(CUST_NO|CUST_ID|CUSTOMER_NO|CUST_CODE)", re.IGNORECASE)
_RESULT_NAME_RE = re.compile(r"(_RES|_RESULT|^IDM_|^ADM_)", re.IGNORECASE)


def candidate_target_tables(
    tables: list[Table],
    source_tables: list[str] | None = None,
    dtu_type: str = "",
    limit: int = 3,
) -> list[str]:
    """从 DDL 里找可能是加工结果表的候选，只给生成环节做上下文，不落库。

    为什么需要：打标/汇总类功能点的 target_table 为空时，只把源表 DDL 发给模型，
    模型就只能查源表，结果表标记值永远验不到。候选表是提示，不是结论，
    界面上仍标"目标表待确认"。
    """
    if dtu_type not in ("derive", "aggregate", "load"):
        return []
    src = {n.split(".")[-1].upper() for n in (source_tables or []) if n}
    scored: list[tuple[int, str]] = []
    for t in tables:
        if t.name.upper() in src:
            continue
        cols = [c.name.upper() for c in t.columns]
        score = 0
        if any(_FLAG_COL_RE.search(c) for c in cols):
            score += 3
        if any(_METRIC_COL_RE.search(c) for c in cols):
            score += 3
        if any(_CUST_KEY_RE.search(c) for c in cols):
            score += 1
        if _RESULT_NAME_RE.search(t.name):
            score += 2
        if t.comment and re.search(r"(结果|指标|标签)", t.comment):
            score += 1
        # 阈值 5：只有"标记/指标字段 + 客户键"或"结果表命名 + 特征"的组合才够格。
        # 阈值 4 会把带 FLG 字段的 FDM 源表也拉进来，候选一多，提示本身就失去指向性。
        if score >= 5:
            scored.append((score, t.full_name))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [name for _, name in scored[:limit]]


def extract_for(text: str, names: list[str], max_chars: int = 12000) -> str:
    """按表名从原始 DDL 里裁出建表段落，控制 prompt 体积。

    为什么不重新渲染成 SQL：原文的注释、约束名、类型细节对模型判断很关键，
    重新拼装容易丢信息，也可能拼出语法不对的 DDL。
    """
    if not text or not names:
        return text[:max_chars] if text else ""
    wanted = {n.upper() for n in names}
    chunks: list[str] = []
    found: list[tuple[int, str, re.Match]] = []
    found.extend((m.start(), "table", m) for m in _TABLE_RE.finditer(text))
    found.extend((m.start(), "view", m) for m in _VIEW_RE.finditer(text))
    found.sort(key=lambda x: x[0])
    # 直接在原文上定位，保留注释与排版（注释里的字段口径说明对模型很有用）
    for _, kind, m in found:
        schema, name = _split_object_name(m.group(1))
        full = f"{schema}.{name}".upper() if schema else name.upper()
        short = name.upper()
        if full not in wanted and short not in wanted:
            continue
        start = m.start()
        if kind == "table":
            body_start = m.end() - 1
            body_end = _match_paren(text, body_start)
            if body_end < 0:
                continue
            end = body_end + 1
            # 带上随后的 PARTITIONED BY / STORED AS / 分号
            tail = text[end: end + 400]
            semi = tail.find(";")
            if semi >= 0:
                end = end + semi + 1
        else:
            semi = text.find(";", m.end())
            next_hdr = text.find("\n--", m.end())
            limit = m.end() + 12000
            stops = [x for x in (semi, next_hdr) if 0 <= x <= limit]
            end = min(stops) if stops else min(len(text), limit)
            if semi >= 0 and end == semi:
                end += 1
        chunks.append(text[start:end].strip())
    if not chunks:
        # 名字对不上（模型给的 schema 前缀不同），退回全文
        return text[:max_chars]
    joined = "\n\n".join(chunks)
    return joined[:max_chars]


def summarize(tables: list[Table]) -> str:
    """给前端/日志用的一行摘要。"""
    if not tables:
        return "未识别到建表语句"
    cols = sum(len(t.columns) for t in tables)
    names = "、".join(t.name for t in tables[:5])
    more = "" if len(tables) <= 5 else f" 等 {len(tables)} 张"
    return f"识别 {len(tables)} 张表 / {cols} 个字段：{names}{more}"
