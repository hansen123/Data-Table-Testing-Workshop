"""可追溯性审计：检查功能点、用例、SQL 里的每一条陈述能不能在原文/DDL 里找到依据。

为什么必须有这个模块：
LLM 最危险的输出不是明显的错误，而是**看起来完全合理的编造** ——
字段名编得符合命名规范、表名编得符合分层习惯、期望值编得像真的算过。
这类内容执行时可能碰巧不报错（字段名恰好同名），也可能报错但已经浪费一轮返工。
所以不能靠"提示词里写了不要编"来保证，必须在产出后做机器可验的溯源检查。

三条硬规则：
1. 功能点的依据引用必须在需求原文里**逐字**存在（去空白后做子串匹配）
2. 表和字段必须来自 DDL —— 表名好查，字段名要抠 SQL 里的标识符
3. 期望值必须能说清来源（造数推算 / 需求原文 / 业务约束），说不清就标红

审计结果分级：error 是明确的编造，warn 是可疑但可能误判，info 是提示。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import ddl as ddlmod
from . import knowledge, sqllex

# SQL 关键字与常见函数，识别字段名时要排掉，否则满屏误报
_SQL_NOISE = {
    "SELECT", "FROM", "WHERE", "AND", "OR", "NOT", "NULL", "IS", "IN", "AS", "ON",
    "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "GROUP", "BY", "ORDER", "HAVING",
    "CASE", "WHEN", "THEN", "ELSE", "END", "INSERT", "INTO", "VALUES", "UPDATE",
    "SET", "DELETE", "CREATE", "TABLE", "PRIMARY", "KEY", "CONSTRAINT", "DEFAULT",
    "UNION", "ALL", "DISTINCT", "LIMIT", "OFFSET", "ASC", "DESC", "WITH", "EXISTS",
    "BETWEEN", "LIKE", "COUNT", "SUM", "AVG", "MIN", "MAX", "ABS", "ROUND", "COALESCE",
    "NVL", "IFNULL", "CAST", "TO_CHAR", "TO_DATE", "TO_NUMBER", "TRUNC", "DECIMAL",
    "NUMBER", "VARCHAR", "VARCHAR2", "DATE", "INT", "INTEGER", "ROWNUM", "DUAL",
    "CURRENT_DATE", "SYSDATE", "NOW", "SUBSTR", "LENGTH", "UPPER", "LOWER", "TRIM",
    "OVER", "PARTITION", "ROW_NUMBER", "RANK", "DENSE_RANK", "STDDEV", "VARIANCE",
    "MOD", "FLOOR", "CEIL", "POWER", "SQRT", "SIGN", "NULLIF", "GREATEST", "LEAST",
    "PASS", "FAIL", "ACTUAL", "EXPECTED", "T", "X",
    # 连接与窗口相关：漏了 FULL 会把 `FULL OUTER JOIN` 当成字段名
    "FULL", "CROSS", "NATURAL", "USING", "ROWS", "RANGE", "PRECEDING",
    "FOLLOWING", "CURRENT", "ROW", "FILTER", "WITHIN", "KEEP", "OVERFLOW",
    # Oracle 12c 取前 N 行子句 FETCH FIRST|NEXT n {ROWS|PERCENT ROWS} ONLY [WITH TIES]：
    # 不收这六个词，审计就把 FETCH/FIRST/ONLY 报成「DDL 中不存在的标识符」（2026-11-30 挂账）
    "FETCH", "FIRST", "NEXT", "ONLY", "PERCENT", "TIES",
    # 只读核查自己的词汇，会出现在用例描述里，但不是字段
    "NOT_NULL", "UNIQUE", "DOMAIN", "COVERAGE", "RECONCILE", "TIMELINESS",
    "NORMAL", "BOUNDARY", "EXCEPTION",
}

_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b")


def _strip_literals(text: str) -> str:
    """去掉单引号字符串字面量，只留代码部分。

    纵表场景里指标名是**数据值**：INDEX_ENNM='CO_CUST_GSP_ENTP_FLG'。
    不剥掉就会把 CO_CUST_GSP_ENTP_FLG 当成字段引用，报"DDL 中没有这个字段" ——
    10 个指标 = 20 条误报 。误报一多，真正该看的告警就被埋掉了，
    审计也就形同虚设。
    """
    return re.sub(r"'(?:[^']|'')*'", " ", text or "")
_QUALIFIED_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\b")
_AS_ALIAS_RE = re.compile(r"\bAS\s+([A-Za-z_][A-Za-z0-9_]*)", re.I)
_TABLE_ALIAS_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s+(?:AS\s+)?([A-Za-z_][\w$#]*)",
    re.I,
)
# 写入目标（造数/清数脚本）：INSERT INTO / UPDATE / TABLE 后的表名，带引号也认
_QSEG = r'(?:[A-Za-z_][\w$#]*|"[^"]+"|`[^`]+`)'
_DML_TARGET_RE = re.compile(
    r"\b(?:INTO|UPDATE|TABLE)\s+(" + _QSEG + r"(?:\." + _QSEG + r")?)", re.I
)


@dataclass
class Finding:
    level: str          # error / warn / info
    scope: str          # point / case / sql
    ref: str            # TC-001 / 功能点名 / 脚本编号
    code: str           # NO_EVIDENCE / UNKNOWN_COLUMN / FABRICATED_VALUE / ...
    message: str

    def as_dict(self) -> dict:
        return {"level": self.level, "scope": self.scope, "ref": self.ref,
                "code": self.code, "message": self.message}


@dataclass
class AuditResult:
    findings: list[Finding] = field(default_factory=list)
    checked_points: int = 0
    checked_cases: int = 0
    checked_sql: int = 0
    # 可追溯功能点的占比（0-1）：引文能在原文里找到，且引用的表都在 DDL 里
    evidence_ratio: float = 1.0
    coverage: dict = field(default_factory=dict)

    def add(self, level: str, scope: str, ref: str, code: str, msg: str) -> None:
        self.findings.append(Finding(level, scope, ref, code, msg))

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "error"]

    @property
    def warns(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "warn"]

    def summary(self) -> str:
        n_err, n_warn = len(self.errors), len(self.warns)
        if not n_err and not n_warn:
            return f"审计通过：{self.checked_points} 个功能点、{self.checked_cases} 条用例、{self.checked_sql} 份 SQL 全部有据可查"
        return (f"审计发现 {n_err} 处无依据、{n_warn} 处可疑"
                f"（检查了 {self.checked_points} 个功能点、{self.checked_cases} 条用例、"
                f"{self.checked_sql} 份 SQL）")


def _strip_noise(sql: str) -> str:
    """去注释与字符串、保留引号标识符（实现统一到 sqllex）。"""
    return sqllex.strip_literals(sql)


def _read_tables(sql: str) -> set[str]:
    """SQL 的 FROM/JOIN 里读取的物理表名（实现统一到 sqllex）。"""
    return sqllex.tables_in_sql(sql)


def _norm_text(s: str) -> str:
    """比对依据用：去掉所有空白与标点差异，只留实质字符。"""
    return re.sub(r"[\s\u3000，,。.；;：:、（）()「」『』\"'`]+", "", s or "").lower()


def quote_in_source(quote: str, source: str) -> bool:
    """依据引用是否真的出自原文。

    用"去标点后子串匹配"而不是精确匹配：模型经常在引用时改动标点或空格，
    那不算编造；但如果整句话的意思都对不上，就是编的。
    """
    q, s = _norm_text(quote), _norm_text(source)
    if not q:
        return False
    if q in s:
        return True
    # 长引用允许一定比例的字面重合（模型可能截取得不精确）
    if len(q) >= 12:
        window = len(q)
        for i in range(0, max(1, len(s) - window + 1), 4):
            seg = s[i:i + window]
            common = sum(1 for a, b in zip(q, seg) if a == b)
            if common / window >= 0.85:
                return True
    return False


_QUOTED_RE = re.compile(r"['\"‘’“”`「」『』]([^'\"‘’“”`「」『』]{1,60})['\"‘’“”`「」『』]")
_DATE_TOKEN_RE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_PCT_RE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*[%％]")
_NUM_TOKEN_RE = re.compile(r"(?<![0-9A-Za-z_.])(\d{3,}(?:\.\d+)?|\d+\.\d+)(?![0-9A-Za-z_.])")


def _alnum_norm(s: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", (s or "").lower())


def requirement_basis_check(claim: str, source: str,
                            known: set[str] | None = None
                            ) -> tuple[list[str], list[str]]:
    """核对标注「来自需求原文」的用例说明（标题/核查方式/期望说明/期望值）。

    关键片段必须能在原文里找到：引号里的取值、日期（2026-12-07 与 20261207 等价）、
    百分比与数值阈值、带下划线的字段/表编码（存在于 DDL 的也放行）。
    返回 (核对到的片段, 找不到的片段)；两者都空表示说明里没有可核对的关键片段。
    """
    claim = claim or ""
    source = source or ""
    src_alnum = _alnum_norm(source)
    src_dates = {re.sub(r"\D", "", d) for d in _DATE_TOKEN_RE.findall(source)}
    src_dates |= set(re.findall(r"(?<!\d)(\d{8})(?!\d)", source))
    src_pcts = {float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*[%％]", source)}
    src_nums = {float(x) for x in re.findall(r"\d+(?:\.\d+)?", source)}
    known_up = {k.upper() for k in (known or set())}
    checked: list[str] = []
    missing: list[str] = []

    def _record(token: str, ok: bool) -> None:
        if ok:
            if token not in checked:
                checked.append(token)
        elif token not in missing:
            missing.append(token)

    for q in _QUOTED_RE.findall(claim):
        norm = _alnum_norm(q)
        if len(norm) >= 2:
            _record(q, norm in src_alnum)
    rest = _QUOTED_RE.sub(" ", claim)

    for d in _DATE_TOKEN_RE.findall(rest):
        _record(d, re.sub(r"\D", "", d) in src_dates)
    rest = _DATE_TOKEN_RE.sub(" ", rest)

    for p in _PCT_RE.findall(rest):
        _record(f"{p}%", float(p) in src_pcts)
    rest = _PCT_RE.sub(" ", rest)

    for tok in _IDENT_RE.findall(rest):
        up = tok.upper()
        if "_" not in tok or len(tok) < 4 or up in _SQL_NOISE:
            continue
        ok = up in known_up or re.search(
            r"(?<![A-Za-z0-9_])" + re.escape(tok) + r"(?![A-Za-z0-9_])",
            source, re.I) is not None
        _record(tok, ok)

    for n in _NUM_TOKEN_RE.findall(rest):
        _record(n, float(n) in src_nums)

    return checked, missing


_CTE_RE = re.compile(r"(?:WITH\b|,)\s*([A-Za-z_][A-Za-z0-9_]*)\s+AS\s*\(", re.I)
_DERIVED_RE = re.compile(r"\)\s*(?:AS\s+)?([A-Za-z_][A-Za-z0-9_]*)")


def aliases_in(sql: str) -> set[str]:
    """SQL 里定义出来的名字：AS 别名、CTE 名、派生表别名、表别名。

    这些不是列，出现在别处（比如用例描述里）也不该被当成"字段不存在"。
    """
    s = _strip_noise(sql or "")
    names = {m.group(1).upper() for m in _AS_ALIAS_RE.finditer(s)}
    names |= {m.group(1).upper() for m in _CTE_RE.finditer(s)}
    for m in _DERIVED_RE.finditer(s):
        nm = m.group(1).upper()
        if nm not in _SQL_NOISE:
            names.add(nm)
    for m in _TABLE_ALIAS_RE.finditer(s):
        names.add(m.group(2).upper())
    return names


def columns_in_sql(sql: str, schema: dict[str, set[str]]) -> tuple[set[str], set[str]]:
    """从 SQL 里抠出被引用的列名，返回 (可识别列, 可疑标识符)。

    这是个启发式：SQL 里的标识符既可能是列名，也可能是别名、函数名、关键字。
    把别名和关键字排掉之后，剩下的如果不在 DDL 字段集合里，就是可疑的编造。
    """
    s = _strip_noise(sql)
    aliases = aliases_in(sql)

    all_cols: set[str] = set()
    for cols in schema.values():
        all_cols |= {c.upper() for c in cols}

    known: set[str] = set()
    suspect: set[str] = set()

    # 形如 t.col 的限定名：只校验 col 部分
    for m in _QUALIFIED_RE.finditer(s):
        col = m.group(2).upper()
        if col in all_cols:
            known.add(col)
        elif col not in _SQL_NOISE and col not in aliases:
            suspect.add(col)

    # 裸标识符
    for m in _IDENT_RE.finditer(s):
        ident = m.group(1)
        up = ident.upper()
        if up in _SQL_NOISE or up in aliases or up in all_cols:
            if up in all_cols:
                known.add(up)
            continue
        # 紧跟左括号的是函数名
        tail = s[m.end():m.end() + 2].lstrip()
        if tail.startswith("("):
            continue
        suspect.add(up)

    # 表名本身会出现在 FROM 后面，不该算列。
    # FROM/JOIN 用 sqllex 提取而不是正则：Oracle 产出常写 "SCHEMA"."TABLE" 带引号形式，
    # 旧正则只认裸标识符，TC-012 的 FROM "DWD_CUST_ACCT_SUM" 就被报成不存在标识符。
    for full in _read_tables(sql):
        suspect.discard(full)
        suspect.discard(full.split(".")[-1])
        suspect.discard(full.split(".")[0])
    # 写入目标 sqllex 不扫（它只管读取侧），这里补上，带引号也认
    for m in _DML_TARGET_RE.finditer(s):
        up_full = m.group(1).replace('"', "").replace("`", "").upper()
        suspect.discard(up_full)
        suspect.discard(up_full.split(".")[-1])
        suspect.discard(up_full.split(".")[0])

    return known, suspect


def audit_project(project, *, strict_columns: bool = True, db=None) -> AuditResult:
    """审计一个项目的全部产出。

    db 传入时复用调用方会话，并只查一次全局字典是否存在；
    不传时保持兼容（内部开一次会话）。此前是在"每个用例"里开新会话，
    既跨层又在生成事务未提交时读到旧快照。
    """
    res = AuditResult()
    tables = ddlmod.parse_ddl(project.ddl_text or "")
    schema = {t.name.upper(): set(t.col_names) for t in tables}
    schema_full = {t.full_name.upper(): set(t.col_names) for t in tables}
    schema_all = {**schema, **schema_full}
    all_cols = set()
    for cols in schema_all.values():
        all_cols |= {c.upper() for c in cols}

    req_text = project.req_text or ""
    rules_text = project.rule_notes or ""
    source_all = (req_text if req_text.strip() else (project.ddl_text or "")) + "\n" + rules_text

    points = list(project.points)
    res.checked_points = len(points)

    # 字典是否存在与用例无关，整个审计只查一次
    if db is not None:
        dict_has_entries = knowledge.has_entries(db)
    else:
        from .db import SessionLocal
        with SessionLocal() as _s:
            dict_has_entries = knowledge.has_entries(_s)

    # 规则行 id → group_key，用于核对 SQL 依据里的 rule#id 是否真实存在、是否对得上槽位
    rule_groups = None

    def _rule_group_key(rid: int):
        nonlocal rule_groups
        if rule_groups is None:
            from sqlalchemy import select as _select
            from .models import CaseRule
            if db is not None:
                rows = db.execute(_select(CaseRule.id, CaseRule.group_key)).all()
            else:
                from .db import SessionLocal
                with SessionLocal() as _s:
                    rows = _s.execute(
                        _select(CaseRule.id, CaseRule.group_key)).all()
            rule_groups = {int(i): (gk or "") for i, gk in rows}
        return rule_groups.get(rid)

    # 用例说明里引用的字段/表编码，DDL 里存在的也算有据（SUSPECT_COLUMN 另查）
    ddl_known = set(all_cols) | set(schema_all)

    # 需求里的「指标英文名称：CO_CUST_XXX_FLG」是指标名，属于**数据值**。
    # 纵表把指标名存在 INDEX_ENNM 的取值里，DDL 当然没有这一列 ——
    # 不把这些排除掉，10 个指标会报 20 条"字段不存在"，全是误报。
    metric_codes: set[str] = set()
    for fp in points:
        for m in re.finditer(
            r"指标英文名[称]*\s*[：:]\s*([A-Za-z][A-Za-z0-9_]{3,})",
            (fp.logic_summary or "") + "\n" + (fp.source_quote or ""),
        ):
            metric_codes.add(m.group(1).upper())
    with_evidence = 0
    for fp in points:
        # 一个功能点只有「引用真实 + 表真实」才算可追溯。
        # 只数引用的话，会出现「可追溯性 100%、5 处无依据」这种自相矛盾的结论 ——
        # 引文抄对了，但引用的表在 DDL 里根本不存在，同样无法核实。
        point_ok = False
        # 1) 依据引用必须出自原文
        quote = (fp.source_quote or "").strip()
        if not quote:
            res.add("warn", "point", fp.name[:30], "NO_EVIDENCE",
                    "该功能点没有标注需求依据（source_quote 为空），无法确认它来自需求而不是推断")
        elif not quote_in_source(quote, source_all):
            res.add("error", "point", fp.name[:30], "FAKE_QUOTE",
                    f"依据引用在需求原文中找不到：「{quote[:50]}」")
        else:
            point_ok = True

        # 2) 引用的表和字段必须在 DDL 里
        names = [n for n in ([fp.target_table] + list(fp.source_tables or [])) if n]
        if tables:
            for n in names:
                if n.upper() not in schema_all:
                    point_ok = False
                    res.add("error", "point", fp.name[:30], "UNKNOWN_TABLE",
                            f"引用了 DDL 中不存在的表：{n}")

        # 2.1) 目标表缺失/未被验证：可追溯性 100% 不代表用例验到了加工结果。
        # 这条单独告警，避免"引用都对、断言全在源表上"的假达标。
        tgt = (fp.target_table or "").strip()
        if not tgt and fp.dtu_type in ("derive", "aggregate", "load"):
            cands = ddlmod.candidate_target_tables(
                tables, fp.source_tables or [], fp.dtu_type or "")
            hint = (f"候选结果表：{'、'.join(cands)}，请确认" if cands
                    else "请在 DDL 中补上结果表，或明确加工落表位置")
            res.add("warn", "point", fp.name[:30], "TARGET_MISSING",
                    f"未标注目标表，无法确认用例验证的是正确的落表对象；{hint}")
        elif tgt and fp.cases:
            scripts = [c.script for c in fp.cases if c.script]
            tgt_short = tgt.split(".")[-1].upper()
            referenced = any(
                tgt_short in "\n".join([sc.setup_sql or "", sc.act_sql or "",
                                        sc.assert_sql or "", sc.teardown_sql or ""]).upper()
                for sc in scripts
            )
            if scripts and not referenced:
                res.add("warn", "point", fp.name[:30], "TARGET_UNVERIFIED",
                        f"目标表 {tgt} 未出现在任何脚本中，用例可能只查了源表，"
                        "没有验证加工结果")

        if point_ok:
            with_evidence += 1
        # 3) 逻辑描述里提到的字段名是否存在
        if strict_columns and all_cols:
            for token in _IDENT_RE.findall(_strip_literals(fp.logic_summary or "")):
                up = token.upper()
                if (up in _SQL_NOISE or up in all_cols or up in schema_all
                        or up in metric_codes):
                    continue
                # 只对"看起来像字段名"的报（全大写且含下划线，或长度>3的英文）
                if (up.isupper() and "_" in up) or (len(up) > 3 and up.isascii()):
                    res.add("warn", "point", fp.name[:30], "SUSPECT_COLUMN",
                            f"逻辑描述里提到 {token}，DDL 中没有这个字段")
                    break

        # 4) 用例
        for c in fp.cases:
            res.checked_cases += 1
            ref = c.case_code or c.title[:16]
            if not (c.expected_desc or "").strip():
                res.add("error", "case", ref, "NO_EXPECTED",
                        "用例没有预期结果，无法判定通过与否")
            # 期望值来源必须说清
            if (c.expected_value or "").strip() and not (c.expected_desc or "").strip():
                res.add("warn", "case", ref, "VALUE_WITHOUT_BASIS",
                        f"给了期望值 {c.expected_value} 但没写依据，无法确认这个数是怎么来的")
            basis = (c.value_basis or "").strip()
            if not basis:
                res.add("warn", "case", ref, "NO_BASIS",
                        f"期望值 {c.expected_value or '（空）'} 没有标注来源，按推断处理")
            elif basis == "model_inferred":
                res.add("warn", "case", ref, "INFERRED_VALUE",
                        f"期望值 {c.expected_value} 是模型推断的，不是需求规定也不是造数推算，需人工确认")
            elif basis == "from_dictionary":
                # 字典依据是硬事实，视为有依据；但字典为空时这个标注就是编造
                if not dict_has_entries:
                    res.add("warn", "case", ref, "NO_BASIS",
                            f"期望值 {c.expected_value} 标注来自字典，但字典为空，按推断处理")
            elif basis == "from_requirement":
                # 标注"来自需求原文"就必须能在原文里找到对应片段，不能只在提示词里要求
                claim = " ".join(x for x in (c.title, c.test_data_desc,
                                             c.expected_desc, c.expected_value) if x)
                checked, missing = requirement_basis_check(claim, source_all, ddl_known)
                if missing:
                    res.add("warn", "case", ref, "REQ_BASIS_UNVERIFIED",
                            "标注依据来自需求原文，但关键片段在原文里找不到："
                            + "、".join(missing[:6]))
                elif not checked:
                    res.add("warn", "case", ref, "REQ_BASIS_UNVERIFIED",
                            "标注依据来自需求原文，但说明里没有可核对到原文的关键片段"
                            "（字段/取值/阈值），无法确认")
            if (c.slot or "").strip().startswith("rule.") and basis and basis != "from_rules":
                res.add("warn", "case", ref, "BASIS_MISMATCH",
                        f"用例来自内置规则槽位 {c.slot}，但 value_basis 标为 {basis}"
                        "（应为 from_rules）")
            # 造数描述里提到的字段是否真实存在
            if strict_columns and all_cols:
                # 用例自己 SQL 里定义过的别名（AS TOT_LMT、CTE base 等）不是字段，
                # 描述里提到它们是正常的，不能报"字段不存在"
                own = set()
                if c.script:
                    for fld in ("setup_sql", "act_sql", "assert_sql", "teardown_sql"):
                        own |= aliases_in(getattr(c.script, fld) or "")
                for token in _IDENT_RE.findall(_strip_literals(c.test_data_desc or "")):
                    up = token.upper()
                    if (up in _SQL_NOISE or up in all_cols or up in own
                            or up in metric_codes or up in schema_all):
                        continue
                    # 判据用原始大小写：之前拿 up（已转大写）做 isupper，恒为真，
                    # 结果 not_null 这种小写维度名也被报成字段不存在
                    # 带分层前缀的是表名（FDM_CUST / IDM_XXX），不是字段
                    if token.startswith(("ODS_", "DWD_", "DWS_", "DWB_", "DIM_",
                                         "FDM_", "IDM_", "ADM_", "APP_", "ADS_")):
                        continue
                    if token.isupper() and "_" in token and len(token) > 3:
                        res.add("warn", "case", ref, "SUSPECT_COLUMN",
                                f"用例描述里提到 {token}，DDL 中没有这个字段")
                        break

            # 5) SQL
            sc = c.script
            if not sc:
                continue
            res.checked_sql += 1
            combined = "\n".join([sc.setup_sql or "", sc.act_sql or "", sc.assert_sql or ""])
            # 契约检查：断言必须能机器判定
            if sc.assert_sql and "actual" not in (sc.assert_sql or "").lower():
                res.add("error", "sql", ref, "NO_CONTRACT",
                        "断言 SQL 里没有 actual 列，执行器无法判定结果")
            # 表名必须来自 DDL：注释里提到的关联表不是物理表，不能直接 FROM/JOIN
            if tables:
                all_sql = "\n".join([sc.setup_sql or "", sc.act_sql or "",
                                     sc.assert_sql or "", sc.teardown_sql or ""])
                unknown = sorted(
                    t for t in _read_tables(all_sql)
                    if t not in schema_all and t.rsplit(".", 1)[-1] not in schema_all
                )
                if unknown:
                    res.add("error", "sql", ref, "UNKNOWN_TABLE",
                            "SQL 引用了 DDL 中不存在的表：" + "、".join(unknown[:6]))
            if all_cols and strict_columns:
                known, suspect = columns_in_sql(combined, schema_all)
                # 过滤掉明显是业务缩写但确实不存在的：只在成规模时报
                real_suspect = {x for x in suspect if len(x) > 2}
                if real_suspect:
                    res.add("warn", "sql", ref, "UNKNOWN_COLUMN",
                            "SQL 里出现 DDL 中不存在的标识符：" + "、".join(sorted(real_suspect)[:6]))

            # 5.1) SQL 依据：关键取值（主键/码值范围/阈值）出处必须记录；
            # rule.* 槽位还要指回命中的规则行，引用 id 必须真实且槽位一致
            basis_text = (getattr(sc, "basis", "") or "").strip()
            slot = (c.slot or "").strip()
            if not basis_text:
                res.add("warn", "sql", ref, "NO_SQL_BASIS",
                        "SQL 没有记录依据（basis 为空），主键/码值范围/阈值从哪来无法追溯")
            else:
                rule_ids = [int(x) for x in re.findall(r"rule#(\d+)", basis_text)]
                if slot.startswith("rule.") and not rule_ids:
                    res.add("warn", "sql", ref, "NO_RULE_REF",
                            f"用例来自内置规则槽位 {slot}，"
                            "但 SQL 依据没有指向命中的规则行（rule#id）")
                for rid in dict.fromkeys(rule_ids):
                    gk = _rule_group_key(rid)
                    if gk is None:
                        res.add("error", "sql", ref, "FAKE_RULE_REF",
                                f"SQL 依据引用的规则行 rule#{rid} 在规则库中不存在")
                    elif slot.startswith("rule.") and gk != slot:
                        res.add("error", "sql", ref, "FAKE_RULE_REF",
                                f"SQL 依据引用的规则行 rule#{rid} 属于槽位 "
                                f"{gk or '（非自动槽位）'}，与用例槽位 {slot} 不符")
            if slot.startswith("rule.") and sc.assert_sql:
                from . import coverage as covmod
                sem_err = covmod.check_rule_sql_semantics(slot, sc.assert_sql)
                if sem_err:
                    res.add("warn", "sql", ref, "RULE_SQL_SEMANTIC",
                            f"槽位 {slot} 的断言 SQL 语义存疑：{sem_err}")

    # 只读合规：这是硬要求，单独作为一类审计项。
    # 生成链路有两道闸（提示词 + 落库前过滤），审计是第三道 ——
    # 它不依赖生成逻辑实现得对不对，只看库里躺着的脚本长什么样。
    if getattr(project, "readonly_mode", True) is not False:
        from . import readonly_sql as ro
        bad = []
        for fp in points:
            for c in fp.cases:
                sc = c.script
                if not sc:
                    continue
                hits = []
                for fld in ("setup_sql", "act_sql", "assert_sql", "teardown_sql"):
                    for kw in ro.find_forbidden(getattr(sc, fld) or "",
                                                getattr(project, "dialect", "")):
                        if kw not in hits:
                            hits.append(kw)
                if hits:
                    bad.append((c.case_code, hits))
        if bad:
            sample = "；".join(f"{code}（{'、'.join(kws)}）" for code, kws in bad[:5])
            res.add("error", "sql", f"{len(bad)} 条用例", "NON_READONLY_SQL",
                    f"只读模式下脚本含非查询语句，共 {len(bad)} 条：{sample}"
                    + ("…" if len(bad) > 5 else ""))

    from . import case_rules, coverage as covmod, std_dict
    res.coverage = covmod.build_coverage_proof(project, db=db, tables=tables)
    if not res.coverage["summary"]["mode_note"] and res.checked_cases > 0:
        for pt in res.coverage["points"]:
            missed = [r["label"] for r in pt["auto_rules"] if r["status"] == "missing"]
            if missed:
                res.add(
                    "warn", "point", pt["name"], "RULE_SLOT_MISSING",
                    f"「{pt['layer_label']}」适用规则遍历遗漏 {len(missed)} 项："
                    + "、".join(missed[:6])
                    + ("…" if len(missed) > 6 else ""),
                )

    # SDM 标准数据字典对账：全字段分级提示 + 代码表语义核对 + 字典/SQL码值范围校验
    sd_own = None
    sd_db = db
    if sd_db is None:
        from .db import SessionLocal
        sd_own = SessionLocal()
        sd_db = sd_own
    try:
        sdm_targets: dict[str, ddlmod.Table] = {}
        for fp in points:
            if case_rules.detect_layer(fp) != "sdm":
                continue
            tname = (getattr(fp, "target_table", "") or "").strip().strip('"`').upper()
            short = tname.rsplit(".", 1)[-1]
            tgt = next((t for t in tables if t.full_name.upper() == tname or t.name.upper() == short), None)
            if tgt and tgt.columns:
                sdm_targets[tgt.full_name.upper()] = tgt

        if sdm_targets and std_dict.has_entries(sd_db):
            matches_by_table: dict[str, dict] = {}
            for tkey, tgt in sdm_targets.items():
                m = std_dict.match_table_columns(
                    sd_db, tgt, logic_text=getattr(project, "req_text", "") or ""
                )
                matches_by_table[tkey] = m
                ordinary_missing: list[str] = []
                for col in m["columns"]:
                    if col["status"] in ("code_std_missing", "code_table_missing"):
                        res.add(
                            "warn", "ddl", f"{tgt.full_name}.{col['name']}",
                            "STD_DICT_CODE_MISSING", col["note"],
                        )
                    elif col["status"] == "field_missing":
                        ordinary_missing.append(col["name"])
                    if col["semantic_status"] == "mismatch" and col["semantic_issues"]:
                        res.add(
                            "warn", "ddl", f"{tgt.full_name}.{col['name']}",
                            "CODE_SEMANTIC_MISMATCH",
                            "；".join(col["semantic_issues"]),
                        )
                    if col["range_issues"]:
                        res.add(
                            "warn", "ddl", f"{tgt.full_name}.{col['name']}",
                            "DICT_OUT_OF_STD_RANGE",
                            "；".join(col["range_issues"]),
                        )
                if ordinary_missing:
                    res.add(
                        "warn", "ddl", tgt.full_name, "STD_DICT_FIELD_MISSING",
                        f"SDM 目标表 {tgt.full_name} 有 {len(ordinary_missing)} 个普通字段在标准数据字典中未找到标准定义："
                        + "、".join(ordinary_missing[:10])
                        + ("…" if len(ordinary_missing) > 10 else ""),
                    )

            # 校验 rule.code_valid 断言 SQL 中的码值集合是否都在标准代码表范围内
            for fp in points:
                if case_rules.detect_layer(fp) != "sdm":
                    continue
                tname = (getattr(fp, "target_table", "") or "").strip().strip('"`').upper()
                short = tname.rsplit(".", 1)[-1]
                tm = next(
                    (v for k, v in matches_by_table.items() if k == tname or k.rsplit(".", 1)[-1] == short),
                    None,
                )
                if not tm:
                    continue
                for c in fp.cases:
                    if (c.slot or "").strip() != "rule.code_valid":
                        continue
                    sc = c.script
                    if not sc or not sc.assert_sql:
                        continue
                    out_issues = std_dict.audit_sql_code_range(sc.assert_sql, tm)
                    if out_issues:
                        res.add(
                            "warn", "sql", f"{c.case_code} · {c.title}",
                            "CODE_VALUE_OUT_OF_RANGE", "；".join(out_issues),
                        )
    finally:
        if sd_own is not None:
            sd_own.close()

    if points:
        res.evidence_ratio = with_evidence / len(points)
    return res
