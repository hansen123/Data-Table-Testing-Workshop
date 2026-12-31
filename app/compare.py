"""两次生成的语义对比：功能点骨架 + 覆盖矩阵，不比标题文字。

为什么不用文本 diff：
两次生成的标题措辞几乎必然不同，文本 diff 全是噪声；真正要回答的是
"少没少一个检查方向 / 少没少一个覆盖维度"，所以对比的是：
  - 功能点骨架：DTU 类型 + 源表集合 + 目标表 + 指标英文名
  - 覆盖矩阵：每个骨架上，(维度, 断言类型) 各有几条用例
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from .models import Project

_METRIC_RE = re.compile(r"指标英文名[称]*\s*[：:]\s*([A-Za-z][A-Za-z0-9_]{3,})")


def _metrics(fp) -> tuple[str, ...]:
    text = f"{fp.logic_summary or ''} {fp.source_quote or ''} {fp.name or ''}"
    return tuple(sorted({m.group(1).upper() for m in _METRIC_RE.finditer(text)}))


def point_key(fp) -> tuple:
    """功能点骨架 key；名称/措辞不参与，指标英文名参与。"""
    return (
        (fp.dtu_type or "").strip().lower(),
        tuple(sorted({(t or "").upper() for t in (fp.source_tables or []) if t})),
        (fp.target_table or "").upper(),
        _metrics(fp),
    )


def _key_label(key: tuple) -> str:
    dtu, sources, target, metrics = key
    parts = [dtu or "-"]
    if sources:
        parts.append("源=" + ",".join(sources))
    if target:
        parts.append("目标=" + target)
    if metrics:
        parts.append("指标=" + ",".join(metrics))
    return " / ".join(parts)


def coverage(project: Project) -> dict:
    """按功能点骨架聚合覆盖矩阵。

    返回 {key: {"points": [...names], "matrix": Counter((dim,kind))}}
    """
    out: dict[tuple, dict] = {}
    for fp in project.points:
        key = point_key(fp)
        row = out.setdefault(key, {"points": [], "matrix": Counter()})
        row["points"].append(fp.name)
        for c in fp.cases:
            row["matrix"][((c.dimension or "").strip(), (c.assertion_kind or "").strip())] += 1
    return out


def compare(project_a: Project, project_b: Project) -> dict:
    a, b = coverage(project_a), coverage(project_b)
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    diffs = []
    for key in sorted(set(a) & set(b)):
        ma, mb = a[key]["matrix"], b[key]["matrix"]
        cells = []
        for cell in sorted(set(ma) | set(mb)):
            ca, cb = ma.get(cell, 0), mb.get(cell, 0)
            if ca != cb:
                cells.append({"dimension": cell[0], "assertion_kind": cell[1],
                              "a": ca, "b": cb})
        if cells:
            diffs.append({
                "key": key, "label": _key_label(key),
                "a_names": a[key]["points"], "b_names": b[key]["points"],
                "cells": cells,
            })
    return {
        "a": {"id": project_a.id, "name": project_a.name,
              "points": sum(len(x["points"]) for x in a.values()),
              "cases": sum(sum(x["matrix"].values()) for x in a.values())},
        "b": {"id": project_b.id, "name": project_b.name,
              "points": sum(len(x["points"]) for x in b.values()),
              "cases": sum(sum(x["matrix"].values()) for x in b.values())},
        "point_keys": {"a": len(a), "b": len(b)},
        "only_a": [{"key": k, "label": _key_label(k), "names": a[k]["points"]}
                   for k in only_a],
        "only_b": [{"key": k, "label": _key_label(k), "names": b[k]["points"]}
                   for k in only_b],
        "coverage_diff": diffs,
        "same_skeleton": not only_a and not only_b,
        "same_coverage": not only_a and not only_b and not diffs,
    }
