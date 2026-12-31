"""遍历覆盖证明：功能点×规则库遍历对账 + 规则SQL轻量语义核对 + 目标表字段覆盖矩阵。

页面审计条、/api/projects/{pid}/audit、HTML 报告和 Excel 报告共用本模块，
保证四处看到的规则分母、覆盖数与未覆盖字段口径完全一致。
"""
from __future__ import annotations

import re
from typing import Any, Optional

from . import case_rules, ddl as ddlmod, slots as slotsmod, sqllex, std_dict
from .config import settings

_FROM_RE = re.compile(r"\bFROM\b", re.I)
_SELECT_RE = re.compile(r"\bSELECT\b", re.I)
_RULE_REF_RE = re.compile(r"rule#(\d+)")

# 规则槽位 → (SQL 去字面量后的语义特征正则, 原始去注释 SQL 兜底正则, 存疑说明)
# 宁可宽松不误杀合法方言，只拦截无表空壳或明显货不对板的占位 SQL
_SEMANTIC_RULES: dict[str, tuple[re.Pattern, Optional[re.Pattern], str]] = {
    "rule.pk_unique": (
        re.compile(
            r"(\bGROUP\s+BY\b[\s\S]*(\bHAVING\b|\bCOUNT\s*\()|\bCOUNT\s*\(\s*DISTINCT\b|\bROW_NUMBER\s*\(|\bOVER\s*\()",
            re.I,
        ),
        None,
        "主键唯一性 SQL 未包含分组判重或去重计数（GROUP BY / COUNT(DISTINCT) / ROW_NUMBER）",
    ),
    "rule.null_rate": (
        re.compile(
            r"\b(IS\s+NULL|IS\s+NOT\s+NULL|NULLIF|COALESCE|NVL|TRIM|LENGTH|CHAR_LENGTH|LEN)\b",
            re.I,
        ),
        None,
        "空值率 SQL 未包含空值或空串判断（IS NULL / COALESCE / TRIM / LENGTH）",
    ),
    "rule.code_valid": (
        re.compile(
            r"(\bNOT\s+IN\b|\bNOT\s+EXISTS\b|\bLEFT\s+(OUTER\s+)?JOIN\b|\bIS\s+NULL\b|\bCASE\b|\bIN\s*\(|<>|!=)",
            re.I,
        ),
        None,
        "码值合法性 SQL 未包含字典比对或集合越界判断（NOT IN / NOT EXISTS / LEFT JOIN / CASE）",
    ),
    "rule.code_dist": (
        re.compile(r"\b(GROUP\s+BY|COUNT\s*\()\b|\bCOUNT\s*\(", re.I),
        None,
        "码值分布 SQL 未包含分组或计数统计（GROUP BY / COUNT）",
    ),
    "rule.truncation": (
        re.compile(
            r"\b(LENGTH|CHAR_LENGTH|CHARACTER_LENGTH|LENGTHB|OCTET_LENGTH|DATALENGTH|LEN)\s*\(",
            re.I,
        ),
        None,
        "字段截断 SQL 未包含长度比较函数（LENGTH / CHAR_LENGTH / LEN）",
    ),
    "rule.row_count": (
        re.compile(r"(\bCOUNT\s*\(|\bSUM\s*\(|\bMINUS\b|\bEXCEPT\b)", re.I),
        None,
        "数据量核对 SQL 未包含条数统计（COUNT / SUM）",
    ),
    "rule.logic_count": (
        re.compile(
            r"(\bCOUNT\s*\(|\bSUM\s*\(|\bMINUS\b|\bEXCEPT\b|\bLEFT\s+(OUTER\s+)?JOIN\b|\bFULL\s+(OUTER\s+)?JOIN\b|\bNOT\s+EXISTS\b)",
            re.I,
        ),
        None,
        "逻辑条数核对 SQL 未包含计数或集合差集比对",
    ),
    "rule.divergence": (
        re.compile(
            r"(\bCOUNT\s*\(|\bSUM\s*\(|\bMINUS\b|\bEXCEPT\b|\bJOIN\b|\bNOT\s+EXISTS\b)",
            re.I,
        ),
        None,
        "数据发散检查 SQL 未包含关联或条数比对逻辑",
    ),
    "rule.date_valid": (
        re.compile(
            r"(\bREGEXP|\bTO_DATE\b|\bSTR_TO_DATE\b|\bTRY_CAST\b|\bCAST\b|\bLENGTH\b|\bSUBSTR|\bBETWEEN\b|\bIS\s+NULL\b|\bCASE\b|<>|!=|[<>]=?)",
            re.I,
        ),
        re.compile(r"\d{4}[-/]?\d{2}[-/]?\d{2}"),
        "日期合法性 SQL 未包含日期格式校验或区间比较",
    ),
    "rule.date_default": (
        re.compile(
            r"(\bIN\s*\(|\bBETWEEN\b|\bIS\s+NULL\b|\bCASE\b|\bCOALESCE\b|\bNVL\b|<>|!=|=|[<>])",
            re.I,
        ),
        re.compile(r"(0001|1900|1970|2999|9999)"),
        "日期默认值 SQL 未包含默认值或空值判断条件",
    ),
    "rule.limit": (
        re.compile(r"(\bBETWEEN\b|\bABS\s*\(|\bMIN\s*\(|\bMAX\s*\(|<>|!=|[<>]=?)", re.I),
        None,
        "极限值/范围校验 SQL 未包含上下界比较条件",
    ),
    "rule.metric_abnormal": (
        re.compile(
            r"(\bBETWEEN\b|\bABS\s*\(|\bSTDDEV|\bAVG\s*\(|\bMIN\s*\(|\bMAX\s*\(|\bIS\s+NULL\b|<>|!=|[<>]=?)",
            re.I,
        ),
        None,
        "指标异常值 SQL 未包含阈值或极值比较条件",
    ),
    "rule.fk_ref": (
        re.compile(r"(\bJOIN\b|\bNOT\s+EXISTS\b|\bNOT\s+IN\b|\bEXISTS\b)", re.I),
        None,
        "外键引用 SQL 未包含关联或存在性比对（JOIN / NOT EXISTS / NOT IN）",
    ),
    "rule.fk_external": (
        re.compile(r"(\bJOIN\b|\bNOT\s+EXISTS\b|\bNOT\s+IN\b|\bEXISTS\b)", re.I),
        None,
        "表外关系 SQL 未包含关联或存在性比对（JOIN / NOT EXISTS / NOT IN）",
    ),
    "rule.relation": (
        re.compile(r"(\bJOIN\b|\bNOT\s+EXISTS\b|\bEXISTS\b|\bCASE\b|<>|!=|[<>]=?|=)", re.I),
        None,
        "表间/字段关系 SQL 未包含关联或关系比较条件",
    ),
}

_MANUAL_REASON = "未映射单条只读 SQL 槽位，需结合设计文档或跨库比对工具人工核查"

STATUS_LABELS = {
    "covered": "已覆盖",
    "suspect": "SQL语义存疑",
    "case_only": "仅用例无SQL",
    "missing": "遗漏",
    "manual": "仅人工核查",
}


def effective_llm_mode(project) -> str:
    """与 pipeline.build_client 一致的生效模型模式判定：model_profile 优先于 project.llm_mode。"""
    prof = getattr(project, "model_profile", None)
    if prof is not None and (getattr(prof, "mode", "") or "").strip():
        return (getattr(prof, "mode", "") or "").strip().lower()
    raw = (getattr(project, "llm_mode", "") or "").strip().lower()
    if raw:
        return raw
    return (settings.llm_mode or "mock").strip().lower()


def check_sql_syntax_balance(sql: str) -> str:
    """轻量检查 SQL 括号配对与基本 SELECT 结构（忽略注释与字符串字面量）。"""
    raw = (sql or "").strip()
    if not raw:
        return "断言 SQL 为空"
    stripped = sqllex.strip_literals(raw)
    if not _SELECT_RE.search(stripped):
        return "断言 SQL 缺少 SELECT 关键字"
    depth = 0
    for ch in stripped:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return "断言 SQL 存在多余右括号（括号不匹配），请检查子查询闭合"
    if depth > 0:
        return f"断言 SQL 有 {depth} 处左括号未闭合（括号不匹配）"
    return ""


def check_rule_sql_semantics(slot: str, sql: str) -> str:
    """轻量核对 rule.* 槽位的断言 SQL 是否具备对应规则的基本逻辑。

    返回空串表示通过；返回非空中文说明表示存疑。
    """
    key = (slot or "").strip()
    if not key.startswith("rule."):
        return ""
    raw = (sql or "").strip()
    if not raw:
        return "断言 SQL 为空"
    bal_err = check_sql_syntax_balance(raw)
    if bal_err:
        return bal_err
    stripped = sqllex.strip_literals(raw)
    if not _FROM_RE.search(stripped):
        return "SQL 未引用任何数据表（无 FROM），疑似空壳占位"
    # SELECT 0 AS actual FROM DUAL 这种纯常量占位（仅在单表 DUAL 且无子查询/关联时拦截）
    tables = sqllex.tables_in_sql(raw)
    if tables == {"DUAL"} and not re.search(r"\bSELECT\b[\s\S]*\bSELECT\b", stripped, re.I):
        return "SQL 仅查询 DUAL 常量且无业务表子查询，疑似空壳占位"
    spec = _SEMANTIC_RULES.get(key)
    if not spec:
        return ""
    pat, raw_pat, note = spec
    if pat.search(stripped):
        return ""
    if raw_pat is not None and raw_pat.search(raw):
        return ""
    return note


def _find_table(tables: list[ddlmod.Table], name: str) -> Optional[ddlmod.Table]:
    target = (name or "").strip().strip('"`').upper()
    if not target:
        return None
    short = target.rsplit(".", 1)[-1]
    for t in tables:
        if t.full_name.upper() == target or t.name.upper() == short:
            return t
    return None


def _case_slot_label(tc) -> str:
    slot = (getattr(tc, "slot", "") or "").strip()
    if slot:
        lbl = case_rules.group_label(slot) or slotsmod.label_for_key(slot)
        if lbl:
            return lbl
    return (getattr(tc, "title", "") or getattr(tc, "assertion_kind", "") or "核查").strip()[:24]


def _rule_brief(r) -> str:
    for fld in ("checkpoint", "intent", "name", "rule_desc"):
        v = (getattr(r, fld, "") or "").strip()
        if v:
            return v[:40]
    return f"rule#{getattr(r, 'id', '')}"


def _pct(a: int, b: int) -> str:
    return f"{(a / b * 100):.1f}%" if b else "—"


def format_rule_summary(summary: dict[str, Any]) -> str:
    tot = summary.get("rule_slots_total", 0)
    cov = summary.get("rule_slots_covered", 0)
    man = summary.get("rule_manual_total", 0)
    miss = summary.get("rule_slots_missing", 0)
    susp = summary.get("rule_slots_suspect", 0)
    co = summary.get("rule_slots_case_only", 0)
    if not tot:
        base = "无适用自动规则槽位"
    else:
        bits = []
        if miss:
            bits.append(f"遗漏 {miss}")
        if susp:
            bits.append(f"语义存疑 {susp}")
        if co:
            bits.append(f"缺SQL {co}")
        tail = f"（{'、'.join(bits)}）" if bits else ""
        base = f"{cov}/{tot}（{_pct(cov, tot)}）{tail}"
    if man:
        base += f" · 人工项 {man} 条"
    return base


def format_column_summary(summary: dict[str, Any]) -> str:
    tot = summary.get("columns_total", 0)
    cov = summary.get("columns_covered", 0)
    unc = summary.get("columns_uncovered", 0)
    if not tot:
        return "无目标表 DDL 字段"
    extra = f"（0覆盖 {unc} 列）" if unc else "（全覆盖）"
    return f"{cov}/{tot}（{_pct(cov, tot)}）{extra}"


def build_coverage_proof(project, *, db=None,
                         tables: Optional[list[ddlmod.Table]] = None) -> dict[str, Any]:
    """实时计算项目的「遍历覆盖证明」（纯只读，不写库）。"""
    # 延迟 import 避免与 audit.py 循环依赖
    from .audit import columns_in_sql

    if tables is None:
        tables = ddlmod.parse_ddl(getattr(project, "ddl_text", "") or "")
    schema_all: dict[str, set[str]] = {}
    for t in tables:
        cols = set(t.col_names)
        schema_all[t.name.upper()] = cols
        schema_all[t.full_name.upper()] = cols

    own_session = None
    rule_db = db
    if rule_db is None:
        from .db import SessionLocal
        own_session = SessionLocal()
        rule_db = own_session

    points_out: list[dict[str, Any]] = []
    tot_slots = tot_cov = tot_susp = tot_case_only = tot_miss = tot_manual = 0
    pts_with_layer = 0
    # 项目级目标表字段覆盖按唯一物理目标表聚合（避免同表多点把列数乘以功能点数）
    uniq_tables: dict[str, dict[str, Any]] = {}
    std_tables_cache: dict[str, dict[str, Any]] = {}
    std_dict_loaded = False

    try:
        std_dict_loaded = std_dict.has_entries(rule_db)
        for idx, fp in enumerate(list(getattr(project, "points", []) or []), start=1):
            layer = case_rules.detect_layer(fp)
            if layer:
                pts_with_layer += 1
            layer_label = case_rules.LAYER_LABELS.get(layer, "") if layer else "未识别分层"
            rules = case_rules.match_rules(rule_db, fp) if layer else []

            # 1) 规则遍历对账：自动槽位 vs 仅人工核查项严格分离
            fp_cases = list(getattr(fp, "cases", []) or [])
            by_slot: dict[str, list[Any]] = {}
            for c in fp_cases:
                sk = (getattr(c, "slot", "") or "").strip()
                if sk:
                    by_slot.setdefault(sk, []).append(c)

            # 按 group_key 归集自动规则行（保持 rule_slots 顺序）
            slot_rules: dict[str, list[Any]] = {}
            manual_rules_out: list[dict[str, Any]] = []
            for r in rules:
                gk = (getattr(r, "group_key", "") or "").strip()
                if not gk:
                    manual_rules_out.append({
                        "rule_id": r.id,
                        "layer": r.layer,
                        "label": _rule_brief(r),
                        "rule_desc": (getattr(r, "rule_desc", "") or "").strip(),
                        "status": "manual",
                        "status_label": STATUS_LABELS["manual"],
                        "reason": _MANUAL_REASON,
                    })
                else:
                    slot_rules.setdefault(gk, []).append(r)

            auto_rules_out: list[dict[str, Any]] = []
            p_cov = p_susp = p_co = p_miss = 0
            for gk, rs in slot_rules.items():
                matched = by_slot.get(gk, [])
                rule_ids = [r.id for r in rs if getattr(r, "id", None)]
                rule_names: list[str] = []
                for r in rs:
                    b = _rule_brief(r)
                    if b and b not in rule_names:
                        rule_names.append(b)
                case_codes = [c.case_code for c in matched]
                rule_refs: list[str] = []
                semantic_notes: list[str] = []
                with_sql = []
                for c in matched:
                    sc = getattr(c, "script", None)
                    sql_text = (getattr(sc, "assert_sql", "") or "").strip() if sc else ""
                    if sql_text:
                        with_sql.append((c, sc, sql_text))
                        basis_text = (getattr(sc, "basis", "") or "")
                        for rid in _RULE_REF_RE.findall(basis_text):
                            tag = f"rule#{rid}"
                            if tag not in rule_refs:
                                rule_refs.append(tag)
                if not matched:
                    st = "missing"
                    p_miss += 1
                    note = "未生成对应该规则槽位的用例"
                elif not with_sql:
                    st = "case_only"
                    p_co += 1
                    note = "已生成用例，尚未生成断言 SQL"
                else:
                    ok_any = False
                    for c, _sc, sql_text in with_sql:
                        bad = check_rule_sql_semantics(gk, sql_text)
                        if bad:
                            semantic_notes.append(f"{c.case_code}：{bad}")
                        else:
                            ok_any = True
                    if ok_any and not semantic_notes:
                        st = "covered"
                        p_cov += 1
                        note = ""
                    else:
                        st = "suspect"
                        p_susp += 1
                        note = "；".join(semantic_notes)

                auto_rules_out.append({
                    "slot": gk,
                    "label": case_rules.group_label(gk) or gk,
                    "rule_ids": rule_ids,
                    "rule_count": len(rs),
                    "rule_names": rule_names[:3],
                    "status": st,
                    "status_label": STATUS_LABELS[st],
                    "case_codes": case_codes,
                    "rule_refs": rule_refs,
                    "note": note,
                    "semantic_issues": semantic_notes,
                })

            tot_slots += len(auto_rules_out)
            tot_cov += p_cov
            tot_susp += p_susp
            tot_case_only += p_co
            tot_miss += p_miss
            tot_manual += len(manual_rules_out)

            # 2) 目标表字段 × 用例 覆盖矩阵（并关联标准数据字典）
            tgt_name = (getattr(fp, "target_table", "") or "").strip()
            tgt = _find_table(tables, tgt_name)
            cols_out: list[dict[str, Any]] = []
            uncovered: list[str] = []
            std_match: Optional[dict[str, Any]] = None
            std_by_col: dict[str, dict[str, Any]] = {}
            if tgt and tgt.columns:
                tkey = tgt.full_name.upper()
                if layer == "sdm":
                    if tkey not in std_tables_cache:
                        std_tables_cache[tkey] = std_dict.match_table_columns(
                            rule_db, tgt,
                            logic_text=getattr(project, "req_text", "") or "",
                        )
                    std_match = std_tables_cache[tkey]
                    if std_match.get("loaded"):
                        std_by_col = {c["name"].upper(): c for c in std_match["columns"]}

                ut = uniq_tables.get(tkey)
                if ut is None:
                    ut = {
                        "table_name": tgt.full_name,
                        "layer": layer,
                        "layer_label": layer_label,
                        "columns_order": [c.name for c in tgt.columns],
                        "covered_set": set(),
                        "point_seqs": [],
                    }
                    uniq_tables[tkey] = ut
                pseq = getattr(fp, "seq", idx) or idx
                if pseq not in ut["point_seqs"]:
                    ut["point_seqs"].append(pseq)

                tgt_col_set = {c.name.upper() for c in tgt.columns}
                col_hits: dict[str, list[dict[str, str]]] = {c.name.upper(): [] for c in tgt.columns}
                for c in fp_cases:
                    sc = getattr(c, "script", None)
                    sql_text = (getattr(sc, "assert_sql", "") or "").strip() if sc else ""
                    if not sql_text:
                        continue
                    known, _suspect = columns_in_sql(sql_text, schema_all)
                    hit_cols = known & tgt_col_set
                    if not hit_cols:
                        continue
                    entry = {
                        "code": c.case_code,
                        "slot": (getattr(c, "slot", "") or "").strip(),
                        "label": _case_slot_label(c),
                    }
                    for col_up in hit_cols:
                        if not any(x["code"] == entry["code"] for x in col_hits[col_up]):
                            col_hits[col_up].append(entry)
                for col in tgt.columns:
                    hits = col_hits.get(col.name.upper(), [])
                    is_cov = bool(hits)
                    if is_cov:
                        ut["covered_set"].add(col.name.upper())
                    else:
                        uncovered.append(col.name)
                    sm = std_by_col.get(col.name.upper())
                    cols_out.append({
                        "name": col.name,
                        "type_raw": col.type_raw,
                        "is_pk": bool(col.is_pk),
                        "nullable": bool(col.nullable),
                        "comment": col.comment,
                        "covered": is_cov,
                        "cases": hits,
                        "std_status": sm["status"] if sm else "",
                        "std_status_label": sm["status_label"] if sm else "",
                        "std_cn": sm["std_cn"] if sm else "",
                        "std_type": sm["std_type"] if sm else "",
                        "code_category": sm["code_category"] if sm else "",
                        "code_count": sm["code_count"] if sm else 0,
                        "semantic_status": sm["semantic_status"] if sm else "",
                        "semantic_issues": sm["semantic_issues"] if sm else [],
                        "range_issues": sm["range_issues"] if sm else [],
                        "std_note": sm["note"] if sm else "",
                    })
                p_col_tot = len(cols_out)
                p_col_cov = p_col_tot - len(uncovered)
            else:
                p_col_tot = 0
                p_col_cov = 0

            points_out.append({
                "point_id": getattr(fp, "id", None),
                "seq": getattr(fp, "seq", idx) or idx,
                "name": getattr(fp, "name", f"功能点 #{idx}"),
                "layer": layer,
                "layer_label": layer_label,
                "target_table": tgt.full_name if tgt else tgt_name,
                "target_table_found": bool(tgt and tgt.columns),
                "auto_rules": auto_rules_out,
                "manual_rules": manual_rules_out,
                "rule_stats": {
                    "total": len(auto_rules_out),
                    "covered": p_cov,
                    "suspect": p_susp,
                    "case_only": p_co,
                    "missing": p_miss,
                    "manual": len(manual_rules_out),
                    "ratio": (p_cov / len(auto_rules_out)) if auto_rules_out else None,
                },
                "columns": cols_out,
                "uncovered_columns": uncovered,
                "column_stats": {
                    "total": p_col_tot,
                    "covered": p_col_cov,
                    "uncovered": len(uncovered),
                    "ratio": (p_col_cov / p_col_tot) if p_col_tot else None,
                },
                "std_dict": (
                    {
                        "loaded": bool(std_match.get("loaded")),
                        "summary": std_match.get("summary") or {},
                    }
                    if std_match is not None else None
                ),
            })
    finally:
        if own_session is not None:
            own_session.close()

    # 按唯一物理目标表聚合项目级字段覆盖汇总
    tables_summary: list[dict[str, Any]] = []
    cols_total = cols_cov = 0
    for ut in uniq_tables.values():
        t_tot = len(ut["columns_order"])
        t_unc = [c for c in ut["columns_order"] if c.upper() not in ut["covered_set"]]
        t_cov = t_tot - len(t_unc)
        cols_total += t_tot
        cols_cov += t_cov
        tables_summary.append({
            "table_name": ut["table_name"],
            "layer": ut["layer"],
            "layer_label": ut["layer_label"],
            "point_seqs": ut["point_seqs"],
            "total": t_tot,
            "covered": t_cov,
            "uncovered": len(t_unc),
            "uncovered_columns": t_unc,
            "ratio": (t_cov / t_tot) if t_tot else None,
        })
    tables_checked = len(tables_summary)

    # 聚合 SDM 标准数据字典对账汇总（按唯一 SDM 目标表去重）
    sdm_std_tables: list[dict[str, Any]] = []
    sd_total = sd_matched = sd_code_ok = sd_code_missing = sd_field_missing = sd_sem_mis = sd_sem_skip = sd_range = 0
    for m in std_tables_cache.values():
        ms = m.get("summary") or {}
        sd_total += ms.get("total", 0)
        sd_matched += ms.get("matched", 0)
        sd_code_ok += ms.get("code_ok", 0)
        sd_code_missing += ms.get("code_missing", 0)
        sd_field_missing += ms.get("field_missing", 0)
        sd_sem_mis += ms.get("semantic_mismatch", 0)
        sd_sem_skip += ms.get("semantic_skipped", 0)
        sd_range += ms.get("range_issues", 0)
        if m.get("loaded"):
            sdm_std_tables.append({
                "table_name": m["table_name"],
                "summary": ms,
                "columns": [
                    {k: v for k, v in c.items() if k not in ("code_items", "code_values")}
                    for c in m["columns"]
                ],
            })

    std_dict_summary: dict[str, Any] = {
        "loaded": std_dict_loaded,
        "sdm_tables": len(std_tables_cache),
        "columns_total": sd_total,
        "matched": sd_matched,
        "code_ok": sd_code_ok,
        "code_missing": sd_code_missing,
        "field_missing": sd_field_missing,
        "semantic_mismatch": sd_sem_mis,
        "semantic_skipped": sd_sem_skip,
        "range_issues": sd_range,
        "tables": sdm_std_tables,
    }
    if not std_tables_cache:
        std_dict_summary["text"] = ""
    elif not std_dict_loaded:
        std_dict_summary["text"] = "未导入全局标准数据字典"
    else:
        bits = [f"命中 {sd_matched}/{sd_total}"]
        if sd_code_missing:
            bits.append(f"码值标准不存在 {sd_code_missing}")
        if sd_field_missing:
            bits.append(f"普通字段未命中 {sd_field_missing}")
        if sd_sem_mis:
            bits.append(f"语义冲突 {sd_sem_mis}")
        if sd_range:
            bits.append(f"值域越界 {sd_range}")
        std_dict_summary["text"] = "（" + "、".join(bits) + "）"

    mode_notes: list[str] = []
    if effective_llm_mode(project) == "mock":
        mode_notes.append("当前为 mock 演示模式，流水线不展开内置规则槽位")
    if getattr(project, "readonly_mode", True) is False:
        mode_notes.append("当前关闭了只读模式，未启用内置只读规则槽位")

    summary: dict[str, Any] = {
        "points_total": len(points_out),
        "points_with_layer": pts_with_layer,
        "rule_slots_total": tot_slots,
        "rule_slots_covered": tot_cov,
        "rule_slots_suspect": tot_susp,
        "rule_slots_case_only": tot_case_only,
        "rule_slots_missing": tot_miss,
        "rule_manual_total": tot_manual,
        "rule_ratio": (tot_cov / tot_slots) if tot_slots else None,
        "tables_checked": tables_checked,
        "columns_total": cols_total,
        "columns_covered": cols_cov,
        "columns_uncovered": cols_total - cols_cov,
        "column_ratio": (cols_cov / cols_total) if cols_total else None,
        "tables_summary": tables_summary,
        "std_dict": std_dict_summary,
        "mode_note": "；".join(mode_notes),
    }
    summary["rule_text"] = format_rule_summary(summary)
    summary["column_text"] = format_column_summary(summary)
    summary["headline"] = (
        f"规则遍历 {summary['rule_text']} · 目标表字段覆盖 {summary['column_text']}"
        + (f" · 标准字典{std_dict_summary['text']}" if std_dict_summary["text"] else "")
    )
    return {"summary": summary, "points": points_out}
