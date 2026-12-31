"""生成规则的单一来源（文本 + 判定常量）。

提示词需要"告诉模型怎么拆"，代码需要"按同一规则剪枝/合并"。此前这两份
各写各的，改一处忘另一处就会出现"提示词说不要拆 load，代码又把 load 点删了"
这类不一致。这里把规则文本与可判定的常量放在一处：
- 提示词从 SPLIT_BOUNDARY_RULES 生成；
- pipeline 从 LOAD_EVIDENCE / DATE_FILTER_RE 执行。
"""
from __future__ import annotations

import re

#: 结果表装载/写入的证据词。用于判断"装载"是不是需求单独描述的动作。
LOAD_EVIDENCE = ("写入", "落表", "装载", "加载", "写入到", "输出到", "插入", "入库")

#: 需求里明确要求"取 etl_date 为数据统计当日"时，必须保留 filter 点。
DATE_FILTER_RE = re.compile(r"取\s*etl_?date\s*(?:是|为|在)?\s*数据统计当日", re.I)

#: 拆点边界规则（文本）。提示词直接引用，避免两处措辞漂移。
SPLIT_BOUNDARY_RULES = (
    "结果表装载/写入不是独立功能点：打标、汇总、清洗点自身就包含落表动作。\n"
    "    只有需求单独描述「批量装载/分区写入/幂等重跑」时，才拆 load 点。",
    "指标中英文名称对照是元数据，不是加工步骤，不要据此拆点。",
    "「按客户编号去重统计，存在记录则标记为是」只拆一个 derive 点：\n"
    "    去重是打标点内部的步骤，assertion_hints 里带 unique，不要单独拆 dedup 点。",
    "只要口径里出现「取etl_Date/etl_date为数据统计当日」，就必须保留一个 filter 点；\n"
    "    不要因为后面有去重、汇总或打标就把它省掉。",
)


def split_boundary_text() -> str:
    """渲染成提示词里的缩进列表。"""
    return "\n".join(f"  · {r}" for r in SPLIT_BOUNDARY_RULES)
