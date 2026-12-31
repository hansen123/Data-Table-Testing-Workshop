"""用例覆盖槽位（Case Slot）。

问题：让模型自由生成用例，两次运行可能 13 条 / 12 条，post_filter 3 / 2、
direction 1 / 2。条数和覆盖随模型波动，"两次结果一致"就无从谈起。

解法：由代码先算出这个功能点**必须覆盖的槽位**（维度 × 断言 × 具体方向），
模型只负责往槽位里填内容；多出来的丢弃、缺的补生成/兜底占位。
这样条数与覆盖矩阵由代码决定，模型影响的是文字与取值质量，而不是覆盖本身。

槽位不追求"越多越好"：一个槽位 = 一条可独立判定的检查项。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import kinds, rules

#: 只读核查计划：dtu_type → 维度。mock_engine 与 pipeline 共用这一份。
READONLY_PLAN: dict[str, list[str]] = {
    "clean":     ["not_null", "domain"],
    "dedup":     ["unique", "not_null"],
    "join":      ["coverage", "not_null"],
    "aggregate": ["reconcile", "unique", "coverage", "not_null"],
    "filter":    ["domain", "not_null", "post_filter"],
    "derive":    ["domain", "not_null", "direction"],
    "scd":       ["timeliness", "unique"],
    "quality":   ["not_null", "domain", "unique"],
    "load":      ["coverage", "timeliness"],
}

_DEDUP_RE = re.compile(r"去重|唯一|重复|主键|一行一客|一客一行|distinct|dedup|unique", re.I)
_DATE_RE = re.compile(r"统计当日|统计日期|切片|分区|etl_?date|日期", re.I)
_COND_RE = re.compile(r"客户类型|额度状态|状态|类型|代码|业务条件|过滤条件|且|以及|条件", re.I)


@dataclass(frozen=True)
class CaseSlot:
    key: str
    dimension: str
    assertion_kind: str
    label: str
    hint: str
    expected_desc: str
    expected_value: str = "0"
    priority: str = "P1"
    #: 槽位级容差覆盖（空表示按断言类型默认分档）。内置规则「数据量核对」用 abs 1。
    tol_type: str = ""
    tol_value: float = 0.0

    def as_dict(self) -> dict:
        return {
            "key": self.key, "dimension": self.dimension,
            "assertion_kind": self.assertion_kind, "label": self.label,
            "hint": self.hint,
        }


def _text(fp) -> str:
    return f"{getattr(fp, 'name', '') or ''} {getattr(fp, 'logic_summary', '') or ''} " \
           f"{getattr(fp, 'source_quote', '') or ''}"


def _one(key: str, dim: str, kind: str, label: str, hint: str,
         expected: str, priority: str = "P1", expected_value: str = "0") -> CaseSlot:
    return CaseSlot(key, dim, kind, label, hint, expected, expected_value, priority)


def build_slots(fp, readonly: bool = True,
                rule_slots: list[CaseSlot] | None = None) -> list[CaseSlot]:
    """按功能点类型 + 文本 + DDL 推断必需槽位。

    只读模式是默认路径；造数模式保持原来的维度计划，不在这里拆方向/过滤细项。
    rule_slots：内置规则库匹配出的槽位（case_rules.rule_slots），排在最前；
    维度计划里与规则槽位同 (维度, 断言) 的项不再重复出槽，direction/post_filter
    的细项槽位始终保留。
    """
    dtu = (getattr(fp, "dtu_type", "") or "").strip()
    text = _text(fp)
    if not readonly:
        # 造数模式的维度由 _dims_for 决定，这里只给一维一槽的兜底
        return [_one(d, d, _KIND_MAP.get(d, "count"), d, d, "按预期说明核对")
                for d in (getattr(fp, "_plan_dims", None) or ["normal"])]

    extra = list(rule_slots or [])
    covered = {(s.dimension, s.assertion_kind) for s in extra}
    plan = list(READONLY_PLAN.get(dtu) or ["not_null", "domain"])
    if dtu == "derive" and _DEDUP_RE.search(text) and "unique" not in plan:
        plan.append("unique")
    slots: list[CaseSlot] = list(extra)
    for dim in plan:
        if dim == "direction":
            slots += [_VARIANT_SLOTS["direction.missing"],
                      _VARIANT_SLOTS["direction.orphan"]]
        elif dim == "post_filter":
            has_date = bool(_DATE_RE.search(text))
            has_cond = bool(_COND_RE.search(text))
            if has_date:
                slots.append(_VARIANT_SLOTS["post_filter.date"])
            if has_cond:
                slots.append(_VARIANT_SLOTS["post_filter.condition"])
            if not has_date and not has_cond:
                slots.append(_VARIANT_SLOTS["post_filter"])
        else:
            spec = _DIM_SPECS.get(dim, _DIM_SPECS["not_null"])
            if (dim, spec[0]) in covered:
                continue
            slots.append(_one(dim, dim, spec[0], spec[1], spec[2], spec[3], spec[4]))
    return slots


_DIM_SPECS = {
    "not_null": ("not_null", "非空完整性", "统计必填字段为空的条数", "空值条数应为 0", "P1"),
    "unique": ("unique", "业务键唯一", "统计业务键重复的组数/重复条数", "重复键条数应为 0", "P0"),
    "domain": ("domain", "码值合法", "统计取值不在数据字典值域内的条数", "越界条数应为 0", "P1"),
    "coverage": ("coverage", "孤儿数据", "统计目标表有、源表找不到对应业务键的条数", "孤儿键条数应为 0", "P1"),
    "reconcile": ("reconcile", "勾稽一致", "目标表与源表金额合计比对", "差额应在容差内", "P0"),
    "timeliness": ("timeliness", "时序合法", "统计结束日期早于开始日期的条数", "逆序条数应为 0", "P1"),
}

_KIND_MAP = {"not_null": "not_null", "unique": "unique", "domain": "domain",
             "coverage": "coverage", "reconcile": "reconcile",
             "timeliness": "timeliness", "direction": "compare",
             "post_filter": "count"}

#: 方向/过滤细项槽位：build_slots 出槽与报告反查检查项名共用同一份定义
_VARIANT_SLOTS: dict[str, CaseSlot] = {
    s.key: s for s in (
        _one("direction.missing", "direction", "compare",
             "打标方向—源表有目标未标记",
             "统计源表存在该业务键、目标表未标记为 1 的条数",
             "源表有记录而目标未标记的条数应为 0", "P0"),
        _one("direction.orphan", "direction", "compare",
             "打标方向—源表无目标已标记",
             "统计源表不存在该业务键、目标表却标记为 1 的条数",
             "源表无记录而目标已标记的条数应为 0", "P0"),
        _one("post_filter.date", "post_filter", "count",
             "过滤结果—统计日期", "统计加工后仍不满足统计日期条件的条数",
             "残留记录条数应为 0", "P0"),
        _one("post_filter.condition", "post_filter", "count",
             "过滤结果—业务条件", "统计加工后仍不满足业务过滤条件的条数",
             "残留记录条数应为 0", "P0"),
        _one("post_filter", "post_filter", "count",
             "过滤结果", "统计加工后仍不满足过滤条件的条数",
             "残留记录条数应为 0", "P0"),
    )
}


def label_for_key(key: str | None, kind: str | None = "",
                  dimension: str | None = "") -> str:
    """用例级检查项名（报告"测试点"列）：槽位 key → 维度 → 断言类型。

    功能点名称是"加工步骤"，不是这条用例在查什么；测试点必须落到检查项。
    rule.* 槽位的名字在 case_rules.GROUPS，由调用方先查，这里不反向依赖。
    """
    for k in ((key or "").strip(), (dimension or "").strip()):
        if not k or k.startswith("rule."):
            continue
        if k in _VARIANT_SLOTS:
            return _VARIANT_SLOTS[k].label
        base = k.split(".", 1)[0]
        if base in _DIM_SPECS:
            return _DIM_SPECS[base][1]
    for spec in _DIM_SPECS.values():
        if spec[0] == (kind or "").strip():
            return spec[1]
    return kinds.label(kind)


def fallback_case(fp, slot: CaseSlot) -> dict:
    """模型没给出该槽位时的确定性占位用例。

    不是"降级放行"：它会进入后续 SQL 生成与审计；如果 SQL 生成不出来，
    会在 gen_sql 的 warnings 里显式出现，而不是静默少一条覆盖。
    """
    name = getattr(fp, "name", "") or "功能点"
    out = {
        "slot": slot.key,
        "title": f"{name} {slot.label}"[:300],
        "dimension": slot.dimension,
        "assertion_kind": slot.assertion_kind,
        "precondition": "只读查询现有数据",
        "test_data_desc": slot.hint,
        "expected_desc": slot.expected_desc,
        "expected_value": ("" if slot.assertion_kind == "reconcile" else slot.expected_value),
        "value_basis": "from_rules",
        "priority": slot.priority,
    }
    if slot.tol_type:
        out["tolerance_type"] = slot.tol_type
        out["tolerance_value"] = slot.tol_value
    return out
