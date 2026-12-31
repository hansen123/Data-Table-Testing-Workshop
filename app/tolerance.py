"""容差（Tolerance）：把「允许存在误差」落成可判定的规则。

关键判断：**不是所有断言都能放宽**。
- 条数、唯一性、非空、值域、时序 → 差一条就是数据丢失或错位，必须精确
- 勾稽、金额汇总 → 浮点聚合本身有舍入误差，允许相对误差
- 精度校验 → 本身就是验舍入，容差必须比被验的精度更小

如果全局放宽成 0.01，等于把"少汇总一条记录"和"金额差 3 分钱"都判成通过，
测试就失去意义了。所以容差按断言类型分别给，且默认值可被项目级配置覆盖。

这个模块被三处共用：SQL 生成（写 CASE WHEN）、执行器（复核）、报告（说明依据）。
三处必须用同一套算法，否则会出现"SQL 判 PASS、执行器判 FAIL"的自相矛盾。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .kinds import EXACT_KINDS  # 精确类型只在一处定义，避免新增断言时漏改


@dataclass(frozen=True)
class Tolerance:
    type: str = "exact"      # exact / abs / rel
    value: float = 0.0

    @property
    def is_exact(self) -> bool:
        return self.type == "exact" or self.value <= 0

    def describe(self) -> str:
        if self.is_exact:
            return "精确匹配"
        if self.type == "abs":
            return f"绝对误差 ≤ {_fmt(self.value)}"
        if self.type == "rel":
            return f"相对误差 ≤ {_fmt(self.value * 100)}%"
        return "精确匹配"

    def short(self) -> str:
        if self.is_exact:
            return "精确"
        if self.type == "abs":
            return f"±{_fmt(self.value)}"
        return f"±{_fmt(self.value * 100)}%"

    def sql_condition(self, actual: str, expected: str) -> str:
        """生成断言 SQL 里的判定条件。必须与 judge() 严格等价。

        相对误差统一加一个 1e-6 的绝对余量：期望值为 0 时避免退化成"必须精确相等"，
        也让 SQL 与 Python 两侧使用完全相同的阈值（历史上 SQL 加、Python 不加，
        临界值上会给出相反的结论）。
        """
        if self.is_exact:
            # 用 ABS(a-e) = 0 而不是 a = e：前者对 DECIMAL/整型/浮点一致，
            # 后者在跨类型比较时（如 '3' 与 3）在 PostgreSQL 上会直接报错
            return f"ABS({actual} - {expected}) = 0"
        if self.type == "abs":
            return f"ABS({actual} - {expected}) <= {_num(self.value)}"
        return (f"ABS({actual} - {expected}) <= "
                f"ABS({expected}) * {_num(self.value)} + {_num(float(_REL_EPS))}")

    def judge(self, actual, expected) -> tuple[bool | None, Decimal | None]:
        """返回 (是否通过, 差额)。无法比较时返回 (None, None)。

        无法比较包括：空值/空串、一边数值一边文本、非数值文本只有一边。
        这类情况必须由调用方记为 error（或未验证），不能当作失败或通过。
        """
        a, e = _dec(actual), _dec(expected)
        if a is None or e is None:
            sa, se = _text(actual), _text(expected)
            if sa is None or se is None:
                return None, None
            # 一边能解析为数字、另一边不能：不可比较，不要静默做字符串比较
            if _dec(sa) is not None or _dec(se) is not None:
                return None, None
            return sa == se, None
        diff = a - e
        adiff = abs(diff)
        if self.is_exact:
            return adiff == 0, diff
        if self.type == "abs":
            return adiff <= Decimal(str(self.value)), diff
        limit = abs(e) * Decimal(str(self.value)) + _REL_EPS
        return adiff <= limit, diff


# 按断言类型推断默认容差。project_default 只作用于可放宽的类型。
_KIND_RULES: dict[str, Tolerance] = {
    "reconcile": Tolerance("rel", 0.001),   # 勾稽：允许千分之一，覆盖浮点聚合误差
    "numeric": Tolerance("abs", 0.01),      # 精度：容差必须小于被验的 2 位小数
}


def default_for(kind: str, project_tol: Tolerance | None = None) -> Tolerance:
    """给某类断言挑一个合适的默认容差。"""
    kind = (kind or "").strip()
    if kind in EXACT_KINDS:
        return Tolerance("exact", 0.0)
    base = _KIND_RULES.get(kind)
    if base is None:
        return Tolerance("exact", 0.0)
    # 项目级配置只覆盖"可放宽"的类型，且不能把 abs 容差放宽到盖住被验精度
    if project_tol and not project_tol.is_exact:
        if kind == "reconcile" and project_tol.type == "rel":
            return project_tol
        if kind == "numeric" and project_tol.type == "abs":
            return Tolerance("abs", min(project_tol.value, 0.01))
    return base


def parse(tol_type: str, tol_value) -> Tolerance:
    t = (tol_type or "exact").strip().lower()
    if t not in ("exact", "abs", "rel"):
        t = "exact"
    try:
        v = float(tol_value or 0)
    except (TypeError, ValueError):
        v = 0.0
    if t == "exact" or v <= 0:
        return Tolerance("exact", 0.0)
    return Tolerance(t, v)


#: 相对容差的绝对余量（与 SQL 条件里的 0.000001 是同一个值）
_REL_EPS = Decimal("0.000001")


def _text(v) -> str | None:
    """把值收敛成可比较的文本；None/空串/布尔视为"没有值"。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, bytes):
        return None
    s = str(v).strip()
    return s or None


def _dec(v) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return v
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    s = str(v).strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _num(v: float) -> str:
    """把容差值写成 SQL 字面量。

    不能用 f"{v:.10f}"：1e-12 会被格式化成 0，等于把容差悄悄改成"精确匹配"。
    用 15 位有效数字，极小值保留科学计数法（Oracle/MySQL/PG/Hive 都接受）。
    """
    s = format(float(v), ".15g")
    return s if s not in ("", "-0") else "0"


def _fmt(v: float) -> str:
    s = f"{v:.6f}".rstrip("0").rstrip(".")
    return s or "0"
