"""执行、执行记录、报告下载、任务查询路由。"""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from typing import List
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import report, service, tasks
from ..api_common import ExecIn, _guard_project_idle, _require_project, _spawn
from ..db import get_db
from ..executor import ExecutionBlocked
from ..locks import ProjectBusy, project_lock
from ..models import Project, Run, to_dict
from .task_source import platform_dsn

router = APIRouter()
MAX_BATCH_PROJECTS = 20


@router.post("/api/projects/{pid}/execute")
def api_execute(pid: int, body: ExecIn, db: Session = Depends(get_db)):
    p = _require_project(db, pid)
    _guard_project_idle(pid)
    th = tasks.start(pid, "execute")
    tasks.set_current(th)
    try:
        # 同步执行也要拿项目锁：不然生成正在重建产物时执行会读到半截数据
        with project_lock(pid, "execute"):
            out = service.execute_project(
                db, p, dsn=body.dsn, rollback=body.rollback,
                run_setup=body.run_setup, trigger="manual", case_ids=body.case_ids,
                assert_only=body.assert_only,
            )
    except ProjectBusy as e:
        tasks.discard(th)
        raise HTTPException(409, str(e))
    except ExecutionBlocked as e:
        tasks.finish(th, "failed", str(e))
        return JSONResponse(status_code=400, content={
            "ok": False, "blocked": True, "message": str(e),
        })
    except ValueError as e:
        tasks.finish(th, "failed", str(e))
        raise HTTPException(400, str(e))
    except Exception as e:
        tasks.finish(th, "failed", f"{type(e).__name__}: {e}")
        raise
    finally:
        tasks.set_current(None)
    tasks.finish(th, "done",
                 f"执行 {out.get('passed', 0)}/{out.get('total', 0)} 通过")
    out["task_id"] = th.id
    return out


@router.post("/api/projects/{pid}/execute/async", status_code=202)
def api_execute_async(pid: int, body: ExecIn, db: Session = Depends(get_db)):
    """异步执行：202 + task_id。执行仍由 service 完成，任务状态可查。"""
    _require_project(db, pid)

    def work(s: Session, proj):
        out = service.execute_project(
            s, proj, dsn=body.dsn, rollback=body.rollback,
            run_setup=body.run_setup, trigger="manual",
            case_ids=body.case_ids, assert_only=body.assert_only,
        )
        return True, f"执行 {out.get('passed', 0)}/{out.get('total', 0)} 通过"

    tid = _spawn(pid, "async-execute", work, lock_kind="execute")
    return JSONResponse(status_code=202, content={
        "ok": True, "task_id": tid, "status": "running",
        "message": "已在后台开始执行，可用 /api/tasks/{task_id} 查询结果",
    })


@router.post("/api/projects/{pid}/query-verify", status_code=202)
def api_query_verify(pid: int, body: ExecIn, db: Session = Depends(get_db)):
    """查数验证：用全局「任务来源库」跑本项目的断言 SQL（后台任务）。

    与连库执行的区别：目标库固定为任务来源库（平台），不允许临时 DSN，强制回滚，
    只跑断言。结果照常落 Run/报告，trigger=query 可区分。
    查询结果不会改写用例期望值。
    """
    # 查数下线：接口未提供代跑只读 SQL；下方实现休眠保留待接口补充
    raise HTTPException(400, "查数已下线：平台接口未提供代跑只读 SQL，待接口补充后恢复")
    p = _require_project(db, pid)
    dsn, _dialect = platform_dsn(db)

    def work(s: Session, proj):
        out = service.execute_project(
            s, proj, dsn=dsn, rollback=True, run_setup=False,
            trigger="query", case_ids=body.case_ids, assert_only=True,
        )
        return True, f"查数验证 {out.get('passed', 0)}/{out.get('total', 0)} 通过"

    tid = _spawn(pid, "query-verify", work, lock_kind="execute")
    return JSONResponse(status_code=202, content={
        "ok": True, "task_id": tid, "status": "queued",
        "message": "查数验证已进入后台队列，可在「任务」页查看进度",
    })


@router.post("/api/tasks/{tid}/cancel")
def cancel_task(tid: int):
    if not tasks.cancel(tid):
        raise HTTPException(409, "任务不存在或已结束，无法取消")
    return {"ok": True, "task_id": tid, "status": "cancelled"}


@router.get("/api/tasks")
def list_all_tasks(limit: int = 50):
    """全局任务列表：任务页轮询用，跨项目可见。"""
    return tasks.list_all(max(1, min(limit, 200)))


@router.get("/api/tasks/{tid}")
def get_task(tid: int):
    t = tasks.get(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    return t


@router.get("/api/projects/{pid}/tasks")
def list_tasks(pid: int, limit: int = 20, db: Session = Depends(get_db)):
    _require_project(db, pid)
    return tasks.list_for_project(pid, max(1, min(limit, 100)))


@router.get("/api/projects/{pid}/runs")
def list_runs(pid: int, db: Session = Depends(get_db)):
    # 归档项目与不存在同口径：不能通过执行记录接口继续读取已归档项目的运行数据
    _require_project(db, pid)
    runs = db.scalars(
        select(Run).where(Run.project_id == pid).order_by(Run.id.desc()).limit(20)
    ).all()
    return [to_dict(r) for r in runs]


@router.get("/api/runs/{rid}")
def get_run(rid: int, db: Session = Depends(get_db)):
    r = db.get(Run, rid)
    if not r:
        raise HTTPException(404, "执行记录不存在")
    p = db.get(Project, r.project_id)
    if not p or getattr(p, "deleted_at", None) is not None:
        raise HTTPException(404, "执行记录不存在")
    d = to_dict(r)
    d["results"] = [to_dict(x) for x in r.results]
    return d


@router.get("/api/runs/{rid}/report")
def download_report(rid: int, fmt: str = "html", db: Session = Depends(get_db)):
    """下载报告。fmt=html 直接浏览器查看/打印，fmt=xlsx 用于留档与二次筛选。"""
    r = db.get(Run, rid)
    if not r:
        raise HTTPException(404, "执行记录不存在")
    p = db.get(Project, r.project_id)

    path = (r.report_xlsx if fmt == "xlsx" else r.report_html) or ""
    # 文件被手工删掉、或报告格式升级过（列语义修正）时现场重生成：
    # 执行事实与 SQL 快照不变，变的只是呈现列
    stale = (r.report_format or 0) != report.REPORT_FORMAT
    if ((not path or not Path(path).exists()) or stale) and p and r.results:
        html_path, xlsx_path = report.generate(db, p, r, list(r.results))
        r.report_html, r.report_xlsx = html_path, xlsx_path
        db.commit()
        path = xlsx_path if fmt == "xlsx" else html_path

    if not path or not Path(path).exists():
        raise HTTPException(404, "报告文件不存在，请重新执行一次")
    # 报告路径来自 DB；只允许 reports/ 目录内的 html/xlsx，
    # 防止库被拷入异常路径后变成任意文件读取（app.db、Key 文件都在 cwd 下）
    resolved = Path(path).resolve()
    if (not resolved.is_relative_to(report.REPORT_DIR.resolve())
            or resolved.suffix.lower() not in (".html", ".xlsx")):
        raise HTTPException(400, "报告路径不合法，已拒绝下载")
    path = str(resolved)
    fname = f"测试报告_R{rid:06d}.{'xlsx' if fmt == 'xlsx' else 'html'}"
    media = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
             if fmt == "xlsx" else "text/html; charset=utf-8")
    # inline 让 HTML 在浏览器里直接打开，xlsx 走下载
    disposition = "attachment" if fmt == "xlsx" else "inline"
    return FileResponse(path, media_type=media, filename=fname,
                        content_disposition_type=disposition)


# ---------------------------------------------------------------- 批量报告
def _latest_done_run(db: Session, pid: int) -> Run | None:
    return db.scalars(
        select(Run).where(Run.project_id == pid, Run.status == "done",
                          Run.total > 0).order_by(Run.id.desc()).limit(1)
    ).first()


@router.get("/api/reports/batch/candidates")
def batch_candidates(all: int = 0, db: Session = Depends(get_db)):
    """批量候选项目。默认只列有已完成执行的（直接出报告）；
    all=1 列全部非归档项目（批量执行入口：没跑过的也能勾选发起查数验证）。"""
    projects = db.scalars(
        select(Project).where(Project.deleted_at.is_(None))
        .order_by(Project.updated_at.desc())
    ).all()
    out = []
    for p in projects:
        r = _latest_done_run(db, p.id)
        if not r and not all:
            continue
        out.append({
            "id": p.id, "name": p.name,
            "developer": (p.developer or "").strip() or "未注明",
            "source_task_id": p.source_task_id or "",
            "is_rehearsal": bool(p.is_rehearsal),
            "run_id": r.id if r else None,
            "total": r.total if r else 0,
            "passed": r.passed if r else 0,
            "failed": r.failed if r else 0,
            "errored": r.errored if r else 0,
            "is_demo": bool(r.is_demo) if r else False,
            "started_at": r.started_at.strftime("%Y-%m-%d %H:%M") if r and r.started_at else "",
        })
    return out


class BatchIn(BaseModel):
    project_ids: List[int]


@router.post("/api/reports/batch")
def api_batch_report(body: BatchIn, db: Session = Depends(get_db)):
    ids = list(dict.fromkeys(body.project_ids))
    if len(ids) < 2:
        raise HTTPException(400, "批量报告至少选择 2 个项目")
    if len(ids) > MAX_BATCH_PROJECTS:
        raise HTTPException(400, f"单次批量报告最多 {MAX_BATCH_PROJECTS} 个项目")
    entries = []
    for pid in ids:
        p = _require_project(db, pid)
        r = _latest_done_run(db, pid)
        if not r:
            raise HTTPException(
                400, f"项目「{p.name}」没有已完成的执行记录，无法纳入批量报告")
        entries.append((p, r))
    bid, html_path, xlsx_path = report.generate_batch(db, entries)
    return {"ok": True, "batch_id": bid,
            "html": f"/api/reports/batch/{bid}?fmt=html",
            "xlsx": f"/api/reports/batch/{bid}?fmt=xlsx" if xlsx_path else ""}


@router.get("/api/reports/batch/{bid}")
def download_batch_report(bid: str, fmt: str = "html"):
    if not re.fullmatch(r"[0-9a-f]{12}", bid):
        raise HTTPException(400, "批量报告编号不合法")
    ext = "xlsx" if fmt == "xlsx" else "html"
    path = (report.REPORT_DIR / f"batch_{bid}.{ext}").resolve()
    if not path.is_relative_to(report.REPORT_DIR.resolve()) or not path.exists():
        raise HTTPException(404, "批量报告文件不存在")
    media = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
             if ext == "xlsx" else "text/html; charset=utf-8")
    return FileResponse(str(path), media_type=media,
                        filename=f"批量测试报告_{bid}.{ext}",
                        content_disposition_type="attachment" if ext == "xlsx" else "inline")
