"""内置测试用例点规则库。

来源：《测试点规则与案例对齐汇总.xlsx》对齐汇总表 67 行（模型层 35 条 /
集市层 10 条 / 指标层 6 条 / 接口层 8 条 / 标准层 7 条 / 新老比对 1 条），
原文逐条入库（app/case_rules_seed.json 由 scripts/gen_case_rules_seed.py 逐行转换），
来源可追溯。

另附 1 条内置补充规则（source 为 SUPPLEMENT_SOURCE，不冒充对齐汇总表原文）：
标准层「字段截断检查」——对齐汇总表标准层没有该测试点，但《开发流程》文档的
表级自动化测试结果里有「字段是否被截断」，按业务主键关联源表全量层与标准层比对
取值长度，归入既有 rule.truncation 槽位组。

用法：
- 生成用例时按功能点目标表的层级前缀（FDM_/ADM_/IDM_/SIL_/SDM_）匹配启用规则；
- 同一意图的规则归并为一个覆盖槽位组（避免 17 条 >=0 检查变成 17 个槽位），
  组内字段全部写进槽位提示，覆盖数量不缩水；
- 无法用一条 SELECT 判定的意图（模型一致性 desc / ETL 策略 / 业务口径确认 /
  指标名称检查 / 标准层阈值类 / 跨库新老比对）只进提示词的人工核查指导，不产用例；
- gen_sql 时把组内 SQL 模板作为骨架参考传给模型（表名字段仍以本项目 DDL 为准）。

只影响真实模型生成路径；mock 演示路径保持原样。
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import CaseRule
from .slots import CaseSlot

#: 槽位组：key → (标签, 维度, 断言类型, 优先级)。维度/断言全部取自现有封闭枚举，
#: >=0 类下限检查归入 domain（越界条数=0），保证只读模板与审计都能判定。
GROUPS: dict[str, tuple[str, str, str, str]] = {
    "rule.pk_unique":       ("主键唯一", "unique", "unique", "P0"),
    "rule.sampling":        ("数据抽样比对", "reconcile", "compare", "P1"),
    "rule.divergence":      ("数据发散勾稽", "reconcile", "reconcile", "P0"),
    "rule.null_rate":       ("关键字段空值率", "not_null", "not_null", "P1"),
    "rule.code_dist":       ("码值分布合法", "domain", "domain", "P1"),
    "rule.code_valid":      ("码值合法性", "domain", "domain", "P1"),
    "rule.limit":           ("数值下限与极限值", "domain", "domain", "P1"),
    "rule.date_valid":      ("日期上限与格式", "timeliness", "timeliness", "P1"),
    "rule.date_default":    ("时间赋值检查", "timeliness", "timeliness", "P1"),
    "rule.relation":        ("表内字段勾稽关系", "reconcile", "count", "P0"),
    "rule.fk_ref":          ("表内引用完整性", "coverage", "coverage", "P1"),
    "rule.fk_external":     ("表外引用完整性", "coverage", "coverage", "P1"),
    "rule.truncation":      ("字段截取长度比对", "reconcile", "compare", "P1"),
    "rule.row_count":       ("数据量核对", "reconcile", "reconcile", "P0"),
    "rule.logic_count":     ("加工逻辑条数勾稽", "reconcile", "count", "P0"),
    "rule.metric_logic":    ("指标口径逻辑复算", "reconcile", "reconcile", "P0"),
    "rule.metric_abnormal": ("指标值异常", "domain", "domain", "P1"),
}

#: 个别槽位组的期望说明/容差覆盖默认值。数据量核对是"去重后条数差 <= 1"，
#: 不能走 reconcile 默认的相对千分之一（18 万行上会放宽到 ±184 条）。
_GROUP_EXPECTED: dict[str, str] = {
    "rule.row_count": "两侧差额绝对值 ≤ 1 时通过（期望值执行时取源侧实时条数）",
}
_GROUP_TOL: dict[str, tuple[str, float]] = {
    "rule.row_count": ("abs", 1.0),
}

#: 标准层专属的"通过条件"：通用文案「违规条数应为 0」会让模型把口径本身
#: 算成违规（把合法落位 1900-01-02 当违规、拿转码后码值去对源表原码值、
#: 拿转码字段长度和源值比），这里把通过的判定写死。只用于 sdm 层规则。
_SDM_EXPECTED: dict[str, str] = {
    "rule.date_default": (
        "源值为空串时目标取约定默认值（BAIL_DUE_DT 9999-12-31、RGSTN_DT/UPD_DT 1900-01-01、"
        "RGSTN_TM/UPD_TM 1900-01-01 00:00:00）；源值去非数字右补 0 至 8 位（时间 14 位）后"
        "以 0 开头的错误值取 1900-01-02（时间 1900-01-02 00:00:00）；其余按规范化日期/时间落位；"
        "与口径不符的条数应为 0（按口径得到的 1900-01-02 是合法落位，不算违规）"),
    "rule.truncation": (
        "按业务主键关联源表全量层与标准层，只比对直接映射（非转码）字段："
        "目标取值长度小于源取值的条数应为 0；转码字段码值长度天然与源值不同，不按长度比对"),
    "rule.code_valid": (
        "转码后的目标码值须落在标准层码值字典（SDM 接口文档码值 / 码值转换表 STD_CODEVL，"
        "或 ''、'@@'||源值 兜底）内，不得拿目标标准码值与源表原码值直接比对；越界条数应为 0"),
}

LAYER_LABELS = {"fdm": "模型层", "adm": "集市层", "idm": "指标层",
                "sil": "接口层", "sdm": "标准层", "migration": "新老比对"}
_LAYER_PREFIX = {"fdm": "FDM_", "adm": "ADM_", "idm": "IDM_", "sil": "SIL_", "sdm": "SDM_"}
_MIGRATION_RE = re.compile(r"迁移|信创|新老比对")


def classify(layer: str, intent: str, expected: str) -> str:
    """意图 → 槽位组。返回空串表示仅作人工核查指导，不自动产用例。"""
    it = (intent or "").strip()
    e = (expected or "").replace(" ", "")
    if "主键唯一" in it:
        return "rule.pk_unique"
    if "抽样" in it:
        return "rule.sampling"
    if "发散" in it:
        return "rule.divergence"
    if "空值率" in it:
        return "rule.null_rate"
    if "码值分布" in it:
        return "rule.code_dist"
    if "码值检查" in it:
        return "rule.code_valid"
    if "截取" in it or "截断" in it:
        return "rule.truncation"
    if "时间赋值" in it:
        return "rule.date_default"
    if "数据量" in it:
        return "rule.row_count"
    if "逻辑分析" in it:
        return "rule.logic_count"
    if "表内字段检查" in it or "金额校验" in it:
        return "rule.limit"
    if "表外字段检查" in it:
        return "rule.fk_external"
    if "表内关系" in it:
        if ">=0" in e:
            return "rule.limit"
        if "日期" in e and ("当日" in e or "格式" in e):
            return "rule.date_valid"
        if "信息表中" in e:
            return "rule.fk_ref"
        return "rule.relation"
    if "表间关系" in it:
        return "rule.relation"
    if "表外关系" in it:
        return "rule.fk_external"
    if "逻辑检查" in it:
        return "rule.metric_logic"
    if "极限值" in it or "异常值" in it:
        return "rule.metric_abnormal"
    # 模型一致性检查（desc）、ETL策略检查、业务口径检查、指标名称检查、标准层阈值类、
    # DS信创迁移：无法用一条只读 SELECT 判定，留作提示词里的人工核查指导
    return ""


def apply_group(rule: CaseRule) -> None:
    key = classify(rule.layer, rule.intent, rule.expected)
    rule.group_key = key
    if key:
        _, dim, kind, prio = GROUPS[key]
        rule.dimension, rule.assertion_kind, rule.priority = dim, kind, prio
    else:
        rule.dimension = rule.assertion_kind = ""
        rule.priority = rule.priority or "P1"


def _bare(name: str) -> str:
    return (name or "").strip().strip('"`[]').rsplit(".", 1)[-1].upper()


def detect_layer(fp) -> str:
    """功能点归属层：先看目标表前缀，再看源表。都没有则不匹配规则。"""
    names = [fp.target_table or ""] + list(fp.source_tables or [])
    for n in names:
        b = _bare(n)
        for layer, pref in _LAYER_PREFIX.items():
            if b.startswith(pref):
                return layer
    return ""


def match_rules(db: Session, fp) -> list[CaseRule]:
    layer = detect_layer(fp)
    text = f"{fp.name or ''} {fp.logic_summary or ''} {fp.source_quote or ''}"
    migration = bool(_MIGRATION_RE.search(text))
    if not layer and not migration:
        return []
    rules = db.scalars(
        select(CaseRule).where(CaseRule.enabled.is_(True)).order_by(CaseRule.id)
    ).all()
    return [r for r in rules
            if (layer and r.layer == layer) or (migration and r.layer == "migration")]


def _hint(rules: list[CaseRule], label: str) -> str:
    parts = []
    for r in rules:
        field = f"{r.field_cn} {r.field_en}".strip()
        exp = (r.expected or r.description or r.rule_desc or r.intent or "").strip()
        # 槽位提示是一行文本，规则描述里的硬换行收成"；"
        exp = re.sub(r"\s*\n\s*", "；", exp)
        parts.append(f"{field}：{exp}" if field else exp)
    body = "；".join(p for p in parts if p)
    return f"按内置规则「{label}」核查：{body}"[:1200]


def group_label(slot_key: str | None) -> str:
    """rule.* 槽位的检查项名；非规则槽位返回空串。"""
    g = GROUPS.get((slot_key or "").strip())
    return f"内置规则—{g[0]}" if g else ""


def rule_slots(rules: list[CaseRule]) -> list[CaseSlot]:
    """匹配到的规则 → 覆盖槽位（一组一槽，组内字段全部进提示）。"""
    grouped: dict[str, list[CaseRule]] = {}
    for r in rules:
        if r.group_key:
            grouped.setdefault(r.group_key, []).append(r)
    out: list[CaseSlot] = []
    for key, (label, dim, kind, prio) in GROUPS.items():
        rs = grouped.get(key)
        if not rs:
            continue
        sdm_only = all(r.layer == "sdm" for r in rs)
        expected_desc = ((_SDM_EXPECTED.get(key) if sdm_only else "") or
                         _GROUP_EXPECTED.get(key) or
                         ("两侧差额应为 0（期望值执行时取源侧实时合计）"
                          if kind == "reconcile" else "违规条数应为 0"))
        tol_type, tol_value = _GROUP_TOL.get(key, ("", 0.0))
        out.append(CaseSlot(key, dim, kind, f"内置规则—{label}",
                            _hint(rs, label), expected_desc, "0", prio,
                            tol_type=tol_type, tol_value=tol_value))
    return out


def rules_prompt(rules: list[CaseRule]) -> str:
    """给 gen_cases 提示词的规则参考块。"""
    if not rules:
        return ""
    auto: dict[str, list[CaseRule]] = {}
    manual: list[CaseRule] = []
    for r in rules:
        if r.group_key:
            auto.setdefault(r.group_key, []).append(r)
        else:
            manual.append(r)
    lines = ["\n【内置用例规则库（本表层级命中的测试团队沉淀规则，槽位里 rule.* 项必须按此设计）】"]
    for key, rs in auto.items():
        label = GROUPS[key][0]
        lines.append(f"◆ {label}（槽位 {key}）")
        for r in rs[:20]:
            field = f"{r.field_cn} {r.field_en}".strip()
            desc = (r.description or r.rule_desc or "").strip()
            exp = (r.expected or "").strip()
            seg = f"  - {field}：" if field else "  - "
            body = "；".join(x for x in (desc, f"预期：{exp}" if exp else "") if x) or r.intent
            lines.append(f"{seg}{body}"[:300])
    if manual:
        lines.append("◆ 以下为人工核查指导项，无法用一条只读 SELECT 判定，不要为它们生成用例：")
        for r in manual[:10]:
            lines.append(f"  - {r.intent}：{(r.description or r.rule_desc or r.expected or '').strip()}"[:200])
    return "\n".join(lines) + "\n"


def _usable_template(sql: str) -> bool:
    s = (sql or "").strip()
    return bool(s) and s.lower().startswith(("select", "with"))


def sql_reference(rules: list[CaseRule], slot_key: str,
                  fallback: list[CaseRule] | None = None) -> str:
    """给 gen_sql 提示词的模板参考块。

    集市层规则写"同模型层"时，回退取模型层同组内置模板。
    模板里的表名/字段/批次日期是样例，只作口径与骨架参考。
    """
    if not slot_key or not slot_key.startswith("rule."):
        return ""
    rs = [r for r in rules if r.group_key == slot_key and _usable_template(r.sql_template)]
    if not rs and fallback:
        rs = [r for r in fallback
              if r.group_key == slot_key and _usable_template(r.sql_template)]
    if not rs:
        return ""
    label = GROUPS.get(slot_key, (slot_key,))[0]
    lines = [f"\n【内置规则 SQL 模板参考（{label}）】",
             "以下是测试团队沉淀的同类检查 SQL。口径与写法可参考，但表名、字段必须改用"
             "本项目 DDL 里真实存在的对象；${etl_date}/${etl_date1} 及 '20251231' 等字面日期"
             "是样例批次占位，须换成本项目实际批次口径；最终仍必须改写为返回一行"
             "actual/expected/verdict 的单条 SELECT。"]
    for r in rs[:2]:
        tpl = r.sql_template.strip()
        if len(tpl) > 1400:
            tpl = tpl[:1400] + "\n…（模板过长已截断，完整模板见规则库）"
        head = " ".join(x for x in (r.intent, r.field_en) if x)
        tail = (r.expected or r.rule_desc or "").strip()
        lines.append((f"--- {head}：{tail}" if tail else f"--- {head}")[:200])
        lines.append(tpl)
    return "\n".join(lines) + "\n"


#: 种子规则没带 SQL 模板、gen_sql 容易把口径写偏的槽位：补一段固定的口径要求。
#: 实测标准层码值检查会被写成"目标码值 = 源表原码值"或编造 NOT IN 码值清单。
_SLOT_SQL_GUIDE: dict[str, str] = {
    "rule.code_valid": (
        "目标码值是否合法必须按标准数据字典与码值转换表双重约束核对：\n"
        "- 若上下文提供了【标准数据字典对照】及对应代码表取值，目标码值字段（非空且不以 '@@' 开头）"
        "必须落在标准代码表 CODE_VALUE 范围内；DDL 同时有 ORIG_CODEVL / STD_CODEVL 码值转换表时，"
        "需校验目标值 EXISTS 于该表 STD_CODEVL 且转换表 STD_CODEVL 不超出标准代码表范围。\n"
        "- 合法取值 = 标准代码表取值（或字典 STD_CODEVL）∪ 空串 '' ∪ 字典无匹配时的约定兜底（如 '@@'||源值）。\n"
        "- 若代码表含中文语义（CODE_NAME），转码用例说明/校验须确保转码前后中文含义一致；若代码表无中文语义，则跳过语义比对，不编造中文描述。\n"
        "- 对标记「码值标准不存在」的字段，禁止自行编造 NOT IN ('01','02',...) 码值清单。\n"
        "- 禁止把「目标码值 = 源表原码值」当作合法条件；禁止引用 DDL 里不存在的列名。"
    ),
}


def slot_sql_guide(slot_key: str | None) -> str:
    """给 gen_sql 提示词的槽位口径补充；无补充返回空串。"""
    key = (slot_key or "").strip()
    body = _SLOT_SQL_GUIDE.get(key)
    if not body:
        return ""
    label = GROUPS.get(key, (key,))[0]
    return f"\n【槽位口径要求（{label}，{key}）】\n{body}\n"


def basis_ref(slot_key: str | None, rules: list[CaseRule]) -> str:
    """rule.* 槽位命中的规则行引用（rule#60、rule#61…）：写进 SQL 依据，审计据此回查。"""
    key = (slot_key or "").strip()
    if not key.startswith("rule."):
        return ""
    ids = [r.id for r in (rules or [])
           if getattr(r, "group_key", "") == key and getattr(r, "id", None)]
    return "、".join(f"rule#{i}" for i in ids[:8])


def fdm_fallback_rules(db: Session) -> list[CaseRule]:
    return db.scalars(
        select(CaseRule).where(CaseRule.layer == "fdm", CaseRule.enabled.is_(True))
    ).all()


# ---------------------------------------------------------------- 内置种子
# 67 行原文存 app/case_rules_seed.json（scripts/gen_case_rules_seed.py 从
# 《测试点规则与案例对齐汇总.xlsx》的「对齐汇总表」逐行转换），长 SQL/提示词不手抄。
_SEED_PATH = Path(__file__).with_name("case_rules_seed.json")
_SEED_FIELDS = ("layer", "checkpoint", "name", "field_cn", "field_en", "intent",
                "description", "expected", "sql_template", "rule_desc", "prompt")
_LEGACY_SEED_PREFIX = "内置种子："


@lru_cache(maxsize=1)
def _seed_rows() -> tuple[dict, ...]:
    """对齐汇总表的 67 行内置种子（顺序同表内序号）。"""
    data = json.loads(_SEED_PATH.read_text(encoding="utf-8"))
    return tuple({k: r.get(k, "") for k in _SEED_FIELDS} for r in data)


SEED_SOURCE = ("内置种子：测试点规则与案例对齐汇总.xlsx（对齐汇总表 67 行，2026-12）"
               "· 标准层补充 1 条")

SUPPLEMENT_SOURCE = ("内置补充：标准层字段截断检查"
                     "（来源：开发流程文档·自动化测试结果 表级「字段是否被截断」，2026-12）")

#: 对齐汇总表之外的内置补充规则。标准层开发流程文档的表级测试结果要求核查
#: 目标字段是否被截断，对齐汇总表标准层没有这一测试点，单独补 1 条；
#: source 用自己的 SUPPLEMENT_SOURCE，不冒充对齐汇总表原文。
_EXTRA_ROWS: tuple[dict, ...] = (
    {
        "layer": "sdm", "checkpoint": "字段截断检查", "name": "",
        "field_cn": "", "field_en": "", "intent": "字段截断检查",
        "description": "", "expected": "", "sql_template": "",
        "rule_desc": ("字段是否被截断：按业务主键关联源表全量层与标准层，"
                      "目标字段取值长度小于源字段取值的条数为 0 时通过（无字段被截断）"),
        "prompt": "", "source": SUPPLEMENT_SOURCE,
    },
)


def _extra_rows() -> tuple[dict, ...]:
    return tuple(dict(r) for r in _EXTRA_ROWS)


def _seed_new(db: Session) -> int:
    n = 0
    for row in _seed_rows() + _extra_rows():
        r = CaseRule(**{k: row.get(k, "") for k in _SEED_FIELDS},
                     builtin=True, source=row.get("source") or SEED_SOURCE)
        apply_group(r)
        db.add(r)
        n += 1
    db.flush()
    return n


def ensure_seed(db: Session) -> int:
    """写入/升级内置种子（对齐汇总表 67 行 + 标准层补充 1 条 = 68 条）。

    - 规则表为空：灌入当前种子；
    - 已是当前种子（builtin 且 source == SEED_SOURCE）：不动，用户删改过的行不会回来；
    - 还是旧版内置种子（builtin 且 source 是「内置种子：」开头的旧来源）：
      整批删掉旧种子行、换成本版种子；手工新增/导入的行不碰。
    """
    if db.scalar(select(func.count()).select_from(CaseRule)):
        cur = db.scalar(select(func.count()).select_from(CaseRule).where(
            CaseRule.builtin.is_(True), CaseRule.source == SEED_SOURCE))
        if cur:
            return 0
        legacy = [r for r in db.scalars(
            select(CaseRule).where(CaseRule.builtin.is_(True))).all()
            if (r.source or "").startswith(_LEGACY_SEED_PREFIX)]
        if not legacy:
            return 0
        for r in legacy:
            db.delete(r)
        db.flush()
    return _seed_new(db)
