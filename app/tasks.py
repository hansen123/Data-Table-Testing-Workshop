"""长任务记录与后台任务观测。

- 请求开始就落一条 running/queued，进程中途崩溃也能在库里看到；
- 启动时把残留 running/queued 标成 interrupted；
- 后台 worker 通过线程本地的当前任务句柄上报进度（report），
  前端任务页轮询 /api/tasks 即可看到多项目并发的实时状态。
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from .config import settings
from .db import SessionLocal
from .models import Project, Task, to_dict

logger = logging.getLogger(__name__)

_current = threading.local()

# 进程内实时进度。为什么需要它：生成任务的工作事务在 SQLite 上持有写锁，
# 进度若走同一把锁会被挡到任务结束。这里先记在内存里供查询接口叠加展示，
# 落库用独立的短超时连接，抢不到锁就跳过（最终状态由 finish 落库）。
_live: dict[int, tuple[int, str]] = {}
_live_lock = threading.Lock()
_progress_engine = create_engine(
    f"sqlite:///{settings.db_path}", connect_args={"timeout": 0.2})
_ProgressSession = sessionmaker(bind=_progress_engine, expire_on_commit=False, future=True)


def _overlay(d: dict) -> dict:
    if d.get("status") in ("running", "queued"):
        with _live_lock:
            lv = _live.get(d["id"])
        if lv:
            d["progress"], d["message"] = lv
    return d


@dataclass
class TaskHandle:
    id: int
    project_id: int
    kind: str


def set_current(handle: TaskHandle | None) -> None:
    _current.handle = handle


def report(progress: int, message: str = "") -> None:
    """当前线程正在跑的任务上报进度。没有任务上下文时是空操作。"""
    h = getattr(_current, "handle", None)
    if not h or not h.id:
        return
    prog = max(0, min(99, int(progress)))
    with _live_lock:
        _live[h.id] = (prog, message[:2000] if message else
                       _live.get(h.id, (0, ""))[1])
    s = _ProgressSession()
    try:
        t = s.get(Task, h.id)
        if not t or t.status != "running":
            return
        t.progress = prog
        if message:
            t.message = message[:2000]
        s.commit()
    except Exception:
        # 工作事务占着写锁时落库会失败：内存叠加层已经记下，查询接口能看到
        s.rollback()
    finally:
        s.close()


def mark_running(handle: TaskHandle) -> None:
    if not handle or not handle.id:
        return
    s = SessionLocal()
    try:
        t = s.get(Task, handle.id)
        if t and t.status == "queued":
            t.status = "running"
            t.message = "已开始"
            s.commit()
    finally:
        s.close()


def start(project_id: int, kind: str, status: str = "running") -> TaskHandle:
    """创建任务记录。任务表写入失败不应阻断主流程（它只是观测设施）。"""
    s = SessionLocal()
    try:
        t = Task(project_id=project_id, kind=kind, status=status,
                 progress=0, message="排队中，等待空闲执行位" if status == "queued" else "已开始")
        s.add(t)
        s.commit()
        return TaskHandle(t.id, project_id, kind)
    except Exception:
        logger.exception("任务记录创建失败（project=%s kind=%s）", project_id, kind)
        return TaskHandle(0, project_id, kind)
    finally:
        s.close()


def finish(handle: TaskHandle, status: str, message: str = "",
           progress: int | None = None) -> None:
    if not handle or not handle.id:
        return
    with _live_lock:
        _live.pop(handle.id, None)
    s = SessionLocal()
    try:
        t = s.get(Task, handle.id)
        if not t:
            return
        t.status = status
        t.message = (message or "")[:2000]
        t.progress = 100 if progress is None and status == "done" else (
            progress if progress is not None else t.progress)
        t.finished_at = datetime.now()
        s.commit()
    except Exception:
        logger.exception("任务记录更新失败（task=%s）", handle.id)
        s.rollback()
    finally:
        s.close()


def discard(handle: TaskHandle) -> None:
    """删除从未真正开始执行的任务占位记录（例如被项目锁拒绝的请求）。

    这类请求没有跑任何工作，记成 failed 会顶掉真正在跑/已完成的任务。
    """
    if not handle or not handle.id:
        return
    with _live_lock:
        _live.pop(handle.id, None)
    s = SessionLocal()
    try:
        t = s.get(Task, handle.id)
        if t:
            s.delete(t)
            s.commit()
    except Exception:
        logger.exception("任务占位清理失败（task=%s）", handle.id)
        s.rollback()
    finally:
        s.close()


def is_cancelled(task_id: int) -> bool:
    s = SessionLocal()
    try:
        t = s.get(Task, task_id)
        return bool(t and t.status == "cancelled")
    finally:
        s.close()


def cancel(task_id: int) -> bool:
    """把任务标记为 cancelled（协作式取消，只翻状态位，不打断正在跑的代码）。

    真正生效有两个时机：排队中的任务在拿到执行位前发现 cancelled 就直接结束；
    运行中的任务不会被中途打断，而是跑完当前 work() 后，在提交闸口发现
    cancelled 就回滚放弃未提交的结果。已经 commit 的阶段（commit_stages）保留。
    因此"运行中取消"不等于立即停止，前端文案不能承诺"下一个检查点停下"。
    """
    s = SessionLocal()
    try:
        t = s.get(Task, task_id)
        if not t or t.status not in ("running", "queued"):
            return False
        t.status = "cancelled"
        t.message = "用户取消"
        t.finished_at = datetime.now()
        s.commit()
        return True
    finally:
        s.close()


def get(task_id: int) -> dict | None:
    s = SessionLocal()
    try:
        t = s.get(Task, task_id)
        return _overlay(to_dict(t)) if t else None
    finally:
        s.close()


def live_for_project(project_id: int) -> dict | None:
    """项目当前未结束的任务（queued/running）；没有则返回 None。"""
    s = SessionLocal()
    try:
        t = s.scalars(
            select(Task).where(
                Task.project_id == project_id,
                Task.status.in_(("queued", "running")),
            ).order_by(Task.id.desc()).limit(1)
        ).first()
        return _overlay(to_dict(t)) if t else None
    finally:
        s.close()


def list_for_project(project_id: int, limit: int = 20) -> list[dict]:
    s = SessionLocal()
    try:
        rows = s.scalars(
            select(Task).where(Task.project_id == project_id)
            .order_by(Task.id.desc()).limit(limit)
        ).all()
        return [_overlay(to_dict(x)) for x in rows]
    finally:
        s.close()


def list_all(limit: int = 50) -> list[dict]:
    """全局任务列表（任务页用），带项目名。"""
    s = SessionLocal()
    try:
        rows = s.scalars(
            select(Task).order_by(Task.id.desc()).limit(limit)
        ).all()
        names = {p.id: p.name for p in s.scalars(select(Project)).all()}
        out = []
        for t in rows:
            d = _overlay(to_dict(t))
            d["project_name"] = names.get(t.project_id, f"#{t.project_id}")
            out.append(d)
        return out
    finally:
        s.close()
