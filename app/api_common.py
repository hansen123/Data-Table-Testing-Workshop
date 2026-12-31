"""API 共享层：请求模型、项目读取、任务包装、安全门。

从 main.py 抽出来的目的：路由模块只负责 HTTP 形状，这些跨路由的领域动作
（读项目、证据门、只读门、任务包装、上传合并）集中在一处，避免每个 router 复制。
"""
from __future__ import annotations

import logging
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlsplit

from fastapi import HTTPException, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from . import audit, dbconn, ingest, readonly_sql, tasks
from .config import (DATA_DIR, llm_host_allowed, llm_host_denied_message,
                     secret_box, settings)
from .db import SessionLocal
from .locks import (PROJECT_BUSY_MSG, ProjectBusy, is_locked,
                    project_lock)
from .models import FunctionPoint, ModelProfile, Project, TestCase, to_dict

class ProjectIn(BaseModel):
    name: str = Field(default="未命名需求")
    dialect: str = "oracle"
    is_rehearsal: bool = False
    req_text: str = ""
    ddl_text: str = ""
    rule_notes: str = ""
    llm_mode: str = "mock"
    llm_base_url: str = ""
    llm_model: str = ""
    llm_api_key: str = ""          # 明文提交，落库前加密
    default_tol_type: str = "rel"
    default_tol_value: float = 0.001

class DbConnIn(BaseModel):
    type: str = "oracle"
    host: str = ""
    port: Optional[int] = None
    dbname: str = ""
    user: str = ""
    password: Optional[str] = None    # 不传 = 不修改；传空串 = 清除

class ProjectPatch(BaseModel):
    name: Optional[str] = None
    dialect: Optional[str] = None
    is_rehearsal: Optional[bool] = None
    readonly_mode: Optional[bool] = None
    req_text: Optional[str] = None
    ddl_text: Optional[str] = None
    rule_notes: Optional[str] = None
    llm_mode: Optional[str] = None
    model_profile_id: Optional[int] = None
    llm_base_url: Optional[str] = None
    llm_model: Optional[str] = None
    llm_api_key: Optional[str] = None   # 传空串表示清除，不传表示不改
    default_tol_type: Optional[str] = None
    default_tol_value: Optional[float] = None

class PointPatch(BaseModel):
    name: Optional[str] = None
    module: Optional[str] = None
    dtu_type: Optional[str] = None
    logic_summary: Optional[str] = None
    target_table: Optional[str] = None
    priority: Optional[str] = None

class CasePatch(BaseModel):
    title: Optional[str] = None
    tolerance_type: Optional[str] = None
    tolerance_value: Optional[float] = None
    dimension: Optional[str] = None
    assertion_kind: Optional[str] = None
    precondition: Optional[str] = None
    test_data_desc: Optional[str] = None
    expected_desc: Optional[str] = None
    expected_value: Optional[str] = None
    priority: Optional[str] = None

class ScriptPatch(BaseModel):
    setup_sql: Optional[str] = None
    act_sql: Optional[str] = None
    assert_sql: Optional[str] = None
    teardown_sql: Optional[str] = None
    notes: Optional[str] = None
    expected_value: Optional[str] = None

class LlmTestIn(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key: str = ""      # 留空则用已保存的 Key

class ModelIn(BaseModel):
    name: str = ""
    mode: str = "openai_compat"
    base_url: str = ""
    model: str = ""
    api_key: str = ""          # 新建时填明文；修改时留空=不改，传 "-"=清除
    note: str = ""
    is_default: bool = False

class DdlIn(BaseModel):
    ddl_text: str

class ExecIn(BaseModel):
    dsn: str = ""
    case_ids: Optional[List[int]] = None
    rollback: bool = True
    run_setup: bool = True
    assert_only: bool = False

class QueryIn(BaseModel):
    sql: str = ""
    limit: int = 0    # 0 = 用服务端默认上限（DG_QUERY_MAX_ROWS）

class PullTaskIn(BaseModel):
    task_id: str
    # 模拟假表演练时置 True：其 DDL 不沉淀进全局字典（防口径污染）
    is_rehearsal: bool = False
    # 同任务已有未删除项目时默认 409；页面收到后直接打开最新项目，
    # 置 True 仅供 CLI 等显式调用方再建一份
    allow_duplicate: bool = False

def _llm_host_allowed(url: str) -> bool:
    """模型地址的主机白名单。

    与数据库的 allowed_hosts 完全分开：模型是出站 API，数据库是数据面连接，
    两个授权域的边界不同，不能共用一份名单 —— 为接通模型而放开数据库边界是常见事故源。
    本机始终放行；其余主机必须出现在 DG_LLM_ALLOWED_HOSTS 里。
    """
    return llm_host_allowed(url)

def _probe_credentials(saved_url: str, body_url: str, body_key: str,
                       saved_key: str) -> tuple[str, str]:
    """决定这次试连用什么 Key，返回 (key, 错误信息)。

    规则：请求里显式给了 Key 就用它；没给 Key 却换了地址 —— 拒绝。
    否则任何本机进程/网页都能让服务端把已保存的 Key 发到任意地址。
    """
    body_key = (body_key or "").strip()
    if body_key:
        return body_key, ""
    body_url = (body_url or "").strip()
    if body_url and body_url.rstrip("/") != (saved_url or "").strip().rstrip("/"):
        return "", ("更换模型地址时必须同时提供 API Key："
                    "已保存的 Key 只能发往原来配置的地址")
    return saved_key or "", ""

def _model_dict(m: ModelProfile) -> dict:
    return {
        "id": m.id,
        "name": m.name,
        "mode": m.mode,
        "base_url": m.base_url,
        "model": m.model,
        "note": m.note,
        "is_default": bool(m.is_default),
        "api_key_set": bool(m.api_key_enc),
        # 密文永不出接口，只给脱敏尾巴
        "api_key_masked": secret_box.mask(m.api_key_enc or ""),
    }

def _set_default(db: Session, mid: int) -> None:
    for x in db.scalars(select(ModelProfile)).all():
        x.is_default = (x.id == mid)

async def _parse_and_merge(files: list[UploadFile]) -> dict:
    """读取并解析多份文档，合并规则交给 ingest.merge_parsed（纯逻辑）。"""
    if not files:
        raise HTTPException(400, "没有收到文件")
    if len(files) > settings.max_upload_files:
        raise HTTPException(400, f"单次最多上传 {settings.max_upload_files} 个文件")

    upload_dir = DATA_DIR / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    parsed: list[tuple[str, object]] = []
    total_bytes = 0
    total_limit = settings.max_upload_total_mb * 1024 * 1024
    for f in files:
        name = Path(f.filename or "").name
        suffix = Path(name).suffix.lower()
        if suffix not in ingest.READABLE_SUFFIXES:
            raise HTTPException(400, f"{name}：不支持 {suffix or '该'} 格式")
        if getattr(f, "size", None) and f.size > settings.max_upload_mb * 1024 * 1024:
            raise HTTPException(400, f"{name}：超过 {settings.max_upload_mb}MB")
        raw = await f.read()
        if not raw:
            raise HTTPException(400, f"{name}：文件是空的")
        if len(raw) > settings.max_upload_mb * 1024 * 1024:
            raise HTTPException(400, f"{name}：超过 {settings.max_upload_mb}MB")
        total_bytes += len(raw)
        if total_bytes > total_limit:
            raise HTTPException(400, f"本次上传总大小超过上限（{settings.max_upload_total_mb}MB）")

        tmp = upload_dir / f"{uuid.uuid4().hex}{suffix}"
        tmp.write_bytes(raw)
        try:
            parsed.append((name, ingest.ingest(tmp, filename=name)))
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    try:
        merged = ingest.merge_parsed(parsed)
    except ValueError as e:
        raise HTTPException(400, str(e))
    merged["ok"] = True
    return merged

def _public_dict(obj, drop: tuple[str, ...] = ()) -> dict:
    """序列化白名单：任何以 _enc 结尾的密文列一律不出接口。"""
    d = {k: v for k, v in to_dict(obj).items() if not k.endswith("_enc")}
    for k in drop:
        d.pop(k, None)
    return d

def _check_if_match(obj, if_match: Optional[str]) -> None:
    """乐观并发：请求头 If-Match 与库里的 updated_at 不一致就 409。

    没有传 If-Match 时保持旧行为（CLI/脚本调用不受影响）；
    前端编辑项目/功能点/用例时会带上打开时的时间戳，另一个窗口先改过就拒绝后写。
    """
    if not if_match:
        return
    val = getattr(obj, "updated_at", None)
    if val is None:
        return
    expect = val.strftime("%Y-%m-%d %H:%M:%S") if hasattr(val, "strftime") else str(val)
    if if_match.strip() != expect:
        raise HTTPException(409, "数据已被其他窗口修改，请刷新后重试")


def _require_project(db: Session, pid: int) -> Project:
    p = db.get(Project, pid)
    if not p or getattr(p, "deleted_at", None) is not None:
        raise HTTPException(404, "项目不存在或已归档")
    return p

def _load_project(db: Session, pid: int) -> Project:
    """带预取的项目查询：points → cases → script 一次取齐，避免 N+1。"""
    return db.scalars(
        select(Project)
        .options(selectinload(Project.points)
                 .selectinload(FunctionPoint.cases)
                 .selectinload(TestCase.script))
        .where(Project.id == pid)
    ).first()

def _project_detail(db: Session, pid: int) -> dict:
    p = _load_project(db, pid)
    if not p or getattr(p, "deleted_at", None) is not None:
        raise HTTPException(404, "项目不存在或已归档")
    d = _public_dict(p)
    # 密文绝不出接口，只给"是否已配"和脱敏尾巴
    d["llm_api_key_set"] = bool(p.llm_api_key_enc)
    d["llm_api_key_masked"] = secret_box.mask(p.llm_api_key_enc or "")
    # 顶栏要显示"当前用哪个模型"，直接给名字省得前端再拉一次列表
    d["model_profile_name"] = p.model_profile.name if p.model_profile else ""
    d["model_profile_mode"] = p.model_profile.mode if p.model_profile else ""
    # 连接配置：密码只给"是否已保存"，绝不回显
    d["db_password_set"] = bool(p.db_password_enc)
    conn_cfg = p.db_conn if isinstance(p.db_conn, dict) else {}
    d["db_conn_desc"] = dbconn.describe(conn_cfg, bool(p.db_password_enc))
    points = []
    for fp in p.points:
        fd = to_dict(fp)
        fd["cases"] = []
        for c in fp.cases:
            cd = to_dict(c)
            cd["script"] = to_dict(c.script) if c.script else None
            fd["cases"].append(cd)
        points.append(fd)
    d["points"] = points
    d["gen_warnings"] = list(p.gen_warnings or [])
    d["stats"] = {
        "points": len(points),
        "cases": sum(len(x["cases"]) for x in points),
        "sql": sum(1 for x in points for c in x["cases"] if c["script"]),
    }
    return d

@contextmanager
def _gen_guard(pid: int):
    """同一项目的生成必须串行。

    锁放在数据库里（generation_locks），不再是进程内 dict：
    uvicorn 多 worker、CLI 与 Web 同时操作时也能互斥；进程崩了由 TTL 清理。
    """
    try:
        with project_lock(pid, "generate"):
            yield
    except ProjectBusy as e:
        raise HTTPException(409, str(e)) from e

def _step_json(r, task_id: int = 0):
    """生成步骤的统一返回：失败用 400，前端才会走 catch 而不是继续切页。"""
    payload = {"ok": bool(r.ok), "message": r.message, "count": r.count,
               "warnings": list(r.warnings or [])}
    if getattr(r, "integrity_errors", 0):
        payload["integrity_errors"] = r.integrity_errors
    if task_id:
        payload["task_id"] = task_id
    if not r.ok:
        return JSONResponse(status_code=400, content=payload)
    return payload

def _guard_project_idle(pid: int) -> None:
    """项目忙时在入口直接 409，不先落一条注定失败的任务记录。

    预检到真正拿锁之间仍有毫秒级并发窗口，由 _spawn Worker 里的 ProjectBusy
    兜底清理占位记录。
    """
    if tasks.live_for_project(pid) or is_locked(pid):
        raise HTTPException(409, PROJECT_BUSY_MSG)

logger = logging.getLogger(__name__)

# 后台任务并发位：跨项目同时跑的任务数上限。排队的任务先落 queued 记录，
# 拿到执行位才转 running；同一项目内部仍由 generation_locks 串行。
_TASK_SLOTS = threading.BoundedSemaphore(settings.task_workers)


def _spawn(pid: int, kind: str, work, lock_kind: str = "generate",
           on_success=None) -> int:
    """后台执行一个任务，返回 task_id。

    work(db, project) -> (ok: bool, message: str)。后台线程自己开 Session，
    不碰请求线程的会话；提交/回滚/任务状态都在这里收口。
    取消语义（协作式，详见 tasks.cancel）：排队中取消在拿执行位前直接结束；
    运行中取消不打断 work()，而是跑完后在下面的提交闸口回滚放弃未提交结果。
    on_success(pid)：任务成功且**项目锁已释放**后调用，用于接力下一个后台任务
    （如生成完成后自动执行）。放在锁外是为了让接力任务能拿到同一把项目锁。
    """
    _guard_project_idle(pid)
    th = tasks.start(pid, kind, status="queued")

    def worker():
        s = SessionLocal()
        tasks.set_current(th)
        try:
            with _TASK_SLOTS:
                if tasks.is_cancelled(th.id):
                    tasks.finish(th, "cancelled", "已取消（未开始）")
                    return
                tasks.mark_running(th)
                p = s.get(Project, pid)
                if not p:
                    tasks.finish(th, "failed", "项目不存在")
                    return
                # 关键顺序：先在锁内完成 commit/rollback，再释放锁。
                # 反过来的话，锁表删除会被生成事务的写锁挡住，锁行残留到 TTL，
                # 后续请求会误判"项目正在生成"（SQLite 同一时刻只有一个写者）。
                cancelled = False
                with project_lock(pid, lock_kind):
                    ok, message = work(s, p)
                    # 提交闸口：work() 已跑完，这里才看取消标志。运行中取消
                    # 不会打断 work()，只在此处丢弃未提交结果（已 commit 阶段保留）。
                    if tasks.is_cancelled(th.id):
                        s.rollback()
                        cancelled = True
                    elif ok:
                        s.commit()
                    else:
                        s.rollback()
                if cancelled:
                    tasks.finish(th, "cancelled", "已取消（未提交的阶段结果已丢弃，已完成阶段保留）")
                    return
                tasks.finish(th, "done" if ok else "failed", message)
                if ok and on_success is not None:
                    try:
                        on_success(pid)
                    except Exception:
                        logger.exception("接力任务发起失败（project=%s）", pid)
        except ProjectBusy as e:
            s.rollback()
            # 预检后的竞态被锁拒绝：请求没有执行任何工作，删掉占位任务，
            # 不能留一条 failed 记录顶掉真正在跑/刚完成的任务
            tasks.discard(th)
            logger.info("后台任务未启动（project=%s task=%s）：%s", pid, th.id, e)
        except Exception as e:
            s.rollback()
            logger.exception("后台任务失败（task=%s project=%s）", th.id, pid)
            tasks.finish(th, "failed", f"{type(e).__name__}: {e}")
        finally:
            tasks.set_current(None)
            s.close()

    threading.Thread(target=worker, daemon=True, name=f"dg-task-{th.id}").start()
    return th.id


def _run_generation(pid: int, kind: str, db: Session, run):
    """执行一个生成步骤：任务留痕 + 项目锁 + 失败回滚。

    run 是一个无参函数，内部只做业务调用；提交/回滚统一在这里，
    避免每个路由各写一遍 commit 与失败处理。
    """
    _guard_project_idle(pid)
    th = tasks.start(pid, kind)
    tasks.set_current(th)
    try:
        with _gen_guard(pid):
            r = run()
            if r.ok:
                db.commit()
            else:
                db.rollback()
    except HTTPException as e:
        db.rollback()
        if e.status_code == 409:
            tasks.discard(th)
        else:
            tasks.finish(th, "failed", f"{type(e).__name__}: {e}")
        raise
    except Exception as e:
        db.rollback()
        tasks.finish(th, "failed", f"{type(e).__name__}: {e}")
        raise
    finally:
        tasks.set_current(None)
    tasks.finish(th, "done" if r.ok else "failed", r.message)
    return _step_json(r, task_id=th.id)

def _guard_evidence(p: Project, db: Session) -> None:
    """导出/交付前的证据门。

    审计有 error（编造引文、引用不存在的表、断言无契约）时，导出的东西
    不能拿去验收。这里直接拒绝，而不是在包里加一行小字提示。
    """
    ar = audit.audit_project(p, db=db)
    if ar.errors:
        sample = "；".join(f"{f.ref}：{f.message}" for f in ar.errors[:3])
        raise HTTPException(
            400,
            f"可追溯性审计发现 {len(ar.errors)} 处硬错误，已拒绝导出：{sample}。"
            "请先修正功能点/用例/SQL 的依据问题",
        )

def _guard_readonly_export(p: Project) -> None:
    """导出前再查一遍：页面上改过的脚本同样不能带着增删改流出去。"""
    if getattr(p, "readonly_mode", True) is False:
        return
    bad = readonly_sql.project_violations(p)
    if bad:
        sample = "；".join(bad[:5]) + ("…" if len(bad) > 5 else "")
        raise HTTPException(400, f"只读模式下发现非查询语句，已拒绝导出：{sample}")
