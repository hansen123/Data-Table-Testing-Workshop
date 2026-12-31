"""跨项目数据字典：把 DDL 注释里的 [值域]/[关联] 沉淀成可复用的结构化知识。

为什么需要它：DDL 语法表达不了码值和外键指向，真实数仓把这些写在注释里。
单个项目解析一次就丢，下一个项目遇到同一张表又得重新猜。沉淀成全局字典后，
生成用例/SQL 时可以把「当前 DDL 没给、但别的项目给过」的码值和关联补进上下文，
减少模型推断和「目标表/关联待确认」这类警告。

边界：字典只存码值与关联两类硬事实，不存业务口径散文；每条带来源项目与时间，
审计时 from_dictionary 依据可回溯到具体来源，过期知识以最新来源覆盖。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ddl as ddlmod
from .models import DictEntry, Project


def _base(name: str) -> str:
    return (name or "").strip().upper().rsplit(".", 1)[-1]


def absorb_ddl(db: Session, tables: list[ddlmod.Table],
               project_id: int, label: str) -> int:
    """把解析出的值域/关联 upsert 进全局字典，返回写入条数。"""
    proj = db.get(Project, project_id)
    if proj is not None and proj.is_rehearsal:
        return 0
    n = 0
    for t in tables:
        tn = _base(t.name)
        if not tn:
            continue
        for c in t.columns:
            cn = (c.name or "").strip().upper()
            if not cn:
                continue
            if c.domain or c.domain_values or c.range_lo is not None or c.range_hi is not None:
                payload = {"raw": c.domain or "", "values": list(c.domain_values or []),
                           "lo": c.range_lo, "hi": c.range_hi}
                n += _upsert(db, "domain", tn, cn, payload, project_id, label)
            if c.fk:
                n += _upsert(db, "fk", tn, cn, {"target": c.fk}, project_id, label)
    return n


def _upsert(db: Session, kind: str, tn: str, cn: str, payload: dict,
            project_id: int, label: str) -> int:
    row = db.scalars(select(DictEntry).where(
        DictEntry.kind == kind, DictEntry.table_name == tn, DictEntry.column_name == cn
    )).first()
    if row is None:
        db.add(DictEntry(kind=kind, table_name=tn, column_name=cn, payload=payload,
                         source_project_id=project_id, source_label=label))
        # Session 为 autoflush=False：不立即 flush，同批后续项目查不到这条，
        # 会重复 add 撞唯一约束
        db.flush()
    else:
        row.payload = payload
        row.source_project_id = project_id
        row.source_label = label
    return 1


def supplement_context(db: Session, tables: list[ddlmod.Table],
                       extra_names: list[str]) -> str:
    """给生成环节补「当前 DDL 缺失、但字典里有」的码值/关联上下文。

    覆盖两类：
    1. 被引用但当前 DDL 没有的表（含候选目标表），字典里若有它的码值/关联就给出；
    2. 当前 DDL 的列通过 [关联] 指向的外部表（如 FDM_CUST），给出关联路径，
       让模型写 JOIN 时有依据，而不是凭空造一张表。
    """
    known = {_base(t.name) for t in tables}
    referenced = {_base(n) for n in extra_names if n}
    # 当前列的外键指向
    fk_targets = {_base(c.fk) for t in tables for c in t.columns if c.fk}
    wanted = (referenced | fk_targets) - known
    # 当前表里指向外部的关联本身也要展示（表在 DDL 里，但关联目标不在）
    lines: list[str] = []
    for t in tables:
        for c in t.columns:
            if c.fk and _base(c.fk) not in known:
                lines.append(f"- 关联：{t.name}.{c.name} -> {c.fk}")
    if wanted:
        rows = db.scalars(select(DictEntry).where(
            DictEntry.table_name.in_(sorted(wanted))
        )).all()
        for r in rows:
            if r.kind == "domain":
                p = r.payload or {}
                vals = p.get("values") or []
                desc = f"值域 {p.get('raw')}" if p.get("raw") else ""
                if vals:
                    desc += f"（合法取值：{', '.join(map(str, vals[:20]))}）"
                if p.get("lo") is not None or p.get("hi") is not None:
                    desc += f"（区间 {p.get('lo')}~{p.get('hi')}）"
                lines.append(f"- 码值：{r.table_name}.{r.column_name} {desc}".rstrip())
            elif r.kind == "fk":
                lines.append(f"- 关联：{r.table_name}.{r.column_name} -> {(r.payload or {}).get('target')}")
    if not lines:
        return ""
    # 去重保序
    seen, uniq = set(), []
    for ln in lines:
        if ln not in seen:
            seen.add(ln)
            uniq.append(ln)
    return ("【数据字典补充（跨项目沉淀，当前 DDL 未提供）】\n"
            + "\n".join(uniq)
            + "\n以上码值/关联可作为依据，期望值来源标注 from_dictionary。")


def has_entries(db: Session) -> bool:
    return db.scalars(select(DictEntry.id).limit(1)).first() is not None