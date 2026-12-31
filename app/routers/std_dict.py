"""全局标准数据字典（字段 + 代码表）导入与检索路由。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from sqlalchemy.orm import Session

from .. import std_dict
from ..config import settings
from ..db import get_db

router = APIRouter()

#: 与全局上传上限分开可配（DG_STD_DICT_MAX_MB），默认 50MB：报送表通常大于需求文档
_MAX_IMPORT_BYTES = settings.std_dict_max_mb * 1024 * 1024


def import_std_dict_bytes(db: Session, raw: bytes, filename: str = "") -> dict:
    if not raw:
        raise HTTPException(400, "上传文件为空")
    if len(raw) > _MAX_IMPORT_BYTES:
        raise HTTPException(400, f"文件超过上限（最大 {_MAX_IMPORT_BYTES // (1024 * 1024)} MB）")
    try:
        res = std_dict.import_xlsx(db, raw, filename=filename)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.commit()
    return {"ok": True, **res}


@router.get("/api/std-dict/summary")
def get_summary(db: Session = Depends(get_db)):
    return std_dict.stats(db)


@router.get("/api/std-dict/fields")
def list_fields(
    q: str = "",
    code_only: int = 0,
    limit: int = Query(80, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    return std_dict.search_fields(db, q=q, code_only=bool(code_only), limit=limit, offset=offset)


@router.get("/api/std-dict/codes")
def list_codes(category: str = Query(..., min_length=1), db: Session = Depends(get_db)):
    return {"category": category, "items": std_dict.get_category_codes(db, category)}


@router.post("/api/std-dict/import")
async def import_std_dict(file: UploadFile = File(...), db: Session = Depends(get_db)):
    fname = (file.filename or "").strip()
    if not fname.lower().endswith(".xlsx"):
        raise HTTPException(400, "只支持 .xlsx 格式的标准数据字典报送工作簿")
    raw = await file.read(_MAX_IMPORT_BYTES + 1)
    if len(raw) > _MAX_IMPORT_BYTES:
        raise HTTPException(400, f"文件超过上限（最大 {_MAX_IMPORT_BYTES // (1024 * 1024)} MB）")
    return import_std_dict_bytes(db, raw, fname)


@router.delete("/api/std-dict")
def clear_std_dict(db: Session = Depends(get_db)):
    out = std_dict.clear_all(db)
    db.commit()
    return {"ok": True, **out}
