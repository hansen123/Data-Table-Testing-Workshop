"""断言类型的唯一注册表。

为什么要有这一张表：
断言类型同时被生成（mock / 只读模板）、执行（容差）、审计（契约与噪声词）、
报告（排查建议）、交付（CSV 标签）、前端（筛选下拉）消费。此前这些知识分别写在
labels / tolerance / report / audit / main / mock_engine / readonly_sql / prompts，
共十余处；漏改一处就会出现"交付包里印英文码""新增类型无法判精确"这类问题。

约定：
- 新增一种断言类型：在这里加一行 + 在 readonly_sql / mock_engine 里加生成函数；
- 其余模块一律从这里派生，不再各自维护枚举副本。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class KindSpec:
    code: str
    label: str
    exact: bool
    suggestion: str
    readonly: bool = False      # 是否可用于只读核查（不造数）
    dimension: str = ""         # 默认维度，供前端筛选与生成侧参考


_S = {
    "count": "条数不符通常是过滤条件写错或加工漏写。先比对源表与目标表条数，确认是少写、多写还是重复写。",
    "unique": "出现重复键说明去重没生效或去重键选错。检查 DISTINCT / GROUP BY 的键是否覆盖业务唯一键。",
    "not_null": "关键字段出现空值。检查关联是否误用 INNER JOIN 丢数据，或字段映射有遗漏。",
    "reconcile": "勾稽差额不为零。检查汇总口径（漏分组？含已剔除记录？）以及金额是否在中途被截断。",
    "domain": "取值越界。检查码值映射表是否更新，或源端新增了未登记的码值。",
    "compare": "两表不一致。按主键抽样比对，确认是关联条件错位还是字段映射错误。",
    "idempotent": "重跑后数据变化，说明幂等没做。检查是否缺按批次删除或 MERGE 逻辑。",
    "numeric": "精度超差。检查中间计算是否用了 FLOAT 而非 DECIMAL，以及舍入发生在哪一步。",
    "timeliness": "日期归属错误。检查批次日期取值来源与分区字段是否一致。",
    "coverage": "孤儿数据：目标表有、源表找不到对应业务键。检查关联条件是否漏过滤，或加工是否写入了源端不存在的键。",
}

KINDS: dict[str, KindSpec] = {
    "count": KindSpec("count", "结果条数", True, _S["count"], dimension="normal"),
    "unique": KindSpec("unique", "唯一性", True, _S["unique"], readonly=True,
                       dimension="unique"),
    "not_null": KindSpec("not_null", "非空", True, _S["not_null"], readonly=True,
                         dimension="not_null"),
    "reconcile": KindSpec("reconcile", "勾稽", False, _S["reconcile"], readonly=True,
                          dimension="reconcile"),
    "domain": KindSpec("domain", "值域", True, _S["domain"], readonly=True,
                       dimension="domain"),
    "compare": KindSpec("compare", "逐行比对", True, _S["compare"], readonly=True,
                        dimension="compare"),
    "idempotent": KindSpec("idempotent", "幂等重跑", True, _S["idempotent"],
                           dimension="idempotent"),
    "numeric": KindSpec("numeric", "数值精度", False, _S["numeric"],
                        dimension="numeric"),
    "timeliness": KindSpec("timeliness", "时序", True, _S["timeliness"], readonly=True,
                           dimension="timeliness"),
    "coverage": KindSpec("coverage", "加工完整性", True, _S["coverage"], readonly=True,
                         dimension="coverage"),
}

#: 精确判定的断言类型
EXACT_KINDS: frozenset[str] = frozenset(k for k, v in KINDS.items() if v.exact)
#: 只读核查可用的断言类型
READONLY_KINDS: frozenset[str] = frozenset(k for k, v in KINDS.items() if v.readonly)
#: 标签与排查建议（报告/交付/前端共用）
LABELS: dict[str, str] = {k: v.label for k, v in KINDS.items()}
SUGGESTIONS: dict[str, str] = {k: v.suggestion for k, v in KINDS.items()}
DEFAULT_SUGGESTION = "按预期说明核对加工逻辑。"


def get(code: str | None) -> KindSpec | None:
    return KINDS.get((code or "").strip().lower())


def label(code: str | None) -> str:
    spec = get(code)
    return spec.label if spec else (code or "")


def suggestion(code: str | None) -> str:
    spec = get(code)
    return spec.suggestion if spec else DEFAULT_SUGGESTION
