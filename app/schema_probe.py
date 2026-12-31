"""表结构探针：从 DDL 解析结果里推断主键、关联键、打标列、纵表列、指标名。

为什么独立成一层：
这些判断同时被"造数引擎"和"只读核查生成器"使用。此前两边各写一份，
已经漂移出三种不一致：_flag_col 少一种兜底、_metric_code 少搜 source_quote、
timeliness 的列名模式不同。表现是"生成侧认为能验、SQL 侧生成不出来"。

这里只依赖 ddl.Column/Table，不依赖任何 SQL 方言或生成器。
"""
from __future__ import annotations

import re

from .ddl import Column, Table

FLAG_RE = re.compile(r"(_FLG|_FLAG|_YN|_IND)$", re.I)
PIVOT_CODE_NAMES = ("INDEX_ENNM", "INDEX_CODE", "METRIC_CODE", "INDEX_NO")
PIVOT_VAL_NAMES = ("INDEX_RESULT", "METRIC_VALUE", "INDEX_VALUE", "RESULT_VAL")
CUST_KEY_PATTERNS = (r"CUST_NO", r"CUST_ID", r"CUSTOMER_NO", r"CUST_CODE", r"ACCT_NO")
METRIC_CODE_RE = re.compile(
    r"指标英文名[称]*\s*[：:]\s*([A-Za-z][A-Za-z0-9_]{3,})", re.I)

_START_PAT = re.compile(r"START|BEGIN|EFF|FROM|OPEN")
_END_PAT = re.compile(r"END|EXPIRE|CLOSE|TO$")
_DATEish = re.compile(r"(DT|DATE|TIME)")


def pk_cols(t: Table) -> list[Column]:
    if t.primary_key:
        want = {p.upper() for p in t.primary_key}
        got = [c for c in t.columns if c.name.upper() in want]
        if got:
            return got
    return [c for c in t.columns if c.is_pk]


def common_key(t: Table, src: Table | None) -> tuple[Column | None, Column | None]:
    """目标与源之间可关联的业务键：先主键交集，再同名客户键兜底。"""
    if src is None:
        return None, None
    sk, tk = pk_cols(src), pk_cols(t)
    sk_names = {c.name.upper() for c in sk}
    for c in tk:
        if c.name.upper() in sk_names:
            return c, next(x for x in sk if x.name.upper() == c.name.upper())
    for pat in CUST_KEY_PATTERNS:
        tc = next((c for c in t.columns if re.fullmatch(pat, c.name, re.I)), None)
        sc = next((c for c in src.columns if re.fullmatch(pat, c.name, re.I)), None)
        if tc is not None and sc is not None:
            return tc, sc
    return None, None


def flag_col(t: Table) -> Column | None:
    """目标表里的打标列：优先 _FLG/_FLAG/_YN/_IND 后缀，其次注释写明是标记。"""
    for c in t.columns:
        if c.kind in ("number", "string", "bool") and FLAG_RE.search(c.name):
            return c
    for c in t.columns:
        if c.kind in ("number", "string", "bool") and re.search(
                r"(标记|标签|是否)", c.comment or ""):
            return c
    return None


def named_flag_col(fp: dict, t: Table) -> Column | None:
    """逻辑描述里点名的标记列；混合表里它才是本次指标。"""
    text = ((fp.get("name") or "") + " " + (fp.get("logic_summary") or "")).upper()
    for c in t.columns:
        if c.kind in ("number", "string", "bool") and FLAG_RE.search(c.name):
            if re.search(rf"\b{re.escape(c.name.upper())}\b", text):
                return c
    return None


def pivot_cols(t: Table) -> tuple[Column | None, Column | None]:
    code = next((c for c in t.columns if c.name.upper() in PIVOT_CODE_NAMES), None)
    val = next((c for c in t.columns if c.name.upper() in PIVOT_VAL_NAMES), None)
    return code, val


def metric_code(fp: dict, code_col: Column | None = None) -> str:
    """需求里的「指标英文名称：XXX」—— 打标/纵表核查的唯一有依据来源。

    搜索三个字段（logic_summary / source_quote / name），与生成侧保持一致；
    找不到就返回空，不拿宽表列名硬顶。
    """
    texts = [fp.get("logic_summary"), fp.get("source_quote"), fp.get("name")]
    for text in texts:
        m = METRIC_CODE_RE.search(text or "")
        if m:
            return m.group(1).upper()

    if code_col is None:
        return ""
    vals = [v for v in (code_col.domain_values or []) if v]
    joined = " ".join(str(x or "") for x in texts).upper()
    for v in vals:
        if str(v).upper() in joined:
            return v
    if len(vals) == 1:
        return vals[0]
    return ""


def timeliness_cols(t: Table) -> tuple[Column | None, Column | None]:
    """起止日期列（开始列, 结束列）。列名判据两个生成器共用，避免漂移。"""
    def pick(pat: re.Pattern) -> Column | None:
        for c in t.columns:
            if c.kind != "date" and not _DATEish.search(c.name.upper()):
                continue
            if pat.search(c.name.upper()):
                return c
        return None

    start, end = pick(_START_PAT), pick(_END_PAT)
    if not (start and end) or start.name == end.name:
        return None, None
    return start, end
