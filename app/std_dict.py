"""全局标准数据字典与代码表：导入、检索、SDM 字段对账及码值语义/范围校验。

数据源为行内《数据标准-数据字典报送》双 sheet 工作簿（「数据字典」+「代码表」）。
以英文名（STD_ENG_NAME_ABBR / STD_ENG_NAME）关联 SDM 目标表字段：
  1. 全字段分级提示：码值字段找不到标准或代码表缺分类提示「码值标准不存在」，普通字段提示未命中标准定义；
  2. 为 SDM 规则遍历生成【标准数据字典对照】上下文；
  3. 代码表存在中文语义（CODE_NAME / CODE_DEFINITION）时参与语义核对，缺失则明确跳过；
  4. 校验 DDL 值域注释、跨项目沉淀字典及断言 SQL 码值集合是否在标准代码表范围内。
"""
from __future__ import annotations

import io
import re
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from . import ddl as ddlmod, sqllex
from .models import DictEntry, StdCodeItem, StdDictField

_MAX_DICT_ROWS = 200_000
_MAX_CODE_ROWS = 250_000

# 码值/转码特征后缀（英文名识别）
_CODE_SUFFIXES = (
    "_CODE", "_CD", "_STAT", "_STATUS", "_FLG", "_FLAG",
    "_TP", "_TYPE", "_CATG", "_CATEGORY", "_IND", "_LVL", "_LEVEL",
)
_NON_CODE_SUFFIXES = (
    "_NO", "_NUM", "_ID", "_NM", "_NAME", "_DT", "_DATE", "_TM", "_TIME",
    "_AMT", "_BAL", "_CNT", "_QTY", "_RATE", "_RATIO", "_MD5", "_DESC",
    "_COMT", "_COMMENT", "_REMARK", "_REASON", "_ADDR",
)
_CODE_COMMENT_RE = re.compile(r"(?:码值|代码|转码|字典|状态码|类型码|STD_CODEVL)")
_PAIR_RE = re.compile(
    r"(?<![0-9A-Za-z_])([0-9A-Za-z_]{1,32})\s*[-=:：]\s*([^\s,，;；、/|\]】）\)\"']+)"
)
_DOMAIN_BLOCK_RE = re.compile(r"\[值域[:：]\s*([^\]]+)\]")
# 识别 COL [NOT] IN ('a','b',...) 与 COL = 'a' / <> 'a'
_SQL_IN_RE = re.compile(
    r"(?:\b[A-Za-z_][A-Za-z0-9_]*\.)?\b([A-Za-z_][A-Za-z0-9_]*)\b"
    r"\s+(?:NOT\s+)?IN\s*\(([^()]{1,8000})\)",
    re.I,
)
_SQL_STR_LIT_RE = re.compile(r"'((?:''|[^'])*)'")

_DICT_ALIASES: dict[str, tuple[str, ...]] = {
    "eng_name": ("STD_ENG_NAME_ABBR", "数据字典英文名称", "英文名称", "字段英文名", "英文名"),
    "eng_short": ("STD_ENG_NAME", "数据字典英文简称", "英文简称"),
    "cn_name": ("STD_CHINA_NAME", "数据字典中文名称", "中文名称", "字段中文名", "中文名"),
    "code_category": ("CODE_CATEGORY_NAME", "码值名称", "代码分类名称", "代码表名", "码值分类"),
    "std_type": ("STD_TYPE", "业务数据类型", "数据类型", "标准类型"),
    "std_format": ("STD_FORMAT", "逻辑数据类型", "格式"),
    "length": ("STD_LENGTH", "长度"),
    "precision": ("STD_PRECISION", "精度"),
}
_CODE_ALIASES: dict[str, tuple[str, ...]] = {
    "category": ("CODE_CATEGORY_NAME", "代码分类名称", "码值名称", "代码分类"),
    "code_name": ("CODE_NAME", "代码名称", "码值名称含义", "中文含义", "代码中文名"),
    "code_value": ("CODE_VALUE", "代码取值", "码值", "代码值"),
    "code_definition": ("CODE_DEFINITION", "代码定义", "定义", "说明"),
}


def _s(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _detect_columns(header_rows: list[tuple[Any, ...]],
                    aliases: dict[str, tuple[str, ...]]) -> dict[str, int]:
    """扫描前 1~2 行表头（英文 ID + 中文名），返回逻辑字段名到列下标的映射。"""
    mapping: dict[str, int] = {}
    alias_lookup: dict[str, str] = {}
    for key, names in aliases.items():
        for n in names:
            alias_lookup[n.strip().upper()] = key
    for row in header_rows:
        for idx, cell in enumerate(row):
            txt = _s(cell).upper()
            if not txt:
                continue
            k = alias_lookup.get(txt)
            if k and k not in mapping:
                mapping[k] = idx
    return mapping


def _find_sheet(wb, candidates: tuple[str, ...]):
    for name in wb.sheetnames:
        if name.strip() in candidates:
            return wb[name]
    for name in wb.sheetnames:
        low = name.strip()
        if any(c in low for c in candidates):
            return wb[name]
    return None


def _read_sheet_rows(ws, max_rows: int) -> list[tuple[Any, ...]]:
    """读取 sheet 全行；强制 reset_dimensions() 规避报送导出缺少 dimension 导致只读前几行的坑。"""
    if hasattr(ws, "reset_dimensions"):
        ws.reset_dimensions()
    rows: list[tuple[Any, ...]] = []
    for idx, row in enumerate(ws.iter_rows(values_only=True)):
        if idx > max_rows:
            raise ValueError(f"工作表「{ws.title}」超过单次导入行数上限（{max_rows} 行）")
        if row and any(c is not None and str(c).strip() != "" for c in row):
            rows.append(row)
    return rows


def _data_start_index(rows: list[tuple[Any, ...]], aliases: dict[str, tuple[str, ...]]) -> int:
    """判断数据行起始位置：支持单行表头或「英文列 ID + 中文表头」双行表头。"""
    if len(rows) < 2:
        return len(rows)
    row1_hit = _detect_columns([rows[1]], aliases)
    if len(row1_hit) >= 2:
        return 2
    return 1


def import_xlsx(db: Session, raw: bytes, filename: str = "") -> dict[str, Any]:
    """导入《数据标准-数据字典报送》工作簿，全量替换全局标准数据字典与代码表。"""
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as e:
        raise ValueError(f"Excel 文件无法解析：{e}")

    try:
        ws_dict = _find_sheet(wb, ("数据字典", "字典"))
        if ws_dict is None:
            raise ValueError("工作簿中未找到「数据字典」工作表")
        ws_code = _find_sheet(wb, ("代码表", "码值表", "代码"))

        dict_rows = _read_sheet_rows(ws_dict, _MAX_DICT_ROWS + 5)
        if not dict_rows:
            raise ValueError("「数据字典」工作表为空")
        d_map = _detect_columns(dict_rows[:2], _DICT_ALIASES)
        if "eng_name" not in d_map:
            raise ValueError("「数据字典」表头未识别到英文名列（STD_ENG_NAME_ABBR / 数据字典英文名称）")
        d_start = _data_start_index(dict_rows, _DICT_ALIASES)

        now = datetime.now()
        src = (filename or "标准数据字典.xlsx").strip()[:200]

        by_eng: dict[str, dict[str, Any]] = {}
        referenced_cats: set[str] = set()
        code_field_count = 0

        def _get(r: tuple[Any, ...], m: dict[str, int], k: str) -> str:
            i = m.get(k)
            if i is None or i >= len(r):
                return ""
            return _s(r[i])

        for r in dict_rows[d_start:]:
            eng = _get(r, d_map, "eng_name").upper()
            eng_short = _get(r, d_map, "eng_short").upper()
            if not eng:
                eng = eng_short
            if not eng:
                continue
            cat = _get(r, d_map, "code_category")
            std_type = _get(r, d_map, "std_type")
            if cat:
                referenced_cats.add(cat)
            by_eng[eng] = {
                "eng_name": eng[:200],
                "eng_short": (eng_short or eng)[:200],
                "cn_name": _get(r, d_map, "cn_name")[:300],
                "code_category": cat[:200],
                "std_type": std_type[:60],
                "std_format": _get(r, d_map, "std_format")[:60],
                "length": _get(r, d_map, "length")[:40],
                "precision": _get(r, d_map, "precision")[:40],
                "source": src,
                "updated_at": now,
            }

        for item in by_eng.values():
            if item["code_category"] or "代码" in item["std_type"]:
                code_field_count += 1

        code_records: list[dict[str, Any]] = []
        code_cats: set[str] = set()
        seen_code_pairs: set[tuple[str, str]] = set()
        if ws_code is not None:
            code_rows = _read_sheet_rows(ws_code, _MAX_CODE_ROWS + 5)
            if code_rows:
                c_map = _detect_columns(code_rows[:2], _CODE_ALIASES)
                if "category" not in c_map or "code_value" not in c_map:
                    raise ValueError("「代码表」表头未识别到代码分类名称或代码取值列")
                c_start = _data_start_index(code_rows, _CODE_ALIASES)
                for r in code_rows[c_start:]:
                    cat = _get(r, c_map, "category")
                    val = _get(r, c_map, "code_value")
                    if not cat or val == "":
                        continue
                    key = (cat, val)
                    if key in seen_code_pairs:
                        continue
                    seen_code_pairs.add(key)
                    code_cats.add(cat)
                    code_records.append({
                        "category": cat[:200],
                        "code_value": val[:120],
                        "code_name": _get(r, c_map, "code_name")[:300],
                        "code_definition": _get(r, c_map, "code_definition"),
                        "source": src,
                        "updated_at": now,
                    })
    finally:
        wb.close()

    if not by_eng:
        raise ValueError("「数据字典」未解析到任何有效字段行")

    db.execute(delete(StdDictField))
    db.execute(delete(StdCodeItem))
    db.flush()

    dict_payload = list(by_eng.values())
    chunk = 5000
    for i in range(0, len(dict_payload), chunk):
        db.bulk_insert_mappings(StdDictField, dict_payload[i:i + chunk])
    for i in range(0, len(code_records), chunk):
        db.bulk_insert_mappings(StdCodeItem, code_records[i:i + chunk])
    db.flush()

    missing_cats = sorted(referenced_cats - code_cats)
    return {
        "fields_imported": len(dict_payload),
        "code_fields": code_field_count,
        "code_categories": len(code_cats),
        "code_items_imported": len(code_records),
        "missing_categories": len(missing_cats),
        "missing_category_samples": missing_cats[:10],
        "source": src,
    }


def clear_all(db: Session) -> dict[str, int]:
    f_del = db.execute(delete(StdDictField)).rowcount or 0
    c_del = db.execute(delete(StdCodeItem)).rowcount or 0
    db.flush()
    return {"fields_deleted": f_del, "code_items_deleted": c_del}


def has_entries(db: Session) -> bool:
    return db.scalar(select(StdDictField.id).limit(1)) is not None


def stats(db: Session) -> dict[str, Any]:
    fields_total = db.scalar(select(func.count(StdDictField.id))) or 0
    code_fields = db.scalar(
        select(func.count(StdDictField.id)).where(
            or_(StdDictField.code_category != "", StdDictField.std_type.contains("代码"))
        )
    ) or 0
    code_items_total = db.scalar(select(func.count(StdCodeItem.id))) or 0
    code_categories = db.scalar(
        select(func.count(func.distinct(StdCodeItem.category)))
    ) or 0
    sample = db.scalars(select(StdDictField).order_by(StdDictField.updated_at.desc()).limit(1)).first()
    return {
        "loaded": fields_total > 0,
        "fields_total": int(fields_total),
        "code_fields": int(code_fields),
        "code_categories": int(code_categories),
        "code_items_total": int(code_items_total),
        "source": sample.source if sample else "",
        "updated_at": (sample.updated_at.strftime("%Y-%m-%d %H:%M:%S")
                       if sample and sample.updated_at else ""),
    }


def search_fields(db: Session, *, q: str = "", code_only: bool = False,
                  limit: int = 80, offset: int = 0) -> dict[str, Any]:
    conds = []
    kw = (q or "").strip()
    if kw:
        up = kw.upper()
        conds.append(or_(
            StdDictField.eng_name.contains(up),
            StdDictField.eng_short.contains(up),
            StdDictField.cn_name.contains(kw),
            StdDictField.code_category.contains(kw),
        ))
    if code_only:
        conds.append(or_(StdDictField.code_category != "", StdDictField.std_type.contains("代码")))

    cnt_stmt = select(func.count(StdDictField.id))
    row_stmt = select(StdDictField)
    for c in conds:
        cnt_stmt = cnt_stmt.where(c)
        row_stmt = row_stmt.where(c)
    total = int(db.scalar(cnt_stmt) or 0)
    rows = db.scalars(
        row_stmt.order_by(StdDictField.eng_name).offset(max(0, offset)).limit(max(1, min(limit, 500)))
    ).all()

    cats = {r.code_category for r in rows if r.code_category}
    cat_counts: dict[str, int] = {}
    if cats:
        for cat, cnt in db.execute(
            select(StdCodeItem.category, func.count(StdCodeItem.id))
            .where(StdCodeItem.category.in_(cats))
            .group_by(StdCodeItem.category)
        ).all():
            cat_counts[cat] = int(cnt)

    items = []
    for r in rows:
        items.append({
            "id": r.id,
            "eng_name": r.eng_name,
            "eng_short": r.eng_short,
            "cn_name": r.cn_name,
            "code_category": r.code_category,
            "std_type": r.std_type,
            "std_format": r.std_format,
            "length": r.length,
            "precision": r.precision,
            "code_count": cat_counts.get(r.code_category, 0) if r.code_category else 0,
            "source": r.source,
        })
    return {"total": total, "items": items}


def get_category_codes(db: Session, category: str) -> list[dict[str, str]]:
    cat = (category or "").strip()
    if not cat:
        return []
    rows = db.scalars(
        select(StdCodeItem).where(StdCodeItem.category == cat).order_by(StdCodeItem.code_value)
    ).all()
    return [
        {
            "code_value": r.code_value,
            "code_name": r.code_name,
            "code_definition": r.code_definition,
        }
        for r in rows
    ]


# ------------------------------------------------------------------ SDM 关联与四条要求校验
def is_code_like_column(col_name: str, comment: str = "", logic_text: str = "") -> bool:
    up = (col_name or "").strip().upper()
    if not up:
        return False
    if up.endswith(_NON_CODE_SUFFIXES):
        return False
    if up.endswith(_CODE_SUFFIXES) or "_CODE_" in up or "_CD_" in up:
        return True
    cmt = (comment or "").strip()
    if cmt and _CODE_COMMENT_RE.search(cmt):
        return True
    if logic_text and re.search(rf"\b{re.escape(up)}\b[^\n]{{0,40}}(?:转码|码值|STD_CODEVL)", logic_text, re.I):
        return True
    return False


def parse_comment_code_map(text: str) -> dict[str, str]:
    """从 DDL 字段注释（如 [值域:0-未生效,1-已生效]）提取 码值 -> 中文含义 映射。"""
    if not text:
        return {}
    out: dict[str, str] = {}
    for block in _DOMAIN_BLOCK_RE.findall(text):
        for val, lbl in _PAIR_RE.findall(block):
            if re.search(r"[\u4e00-\u9fff]", lbl):
                out[val.strip()] = lbl.strip()
    if not out:
        for val, lbl in _PAIR_RE.findall(text):
            if re.search(r"[\u4e00-\u9fff]", lbl):
                out[val.strip()] = lbl.strip()
    return out


def _norm_cn(s: str) -> str:
    return re.sub(r"[\s\-_，,。；;：:（）\(\)\[\]【】/]+", "", (s or "").strip())


def _semantic_matches(declared: str, std_name: str, std_def: str = "") -> bool:
    a = _norm_cn(declared)
    b = _norm_cn(std_name)
    c = _norm_cn(std_def)
    if not a:
        return True
    if b and (a == b or a in b or b in a):
        return True
    if c and (a == c or a in c or c in a):
        return True
    return False


def _lookup_fields_and_codes(
    db: Session, col_names: list[str]
) -> tuple[dict[str, StdDictField], dict[str, list[StdCodeItem]]]:
    ups = sorted({c.strip().upper() for c in col_names if c and c.strip()})
    if not ups:
        return {}, {}
    rows = db.scalars(
        select(StdDictField).where(
            or_(StdDictField.eng_name.in_(ups), StdDictField.eng_short.in_(ups))
        )
    ).all()
    by_eng: dict[str, StdDictField] = {}
    # 优先精确匹配 eng_name，再补 eng_short
    for r in rows:
        if r.eng_name in ups:
            by_eng[r.eng_name] = r
    for r in rows:
        if r.eng_short in ups and r.eng_short not in by_eng:
            by_eng[r.eng_short] = r

    cats = sorted({r.code_category for r in by_eng.values() if r.code_category})
    codes_by_cat: dict[str, list[StdCodeItem]] = {}
    if cats:
        for item in db.scalars(
            select(StdCodeItem)
            .where(StdCodeItem.category.in_(cats))
            .order_by(StdCodeItem.category, StdCodeItem.code_value)
        ).all():
            codes_by_cat.setdefault(item.category, []).append(item)
    return by_eng, codes_by_cat


def match_table_columns(
    db: Session,
    table: ddlmod.Table,
    *,
    logic_text: str = "",
    dict_entries: Optional[list[DictEntry]] = None,
) -> dict[str, Any]:
    """按英文名将目标表字段与全局标准数据字典及代码表逐列对账。"""
    if not has_entries(db):
        return {
            "loaded": False,
            "table_name": table.full_name,
            "columns": [],
            "summary": {
                "total": len(table.columns),
                "matched": 0,
                "code_ok": 0,
                "code_missing": 0,
                "field_missing": 0,
                "semantic_mismatch": 0,
                "semantic_skipped": 0,
                "range_issues": 0,
            },
        }

    col_names = [c.name for c in table.columns]
    by_eng, codes_by_cat = _lookup_fields_and_codes(db, col_names)

    if dict_entries is None:
        tbl_short = table.name.upper()
        tbl_full = table.full_name.upper()
        dict_entries = list(db.scalars(
            select(DictEntry).where(
                DictEntry.kind == "domain",
                or_(DictEntry.table_name == tbl_short, DictEntry.table_name == tbl_full),
            )
        ).all())
    entry_by_col: dict[str, list[str]] = {}
    for de in dict_entries:
        vals = (de.payload or {}).get("values") or []
        if vals:
            entry_by_col[de.column_name.upper()] = [str(v).strip() for v in vals if str(v).strip() != ""]

    cols_out: list[dict[str, Any]] = []
    matched = code_ok = code_missing = field_missing = sem_mismatch = sem_skipped = range_issue_cols = 0

    for col in table.columns:
        up = col.name.upper()
        sf = by_eng.get(up)
        code_like = is_code_like_column(col.name, col.comment or "", logic_text)

        if sf is None:
            if code_like:
                status = "code_std_missing"
                status_label = "码值标准不存在"
                note = f"码值字段 {col.name} 在标准数据字典中未找到对应英文名，码值标准不存在"
                code_missing += 1
            else:
                status = "field_missing"
                status_label = "字典未命中"
                note = f"普通字段 {col.name} 在标准数据字典中未找到标准定义"
                field_missing += 1
            cols_out.append({
                "name": col.name,
                "ddl_type": col.type_raw,
                "ddl_comment": col.comment,
                "found": False,
                "is_code_col": code_like,
                "status": status,
                "status_label": status_label,
                "std_cn": "",
                "std_type": "",
                "std_format": "",
                "std_length": "",
                "std_precision": "",
                "code_category": "",
                "code_count": 0,
                "code_values": [],
                "code_items": [],
                "semantic_status": "skipped",
                "semantic_issues": [],
                "range_issues": [],
                "note": note,
            })
            continue

        matched += 1
        cat = (sf.code_category or "").strip()
        is_code = bool(cat or "代码" in (sf.std_type or "") or code_like)
        items = codes_by_cat.get(cat, []) if cat else []
        std_vals = [it.code_value for it in items]
        std_val_set = set(std_vals)

        sem_status = "skipped"
        sem_issues: list[str] = []
        range_issues: list[str] = []

        if is_code:
            if not cat or not items:
                status = "code_table_missing"
                status_label = "码值标准不存在"
                code_missing += 1
                sem_status = "skipped"
                sem_skipped += 1
                if not cat:
                    note = f"字段 {col.name}（{sf.cn_name}）为代码类/码值字段，但标准字典未维护码值分类，码值标准不存在"
                else:
                    note = f"字段 {col.name}（{sf.cn_name}）关联代码分类「{cat}」，但代码表中不存在该分类或无取值，码值标准不存在"
            else:
                status = "code_ok"
                status_label = "码值标准已命中"
                code_ok += 1
                # 要求 3：code 表有语义就校验，没有就跳过
                items_with_sem = [it for it in items if (it.code_name or "").strip() or (it.code_definition or "").strip()]
                raw_meta = " ".join(x for x in (col.comment or "", getattr(col, "domain", "") or "") if x)
                declared_map = parse_comment_code_map(raw_meta)
                if not items_with_sem:
                    sem_status = "skipped"
                    sem_skipped += 1
                else:
                    sem_by_val = {it.code_value: (it.code_name or "", it.code_definition or "") for it in items}
                    if declared_map:
                        for v, decl_cn in declared_map.items():
                            if v in sem_by_val:
                                std_cn, std_def = sem_by_val[v]
                                if (std_cn or std_def) and not _semantic_matches(decl_cn, std_cn, std_def):
                                    sem_issues.append(
                                        f"码值 '{v}' 注释语义「{decl_cn}」与代码表「{std_cn or std_def}」不一致"
                                    )
                        if sem_issues:
                            sem_status = "mismatch"
                            sem_mismatch += 1
                        else:
                            sem_status = "checked_ok"
                    else:
                        sem_status = "available"

                # 要求 4：DDL [值域:...] 与跨项目沉淀 DictEntry 必须在标准代码表范围内
                ddl_vals = list(col.domain_values or [])
                for k in declared_map:
                    if k not in ddl_vals:
                        ddl_vals.append(k)
                out_ddl = sorted({v for v in ddl_vals if v not in std_val_set})
                if out_ddl:
                    range_issues.append(
                        f"DDL 值域注释含超出标准代码表「{cat}」范围的取值："
                        + "、".join(out_ddl[:8])
                    )
                de_vals = entry_by_col.get(up, [])
                out_de = sorted({v for v in de_vals if v not in std_val_set})
                if out_de:
                    range_issues.append(
                        f"沉淀字典值域含超出标准代码表「{cat}」范围的取值："
                        + "、".join(out_de[:8])
                    )
                if range_issues:
                    range_issue_cols += 1

                note_parts = [f"命中标准「{sf.cn_name}」· 代码表「{cat}」（{len(items)} 项）"]
                if sem_status == "skipped":
                    note_parts.append("代码表无中文语义，语义校验已跳过")
                elif sem_status == "mismatch":
                    note_parts.append("；".join(sem_issues))
                if range_issues:
                    note_parts.append("；".join(range_issues))
                note = "；".join(note_parts)
        else:
            status = "field_ok"
            status_label = "字典已命中"
            note = f"命中标准「{sf.cn_name}」（{sf.std_type or sf.std_format or '标准字段'}）"

        cols_out.append({
            "name": col.name,
            "ddl_type": col.type_raw,
            "ddl_comment": col.comment,
            "found": True,
            "is_code_col": is_code,
            "status": status,
            "status_label": status_label,
            "std_cn": sf.cn_name,
            "std_type": sf.std_type,
            "std_format": sf.std_format,
            "std_length": sf.length,
            "std_precision": sf.precision,
            "code_category": cat,
            "code_count": len(items),
            "code_values": std_vals,
            "code_items": [
                {"code_value": it.code_value, "code_name": it.code_name, "code_definition": it.code_definition}
                for it in items
            ],
            "semantic_status": sem_status,
            "semantic_issues": sem_issues,
            "range_issues": range_issues,
            "note": note,
        })

    return {
        "loaded": True,
        "table_name": table.full_name,
        "columns": cols_out,
        "summary": {
            "total": len(table.columns),
            "matched": matched,
            "code_ok": code_ok,
            "code_missing": code_missing,
            "field_missing": field_missing,
            "semantic_mismatch": sem_mismatch,
            "semantic_skipped": sem_skipped,
            "range_issues": range_issue_cols,
        },
    }


def _is_fallback_code_literal(val: str) -> bool:
    """标准层约定兜底值（空串、@@源值前缀、-1/NULL 类占位）不视为越界。"""
    v = (val or "").strip()
    if v == "" or v.startswith("@@"):
        return True
    return False


def _strip_sql_comments(sql: str) -> str:
    """去掉 -- 与 /* */ 注释但保留单引号字符串字面量，供码值集合扫描用。"""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i + 2)
            i = n if j < 0 else j
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def audit_sql_code_range(sql: str, table_match: dict[str, Any]) -> list[str]:
    """核对 rule.code_valid 断言 SQL 中的码值字面量集合是否都在标准代码表范围内。"""
    if not sql or not table_match or not table_match.get("loaded"):
        return []
    code_cols = {
        c["name"].upper(): c
        for c in table_match.get("columns") or []
        if c.get("status") == "code_ok" and c.get("code_values")
    }
    if not code_cols:
        return []

    no_comments = _strip_sql_comments(sql)
    issues: list[str] = []
    for m in _SQL_IN_RE.finditer(no_comments):
        col = m.group(1).upper()
        if col not in code_cols:
            continue
        body = m.group(2)
        # 子查询 IN (SELECT ...) 不做字面量越界判断
        if re.search(r"\bSELECT\b", body, re.I):
            continue
        lits = [s.replace("''", "'") for s in _SQL_STR_LIT_RE.findall(body)]
        if not lits:
            continue
        std_set = set(code_cols[col]["code_values"])
        cat = code_cols[col]["code_category"]
        out = sorted({v for v in lits if not _is_fallback_code_literal(v) and v not in std_set})
        if out:
            issues.append(
                f"字段 {col} 在 SQL 中列举了不在标准代码表「{cat}」范围内的码值："
                + "、".join(f"'{x}'" for x in out[:8])
                + (f" 等 {len(out)} 项" if len(out) > 8 else "")
            )
    return issues


def prompt_context(
    db: Session,
    tables: list[ddlmod.Table],
    target_table: str,
    *,
    logic_text: str = "",
) -> str:
    """为 SDM 功能点的用例与 SQL 生成构造【标准数据字典对照】提示块。"""
    if not has_entries(db) or not target_table:
        return ""
    up = target_table.strip().strip('"`').upper()
    short = up.rsplit(".", 1)[-1]
    tgt = next((t for t in tables if t.full_name.upper() == up or t.name.upper() == short), None)
    if tgt is None or not tgt.columns:
        return ""

    m = match_table_columns(db, tgt, logic_text=logic_text)
    if not m.get("loaded"):
        return ""

    lines = [
        f"【标准数据字典对照（按英文名关联 {tgt.full_name}）】",
        "以下字段定义与代码表取值来自行内标准数据字典；生成码值检查（rule.code_valid）与字段质量用例时必须以本表为准：",
    ]
    code_ok_cols = [c for c in m["columns"] if c["status"] == "code_ok"]
    code_miss_cols = [c for c in m["columns"] if c["status"] in ("code_std_missing", "code_table_missing")]
    field_ok_cols = [c for c in m["columns"] if c["status"] == "field_ok"]
    field_miss_cols = [c for c in m["columns"] if c["status"] == "field_missing"]

    if code_ok_cols:
        lines.append("1) 已命中标准代码表的码值字段（断言 SQL 取值集合及转换表 STD_CODEVL 必须在下方标准码值范围内，可保留 '' / '@@'||源值 兜底约定）：")
        for c in code_ok_cols:
            items = c["code_items"]
            has_sem = c["semantic_status"] != "skipped"
            if len(items) <= 40:
                if has_sem:
                    val_str = "、".join(
                        f"'{it['code_value']}'({it['code_name']})" if it["code_name"] else f"'{it['code_value']}'"
                        for it in items
                    )
                else:
                    val_str = "、".join(f"'{it['code_value']}'" for it in items)
            elif len(items) <= 200:
                # 码值稍多时给全量取值确保范围校验完整，前 10 项附中文语义示例
                val_str = "、".join(f"'{it['code_value']}'" for it in items)
                if has_sem:
                    sem_sample = "、".join(
                        f"'{it['code_value']}'={it['code_name']}"
                        for it in items[:10] if it["code_name"]
                    )
                    if sem_sample:
                        val_str += f"；语义示例：{sem_sample}…"
            else:
                val_str = (
                    "、".join(f"'{it['code_value']}'" for it in items[:40])
                    + f" …（共 {len(items)} 项，SQL 可关联 DDL 中的码值转换表 STD_CODEVL 并核对其值落在标准码值范围内）"
                )
            sem_note = (
                "代码表含中文语义，转码核查须对照中文含义一致"
                if has_sem else "代码表无中文语义，语义校验跳过"
            )
            lines.append(
                f"  - {c['name']}（{c['std_cn']}｜{c['std_type'] or '代码类'}｜分类：{c['code_category']}，{sem_note}）：{val_str}"
            )
            if c["semantic_issues"]:
                lines.append(f"    * 语义冲突预警：{'；'.join(c['semantic_issues'])}")
            if c["range_issues"]:
                lines.append(f"    * 值域越界预警：{'；'.join(c['range_issues'])}")

    if code_miss_cols:
        lines.append("2) 码值标准不存在的字段（严禁编造合法码值清单，请在用例说明中显式标注「码值标准不存在」）：")
        for c in code_miss_cols:
            lines.append(f"  - {c['name']}：{c['note']}")

    if field_ok_cols:
        brief = "；".join(
            f"{c['name']}={c['std_cn']}({c['std_type'] or c['std_format']}{('/' + c['std_length']) if c['std_length'] else ''})"
            for c in field_ok_cols[:30]
        )
        lines.append(f"3) 已命中标准定义的普通字段（{len(field_ok_cols)} 列）：{brief}")

    if field_miss_cols:
        names = "、".join(c["name"] for c in field_miss_cols[:20])
        lines.append(f"4) 标准数据字典未命中的普通字段（{len(field_miss_cols)} 列）：{names}")

    return "\n".join(lines)
