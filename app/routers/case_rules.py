"""内置用例规则库路由：查看、编辑、启停、删除、xlsx 导入。"""
from __future__ import annotations

import io
import itertools
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import case_rules
from ..config import settings
from ..db import get_db
from ..models import CaseRule, to_dict

router = APIRouter()

_LAYER_ERR = "层级只能是 " + "/".join(case_rules.LAYER_LABELS)


class CaseRuleIn(BaseModel):
    layer: str = "fdm"
    checkpoint: Optional[str] = None    # 修改时不传(None)=不修改，兼容只认识旧 8 字段的调用方
    name: str = ""
    field_cn: str = ""
    field_en: str = ""
    intent: str = ""
    description: str = ""
    expected: str = ""
    sql_template: str = ""
    rule_desc: Optional[str] = None
    prompt: Optional[str] = None
    enabled: bool = True


def _rule_dict(r: CaseRule) -> dict:
    d = to_dict(r)
    d["layer_label"] = case_rules.LAYER_LABELS.get(r.layer, r.layer)
    d["group_label"] = (case_rules.GROUPS.get(r.group_key, ("",))[0]
                        if r.group_key else "人工核查指导")
    return d


@router.get("/api/case-rules")
def list_rules(layer: str = "", q: str = "", db: Session = Depends(get_db)):
    rows = db.scalars(select(CaseRule).order_by(CaseRule.id)).all()
    order = {k: i for i, k in enumerate(case_rules.LAYER_LABELS)}
    rows = sorted(rows, key=lambda r: (order.get(r.layer, len(order)), r.id))
    out = []
    kw = (q or "").strip().lower()
    for r in rows:
        if layer and r.layer != layer:
            continue
        if kw and kw not in " ".join(
                [r.checkpoint, r.name, r.field_cn, r.field_en, r.intent,
                 r.description, r.expected, r.rule_desc, r.prompt]).lower():
            continue
        out.append(_rule_dict(r))
    return {"rules": out, "layers": case_rules.LAYER_LABELS,
            "total": len(rows), "enabled": sum(1 for r in rows if r.enabled)}


@router.post("/api/case-rules")
def create_rule(body: CaseRuleIn, db: Session = Depends(get_db)):
    if not (body.intent or "").strip():
        raise HTTPException(400, "测试意图不能为空")
    if body.layer not in case_rules.LAYER_LABELS:
        raise HTTPException(400, _LAYER_ERR)
    r = CaseRule(layer=body.layer, checkpoint=(body.checkpoint or "").strip(),
                 name=body.name.strip(),
                 field_cn=body.field_cn.strip(), field_en=body.field_en.strip(),
                 intent=body.intent.strip(), description=body.description,
                 expected=body.expected, sql_template=body.sql_template,
                 rule_desc=body.rule_desc or "", prompt=body.prompt or "",
                 enabled=body.enabled, builtin=False, source="手工新增")
    case_rules.apply_group(r)
    db.add(r)
    db.commit()
    return _rule_dict(r)


@router.put("/api/case-rules/{rid}")
def update_rule(rid: int, body: CaseRuleIn, db: Session = Depends(get_db)):
    r = db.get(CaseRule, rid)
    if not r:
        raise HTTPException(404, "规则不存在")
    if body.layer not in case_rules.LAYER_LABELS:
        raise HTTPException(400, _LAYER_ERR)
    r.layer = body.layer
    r.name = body.name.strip()
    r.field_cn = body.field_cn.strip()
    r.field_en = body.field_en.strip()
    r.intent = body.intent.strip()
    r.description = body.description
    r.expected = body.expected
    r.sql_template = body.sql_template
    if body.checkpoint is not None:
        r.checkpoint = body.checkpoint.strip()
    if body.rule_desc is not None:
        r.rule_desc = body.rule_desc
    if body.prompt is not None:
        r.prompt = body.prompt
    r.enabled = body.enabled
    case_rules.apply_group(r)
    db.commit()
    return _rule_dict(r)


@router.delete("/api/case-rules/{rid}")
def delete_rule(rid: int, db: Session = Depends(get_db)):
    r = db.get(CaseRule, rid)
    if not r:
        raise HTTPException(404, "规则不存在")
    db.delete(r)
    db.commit()
    return {"ok": True, "message": f"已删除规则「{r.intent}」"}


_SHEET_LAYER = [("模型", "fdm"), ("集市", "adm"), ("指标", "idm"),
                ("接口", "sil"), ("标准", "sdm"),
                ("新老", "migration"), ("迁移", "migration")]

#: 单次导入的行数上限。xlsx 是 zip 炸弹的高发载体：几十 KB 的文件能解出千万行，
#: 全量 list() 会先把内存吃光。流式迭代 + 硬上限，超了直接拒绝。
_MAX_IMPORT_ROWS = 20000


def _sheet_layer(sheet_name: str, first_cell: str) -> str:
    for kw, layer in _SHEET_LAYER:
        if kw in (sheet_name or ""):
            return layer
    b = (first_cell or "").strip().upper()
    for layer, pref in (("fdm", "FDM_"), ("adm", "ADM_"), ("idm", "IDM_"),
                        ("sil", "SIL_"), ("sdm", "SDM_")):
        if b.startswith(pref):
            return layer
    return "fdm"


@router.post("/api/case-rules/import")
async def import_rules(file: UploadFile, db: Session = Depends(get_db)):
    """导入测试案例 xlsx。列顺序与团队模板一致：
    名称/测试字段中文名/测试字段英文名/测试意图/测试描述/预期结果/测试sql。
    完全相同的规则（层+名称+字段+意图+预期+SQL）跳过，不重复入库。
    """
    raw = await file.read()
    if len(raw) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"文件超过 {settings.max_upload_mb}MB 上限")
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as e:
        raise HTTPException(400, f"无法读取 xlsx：{e}")

    existing = {(r.layer, r.name, r.field_en, r.intent, r.expected, r.sql_template)
                for r in db.scalars(select(CaseRule)).all()}
    added = skipped = seen = 0
    for ws in wb.worksheets:
        it = ws.iter_rows(values_only=True)
        # 只取前两行判层，其余流式消费，不整表载入内存
        head = list(itertools.islice(it, 2))
        if not head:
            continue
        layer = _sheet_layer(ws.title, str(head[1][0] if len(head) > 1 else head[0][0] or ""))
        for row in itertools.chain(head, it):
            seen += 1
            if seen > _MAX_IMPORT_ROWS:
                wb.close()
                raise HTTPException(413, f"规则文件超过 {_MAX_IMPORT_ROWS} 行上限，请拆分后导入")
            cells = [str(c).strip() if c is not None else "" for c in (list(row) + [""] * 7)[:7]]
            name, cn, en, intent, desc, exp, sql = cells
            if not intent or intent == "测试意图":
                continue
            key = (layer, name, en, intent, exp, sql)
            if key in existing:
                skipped += 1
                continue
            existing.add(key)
            r = CaseRule(layer=layer, name=name, field_cn=cn, field_en=en,
                         intent=intent, description=desc, expected=exp,
                         sql_template=sql, builtin=False,
                         source=f"导入：{file.filename or '未命名.xlsx'}")
            case_rules.apply_group(r)
            db.add(r)
            added += 1
    wb.close()
    db.commit()
    return {"ok": True, "added": added, "skipped": skipped,
            "message": f"导入 {added} 条规则，跳过 {skipped} 条重复"}