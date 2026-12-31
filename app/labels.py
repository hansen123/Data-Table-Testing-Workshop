"""枚举码的中文名。

报告、交付包和导出文件是给人看的，不能把 filter、reconcile 这类内部码
直接印在表头和 SQL 注释里。界面上的标签也从这里对齐，避免两套说法。
"""
from __future__ import annotations

from .kinds import LABELS as ASSERTION_LABELS

DTU_LABELS = {
    "clean": "清洗转换",
    "dedup": "去重",
    "join": "关联补全",
    "aggregate": "汇总加工",
    "filter": "过滤剔除",
    "derive": "衍生计算",
    "scd": "拉链与历史",
    "quality": "质量校验",
    "load": "装载",
}

DIMENSION_LABELS = {
    "normal": "正常流程",
    "boundary": "边界值",
    "exception": "异常脏数据",
    "reconcile": "勾稽对账",
    "idempotent": "幂等重跑",
    "timeliness": "时效时序",
    "not_null": "非空完整性",
    "unique": "业务键唯一",
    "domain": "码值合法",
    "coverage": "孤儿数据",
    "compare": "比对一致",
    "post_filter": "过滤结果",
    "direction": "打标方向",
    "numeric": "数值精度",
}

SCOPE_LABELS = {"point": "功能点", "case": "用例", "sql": "SQL"}


def label(mapping: dict[str, str], code: str | None) -> str:
    key = (code or "").strip().lower()
    return mapping.get(key, code or "")
