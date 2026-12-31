"""项目/生成/导入/交付相关路由。"""
from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from .. import (audit, backfill, deliver, dialect as diat, dicttemplate,
                ingest, knowledge, pipeline, readonly_sql, service)
from .. import ddl as ddlmod
from ..api_common import (CasePatch, DdlIn, PointPatch, ProjectIn, ProjectPatch,
                          ScriptPatch, _guard_evidence, _guard_project_idle,
                          _guard_readonly_export, _llm_host_allowed,
                          _load_project, _parse_and_merge, _project_detail, _public_dict,
                          _check_if_match, _require_project, _run_generation, _spawn, _step_json,
                          llm_host_denied_message)
from ..config import DATA_DIR, secret_box, settings
from ..db import SessionLocal, get_db
from ..models import FunctionPoint, ModelProfile, Project, Run, SqlScript, TestCase, to_dict

router = APIRouter()


@router.post("/api/ingest")
async def api_ingest(file: UploadFile = File(...)):
    """上传需求文档，解析出需求正文与表结构。

    刻意**不直接落库**：解析结果先回给前端预览，由人确认后再填进表单。
    文档格式千奇百怪，自动解析只做到八成，剩下两成靠人补 ——
    直接入库会让人以为"解析对了"，等生成 SQL 报错才发现字段名错了。
    """
    name = Path(file.filename or "").name
    suffix = Path(name).suffix.lower()
    if suffix not in ingest.READABLE_SUFFIXES:
        raise HTTPException(400, f"不支持 {suffix or '该'} 格式，可用："
                            + "、".join(sorted(ingest.READABLE_SUFFIXES)))

    # 先看 size 再读进内存：20MB 的扫描件没必要先吃满内存再判断
    if getattr(file, "size", None) and file.size > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(400, f"文件超过 {settings.max_upload_mb}MB，请拆分后再传")
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "文件是空的")
    if len(raw) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(400, f"文件超过 {settings.max_upload_mb}MB，请拆分后再传")

    # 用随机名落盘，避免原文件名里的路径字符与重名问题
    upload_dir = DATA_DIR / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    tmp = upload_dir / f"{uuid.uuid4().hex}{suffix}"
    tmp.write_bytes(raw)

    try:
        result = ingest.ingest(tmp, filename=name)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass

    if not result.ok:
        return JSONResponse(status_code=400, content={
            "ok": False, "filename": name, "message": "；".join(result.warnings),
        })

    return {
        "ok": True,
        "filename": name,
        "summary": result.summary(),
        "req_text": result.req_text,
        "ddl_text": result.ddl_text,
        "tables": [
            {"name": t.name, "comment": t.comment, "source": t.source,
             "columns": t.columns}
            for t in result.tables
        ],
        "warnings": result.warnings,
        "outline": result.outline,
        "has_existing_ddl": result.has_existing_ddl,
    }


@router.post("/api/ingest/merge")
async def api_ingest_merge(files: List[UploadFile] = File(...)):
    """只解析合并、不建项目 —— 想先看一眼再决定的时候用。"""
    return await _parse_and_merge(files)


@router.post("/api/ingest/project")
async def api_ingest_project(
    files: List[UploadFile] = File(...),
    name: str = Form(""),
    dialect: str = Form("oracle"),
    is_rehearsal: bool = Form(False),
    db: Session = Depends(get_db),
):
    """导入文档直接建项目：解析 → 合并 → 建项目。

    这是主路径。用户手里就是几个文件，没必要先看解析结果、再填表单、
    再点一次生成 —— 那些中间步骤对确认没有帮助，只是把自动流程拆成手动的。

    刻意**只建项目、不生成**：生成可能要调模型跑几十秒，塞进同一个请求里
    前端就只能干等一个转圈。拆开后可以先显示"已建项目"，再显示"正在生成"。
    """
    merged = await _parse_and_merge(files)

    pname = (name or "").strip()
    if not pname:
        base = Path(merged.get("first_filename") or "").stem[:40]
        n = len(merged.get("files") or [])
        pname = f"{base} 等 {n} 份" if n > 1 else (base or "未命名需求")

    tables = ddlmod.parse_ddl(merged["ddl_text"])
    default_model = db.scalars(
        select(ModelProfile).where(ModelProfile.is_default.is_(True))
    ).first()

    p = Project(
        name=pname,
        dialect=dialect if dialect in diat.DIALECTS else "oracle",
        req_text=merged["req_text"],
        ddl_text=merged["ddl_text"],
        readonly_mode=True,
        is_rehearsal=is_rehearsal,
        model_profile_id=default_model.id if default_model else None,
        ddl_parsed={"summary": ddlmod.summarize(tables), "table_count": len(tables)},
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    knowledge.absorb_ddl(db, tables, p.id, pname)
    db.commit()

    return {
        "ok": True,
        "project_id": p.id,
        "name": pname,
        "summary": merged["summary"],
        "table_count": len(tables),
        "files": merged["files"],
        "conflicts": merged["conflicts"],
        "warnings": merged["warnings"],
        "model_name": default_model.name if default_model else "",
    }


@router.post("/api/ddl/parse")
def parse_ddl(body: DdlIn):
    tables = ddlmod.parse_ddl(body.ddl_text or "")
    return {
        "summary": ddlmod.summarize(tables),
        "tables": [
            {
                "full_name": t.full_name,
                "name": t.name,
                "schema": t.schema,
                "comment": t.comment,
                "primary_key": t.primary_key,
                "partitioned_by": t.partitioned_by,
                "columns": [
                    {"name": c.name, "type": c.type_raw, "kind": c.kind,
                     "nullable": c.nullable, "is_pk": c.is_pk, "comment": c.comment}
                    for c in t.columns
                ],
            }
            for t in tables
        ],
    }


@router.get("/api/projects")
def list_projects(db: Session = Depends(get_db), status: str = ""):
    """项目列表，默认按 updated_at 倒序（卡片上展示的时间）。

    status 筛选「平台测试状态」快照：
    空=全部；__manual__=手工项目（无来源任务）；__unset__=有来源任务
    但状态未记录（老数据）；其余值按 source_status 精确匹配。
    """
    q = (select(Project)
         .options(selectinload(Project.points).selectinload(FunctionPoint.cases))
         .where(Project.deleted_at.is_(None)))
    if status == "__manual__":
        # 老数据 source_task_id 可能是 NULL（列后加的），与空串同义：无来源任务
        q = q.where(or_(Project.source_task_id == "",
                        Project.source_task_id.is_(None)))
    elif status == "__unset__":
        q = q.where(Project.source_task_id.is_not(None),
                    Project.source_task_id != "", Project.source_status == "")
    elif status:
        q = q.where(Project.source_status == status)
    rows = db.scalars(q.order_by(Project.updated_at.desc())).all()
    out = []
    for p in rows:
        d = _public_dict(p, drop=("ddl_text", "req_text", "ddl_parsed", "deleted_at"))
        d["point_count"] = len(p.points)
        d["case_count"] = sum(len(x.cases) for x in p.points)
        # 侧栏需求分组要显示「x/y 已测」：带上最近一次执行摘要与是否有已完成执行
        r = db.scalars(select(Run).where(Run.project_id == p.id)
                       .order_by(Run.id.desc()).limit(1)).first()
        d["last_run"] = {
            "id": r.id, "status": r.status, "passed": r.passed,
            "failed": r.failed, "total": r.total, "errored": r.errored,
            "skipped": r.skipped, "trigger": r.trigger, "is_demo": r.is_demo,
        } if r else None
        d["has_done_run"] = db.scalar(
            select(Run.id).where(Run.project_id == p.id, Run.status == "done",
                                 Run.total > 0).limit(1)) is not None
        out.append(d)
    return out


@router.get("/api/projects/status-options")
def project_status_options(db: Session = Depends(get_db)):
    """平台测试状态筛选的可选值：从现存数据聚合，不硬编码枚举。

    statuses=出现过的平台状态；has_manual=存在手工项目；
    has_unset=存在有来源任务但状态未记录的老项目。
    路由必须先于 /api/projects/{pid} 声明，否则被当成 pid。
    """
    rows = db.execute(
        select(Project.source_task_id, Project.source_status)
        .where(Project.deleted_at.is_(None))).all()
    return {
        "statuses": sorted({s for _, s in rows if s}),
        "has_manual": any(not tid for tid, _ in rows),
        "has_unset": any(bool(tid) and not s for tid, s in rows),
    }


@router.post("/api/projects")
def create_project(body: ProjectIn, db: Session = Depends(get_db)):
    tables = ddlmod.parse_ddl(body.ddl_text or "")

    # 项目自带的模型地址同样受模型白名单约束，不能借建项目把任意地址存进库
    if (body.llm_base_url or "").strip() and not _llm_host_allowed(body.llm_base_url):
        raise HTTPException(400, llm_host_denied_message())
    # 非法方言直接拒绝，不再静默回退 ansi（与 ProjectIn 默认 oracle 不一致，容易生成错语法）
    if body.dialect not in diat.DIALECTS:
        raise HTTPException(400, f"不支持的方言：{body.dialect}")

    # 新建项目默认继承"默认模型"：模型配一次就该各项目共用，
    # 不该每建一个分析就重填一遍地址和 Key
    default_model = db.scalars(
        select(ModelProfile).where(ModelProfile.is_default.is_(True))
    ).first()

    p = Project(
        name=body.name.strip() or "未命名需求",
        dialect=body.dialect,
        is_rehearsal=body.is_rehearsal,
        req_text=body.req_text,
        ddl_text=body.ddl_text,
        rule_notes=body.rule_notes,
        model_profile_id=default_model.id if default_model else None,
        llm_mode=body.llm_mode or "mock",
        llm_base_url=(body.llm_base_url or "").strip(),
        llm_model=(body.llm_model or "").strip(),
        llm_api_key_enc=secret_box.encrypt(body.llm_api_key or ""),
        default_tol_type=body.default_tol_type,
        default_tol_value=body.default_tol_value,
        ddl_parsed={"summary": ddlmod.summarize(tables), "table_count": len(tables)},
    )
    db.add(p)
    db.commit()
    knowledge.absorb_ddl(db, tables, p.id, p.name)
    db.commit()
    return _project_detail(db, p.id)


@router.get("/api/projects/{pid}")
def get_project(pid: int, db: Session = Depends(get_db)):
    return _project_detail(db, pid)


@router.patch("/api/projects/{pid}")
def patch_project(pid: int, body: ProjectPatch,
                  if_match: Optional[str] = Header(None, alias="If-Match"),
                  db: Session = Depends(get_db)):
    p = _require_project(db, pid)
    _check_if_match(p, if_match)
    data = body.model_dump(exclude_none=True)
    if "ddl_text" in data:
        tables = ddlmod.parse_ddl(data["ddl_text"] or "")
        p.ddl_parsed = {"summary": ddlmod.summarize(tables), "table_count": len(tables)}
    if "dialect" in data and data["dialect"] not in diat.DIALECTS:
        raise HTTPException(400, f"不支持的方言：{data['dialect']}")
    # 项目级模型地址同样受白名单约束；校验的是这次 PATCH 之后的最终生效地址
    final_url = (data.get("llm_base_url", p.llm_base_url) or "").strip()
    if final_url and not _llm_host_allowed(final_url):
        raise HTTPException(400, llm_host_denied_message())
    # Key 单独处理：入参是明文，落库前加密；不传该字段则保持原值不动
    api_key = data.pop("llm_api_key", None)
    for k, v in data.items():
        setattr(p, k, v)
    if api_key is not None:
        p.llm_api_key_enc = secret_box.encrypt(api_key.strip())
    # 沉淀放在字段落定之后：同一次 PATCH 把项目标成演练时，假 DDL 不该进字典
    if "ddl_text" in data:
        knowledge.absorb_ddl(db, tables, p.id, p.name)
    db.commit()
    return _project_detail(db, pid)


@router.delete("/api/projects/{pid}")
def delete_project(pid: int, db: Session = Depends(get_db)):
    """软删除：项目从列表消失，但功能点/用例/执行记录保留，验收留痕不丢。"""
    p = _require_project(db, pid)
    p.deleted_at = datetime.now()
    p.status = "deleted"
    db.commit()
    return {"ok": True, "message": "已归档；执行记录与报告仍保留，可在库中追溯"}


@router.post("/api/projects/{pid}/points")
def api_points(pid: int, db: Session = Depends(get_db)):
    p = _require_project(db, pid)
    return _run_generation(pid, "points", db, lambda: pipeline.extract_points(db, p))


@router.post("/api/projects/{pid}/cases")
def api_cases(pid: int, db: Session = Depends(get_db)):
    p = _require_project(db, pid)
    return _run_generation(pid, "cases", db, lambda: pipeline.gen_cases(db, p))


@router.post("/api/projects/{pid}/sql")
def api_sql(pid: int, db: Session = Depends(get_db)):
    p = _require_project(db, pid)
    return _run_generation(pid, "sql", db, lambda: pipeline.gen_sql(db, p))


@router.post("/api/projects/{pid}/pipeline")
def api_pipeline(pid: int, stage: str = "all", db: Session = Depends(get_db)):
    """一键生成。stage 可分段执行，前端据此显示真实进度。

    stage=points / cases / sql，默认 all 保持原行为（CLI、自动化调用不受影响）。
    """
    p = _require_project(db, pid)

    def run():
        if stage == "all":
            return pipeline.run_pipeline(db, p)
        fn = {
            "points": pipeline.extract_points,
            "cases": pipeline.gen_cases,
            "sql": pipeline.gen_sql,
        }.get(stage)
        if fn is None:
            raise HTTPException(400, f"未知阶段：{stage}")
        r = fn(db, p)
        # 分段调用时没人会把状态收尾成 done，得在最后一段补上
        if stage == "sql" and r.ok:
            p.status = "needs_review" if r.integrity_errors else "done"
            db.flush()
        return r

    return _run_generation(pid, "pipeline" if stage == "all" else stage, db, run)


@router.patch("/api/points/{fid}")
def patch_point(fid: int, body: PointPatch,
                if_match: Optional[str] = Header(None, alias="If-Match"),
                db: Session = Depends(get_db)):
    fp = db.get(FunctionPoint, fid)
    if not fp:
        raise HTTPException(404, "功能点不存在")
    _guard_project_idle(fp.project_id)
    _check_if_match(fp, if_match)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(fp, k, v)
    db.commit()
    return to_dict(fp)


@router.delete("/api/points/{fid}")
def delete_point(fid: int, db: Session = Depends(get_db)):
    fp = db.get(FunctionPoint, fid)
    if not fp:
        raise HTTPException(404, "功能点不存在")
    _guard_project_idle(fp.project_id)
    db.delete(fp)
    db.commit()
    return {"ok": True}


@router.patch("/api/cases/{cid}")
def patch_case(cid: int, body: CasePatch,
               if_match: Optional[str] = Header(None, alias="If-Match"),
               db: Session = Depends(get_db)):
    tc = db.get(TestCase, cid)
    if not tc:
        raise HTTPException(404, "用例不存在")
    _guard_project_idle(tc.project_id)
    _check_if_match(tc, if_match)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(tc, k, v)
    db.commit()
    return to_dict(tc)


@router.delete("/api/cases/{cid}")
def delete_case(cid: int, db: Session = Depends(get_db)):
    tc = db.get(TestCase, cid)
    if not tc:
        raise HTTPException(404, "用例不存在")
    _guard_project_idle(tc.project_id)
    db.delete(tc)
    db.commit()
    return {"ok": True}


@router.patch("/api/scripts/{sid}")
def patch_script(sid: int, body: ScriptPatch, db: Session = Depends(get_db)):
    sc = db.get(SqlScript, sid)
    if not sc:
        raise HTTPException(404, "脚本不存在")
    _guard_project_idle(sc.project_id)
    data = body.model_dump(exclude_none=True)
    p = db.get(Project, sc.project_id)
    # 手改也要守只读承诺：界面上改出 UPDATE 再导出，等于绕过了生成链路的两道闸
    if p and getattr(p, "readonly_mode", True) is not False:
        for fld in readonly_sql.SCRIPT_FIELDS:
            if fld not in data:
                continue
            hits = readonly_sql.find_forbidden(data[fld] or "", p.dialect)
            if hits:
                raise HTTPException(
                    400,
                    f"只读模式的脚本只允许查询语句，{fld} 含非查询关键字："
                    f"{'、'.join(hits)}。如需造数请先关闭项目的只读模式。",
                )
    for k, v in data.items():
        setattr(sc, k, v)
    # 手改过就重新体检，别让旧的 lint 结果误导人
    sc.lint_warnings = diat.lint(
        "\n".join([sc.setup_sql or "", sc.act_sql or "",
                   sc.assert_sql or "", sc.teardown_sql or ""]), sc.dialect
    )
    sc.validated = not sc.lint_warnings
    db.commit()
    return to_dict(sc)


@router.get("/api/projects/{pid}/audit")
def api_audit(pid: int, db: Session = Depends(get_db)):
    """可追溯性审计：逐项核对功能点、用例、SQL 的依据是否真实存在。

    单独做成接口而不是塞进项目详情，是因为它要遍历全部产出（含 SQL 标识符解析），
    打开项目时不该背这个开销；前端按需调用。
    """
    p = _load_project(db, pid)
    if not p or getattr(p, "deleted_at", None) is not None:
        raise HTTPException(404, "项目不存在或已归档")
    r = audit.audit_project(p, db=db)
    return {
        "ok": True,
        "summary": r.summary(),
        "evidence_ratio": round(r.evidence_ratio, 3),
        "checked": {"points": r.checked_points, "cases": r.checked_cases,
                    "sql": r.checked_sql},
        "errors": [f.as_dict() for f in r.errors],
        "warnings": [f.as_dict() for f in r.warns],
        "coverage": r.coverage,
    }


@router.get("/api/dict-template")
def api_dict_template(tables: str = ""):
    """空白数据字典模板，用来向 DBA / 需求方索要。

    tables 传逗号分隔的表名，会在模板里生成待补充的占位行 ——
    对方只需要照着示例往右填两列，不用自己敲表名和字段名。
    """
    extra = [t.strip().upper() for t in tables.split(",") if t.strip()]
    out_dir = DATA_DIR / "templates"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"数据字典填写模板_{datetime.now():%Y%m%d}.xlsx"
    dicttemplate.build(path, extra)
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="数据字典填写模板.xlsx",
        content_disposition_type="attachment",
    )


@router.get("/api/projects/{pid}/dict-template")
def api_project_dict_template(pid: int, db: Session = Depends(get_db)):
    """按当前项目已解析的表结构预填字段，值域/关联留空待补。

    比发空白模板实用：字段名不用重新敲，对方只补两列。
    敲错一个字母，后面生成的 SQL 就全错，还不报错。
    """
    p = _require_project(db, pid)
    out_dir = DATA_DIR / "templates"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"数据字典_{p.id}_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    dicttemplate.build_from_project(path, p.ddl_text or "")
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=f"{p.name[:24]}_数据字典待补.xlsx",
        content_disposition_type="attachment",
    )


@router.get("/api/projects/{pid}/deliver")
def api_deliver(pid: int, db: Session = Depends(get_db)):
    """生成「外网生成、内网执行」的交付包（zip）。

    外网连不到内网库时，这是主路径：包里带了执行说明、断言脚本、用例清单和回填模板，
    内网同事拿到就能照着跑、照着判、把结果传回来。
    """
    p = _require_project(db, pid)
    _guard_evidence(p, db)
    if not any(c.script for fp in p.points for c in fp.cases):
        raise HTTPException(400, "还没有 SQL，请先生成")

    try:
        path, stats = deliver.build_package(db, p)
    except ValueError as e:
        raise HTTPException(400, str(e))
    stamp = datetime.now().strftime("%Y%m%d")
    fname = f"{p.name[:30]}_交付包_{stamp}.zip"
    return FileResponse(path, media_type="application/zip", filename=fname,
                        content_disposition_type="attachment")


@router.post("/api/projects/{pid}/backfill")
async def api_backfill(pid: int, file: UploadFile = File(...), db: Session = Depends(get_db)):
    """上传内网执行完的回填 CSV，还原执行记录并生成报告。"""
    p = _require_project(db, pid)

    name = Path(file.filename or "").name
    if not name.lower().endswith((".csv", ".txt")):
        raise HTTPException(400, "请上传回填模板填好的 CSV 文件")

    if getattr(file, "size", None) and file.size > 5 * 1024 * 1024:
        raise HTTPException(400, "文件过大（回填 CSV 一般只有几十 KB）")
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "文件是空的")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(400, "文件过大（回填 CSV 一般只有几十 KB）")

    upload_dir = DATA_DIR / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    tmp = upload_dir / f"{uuid.uuid4().hex}.csv"
    tmp.write_bytes(raw)
    try:
        return backfill.backfill(db, p, tmp, original_name=name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


@router.post("/api/projects/{pid}/generate/async", status_code=202)
def api_generate_async(pid: int, stage: str = "all", db: Session = Depends(get_db)):
    """异步生成：返回 202 + task_id，进度/结果用 GET /api/tasks/{tid} 查询。

    同步接口保持默认（前端与 CLI 不用改）；异步入口给"关掉页面也要跑完"的场景，
    以及后续改成任务队列时复用同一套记录。
    """
    _require_project(db, pid)
    if stage not in ("all", "points", "cases", "sql"):
        raise HTTPException(400, f"未知阶段：{stage}")

    def work(s: Session, proj: Project):
        if stage == "all":
            r = pipeline.run_pipeline(s, proj, commit_stages=True)
        else:
            fn = {"points": pipeline.extract_points,
                  "cases": pipeline.gen_cases,
                  "sql": pipeline.gen_sql}[stage]
            r = fn(s, proj)
            if stage == "sql" and r.ok:
                proj.status = "needs_review" if r.integrity_errors else "done"
                s.flush()
        return r.ok, r.message

    # 生成完成后的自动执行接力下沉到后端：以前靠前端轮询到完成再 POST execute，
    # 关掉页面接力就断了。现在生成任务成功（锁已释放）后由后端直接发起，
    # 仅当项目配了目标库才接力 —— 没配库时自动跑等于偷偷用演示库，不能做。
    def relay_execute(pid: int):
        s = SessionLocal()
        try:
            proj = s.get(Project, pid)
            if not proj:
                return
            conn = proj.db_conn if isinstance(proj.db_conn, dict) else {}
            if not (conn.get("host") or "").strip():
                return

            def ework(es: Session, ep: Project):
                out = service.execute_project(
                    es, ep, dsn="", rollback=True, run_setup=True, trigger="manual")
                return True, f"执行 {out.get('passed', 0)}/{out.get('total', 0)} 通过"

            _spawn(pid, "async-execute", ework, lock_kind="execute")
        finally:
            s.close()

    tid = _spawn(pid, f"async-{stage}", work,
                 on_success=relay_execute if stage == "all" else None)
    return JSONResponse(status_code=202, content={
        "ok": True, "task_id": tid, "status": "running",
        "message": "已在后台开始生成，可用 /api/tasks/{task_id} 查询进度",
    })


@router.get("/api/projects/{pid}/export/sql", response_class=PlainTextResponse)
def export_sql(pid: int, db: Session = Depends(get_db)):
    p = _require_project(db, pid)
    _guard_evidence(p, db)
    _guard_readonly_export(p)
    # 与交付包里的 02_assertions.sql 用同一个渲染器，避免"页面导出和交付包不一致"
    return deliver._assertions_sql(p)


@router.get("/api/projects/{pid}/export/md", response_class=PlainTextResponse)
def export_md(pid: int, db: Session = Depends(get_db)):
    p = _require_project(db, pid)
    _guard_evidence(p, db)
    _guard_readonly_export(p)
    return deliver.build_markdown(p)
