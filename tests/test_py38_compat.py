"""py3.8 兼容守卫：运行时会被 eval 的注解不得用 PEP585 内建泛型 / PEP604 union。

SQLAlchemy 的 Mapped[...]、pydantic 字段、FastAPI 端点签名会在 import/建类时
eval 注解字符串；py3.8 上 `list[X]` 报 'type' object is not subscriptable、
`A | None` 报 unsupported operand。普通函数注解有 future import 不 eval，不在守卫范围。
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
_BUILTIN_GENERIC = {"list", "dict", "set", "tuple", "frozenset", "type"}


def _bad(node) -> bool:
    if node is None:
        return False
    for n in ast.walk(node):
        if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name) \
                and n.value.id in _BUILTIN_GENERIC:
            return True
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr):
            return True
    return False


def _is_orm_or_pydantic(cls: ast.ClassDef) -> bool:
    for b in cls.bases:
        name = getattr(b, "id", None) or getattr(b, "attr", None)
        if name in {"BaseModel", "Base"}:
            return True
    return False


def _is_endpoint(fn: ast.FunctionDef) -> bool:
    for d in fn.decorator_list:
        src = ast.dump(d)
        if "router" in src or ("app" in src and "attribute" in src):
            return True
    return False


class Py38AnnotationCompatTest(unittest.TestCase):
    def test_no_runtime_eval_pep585_604(self):
        offenders = []
        for py in sorted(APP.rglob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and _is_orm_or_pydantic(node):
                    for stmt in node.body:
                        if isinstance(stmt, ast.AnnAssign) and _bad(stmt.annotation):
                            offenders.append(f"{py.name}:{stmt.lineno} 字段注解")
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and _is_endpoint(node):
                    for a in list(node.args.args) + list(node.args.kwonlyargs):
                        if _bad(a.annotation):
                            offenders.append(f"{py.name}:{a.lineno} 端点参数 {a.arg}")
                    if _bad(node.returns):
                        offenders.append(f"{py.name}:{node.lineno} 端点返回")
        self.assertEqual(offenders, [], "py3.8 不兼容的运行时注解：" + "; ".join(offenders))


if __name__ == "__main__":
    unittest.main()