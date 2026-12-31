"""跨进程的项目级互斥锁。

为什么不用进程内 threading.Lock：
uvicorn 起多个 worker、或者 launchd 拉起新进程而旧进程还没退出时，
进程内锁各自独立，等于没有锁。生成阶段会删除并重建功能点/用例，
两个并发生成请求会互相删掉对方的产物，最终表现为 sql_scripts 外键失败。

实现：generation_locks 表以 (project_id, kind) 为主键，插入成功即持有锁；
主键冲突说明别人在跑。进程崩溃留下的锁按 TTL 清理（默认 2 小时）。

互斥粒度是**整个项目**：kind 固定写 "project"，生成与执行共用一把锁。
以前按 (pid, kind) 各锁各的，generate 与 execute 不互斥 ——
执行读到一半产物被生成删掉，报告就是半截数据。kind 参数只用于提示文案。
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, OperationalError

from .db import SessionLocal
from .models import GenerationLock

logger = logging.getLogger(__name__)

# TTL 必须大于任务最坏时长：3 个生成阶段 × DG_GEN_DEADLINE(默认900s) = 45 分钟，
# 再加执行与重试余量。TTL 短于活任务时长时，过期清理会把活锁当崩溃残留删掉，
# 两个生成并行互删产物 —— 恰是这把锁要防的事故。
DEFAULT_TTL_SECONDS = 2 * 3600
PROJECT_BUSY_MSG = "该项目正在生成/执行中，请等当前操作完成后再操作"


class ProjectBusy(RuntimeError):
    """项目正在生成/执行，调用方应返回 409。"""


def _owner() -> str:
    return f"{os.getpid()}-{uuid.uuid4().hex[:8]}"


def is_locked(project_id: int, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> bool:
    """项目锁是否被占用（过期锁按 TTL 视为空闲，与 project_lock 清理口径一致）。"""
    s = SessionLocal()
    try:
        cutoff = datetime.now() - timedelta(seconds=ttl_seconds)
        row = s.scalars(select(GenerationLock).where(
            GenerationLock.project_id == project_id,
            GenerationLock.acquired_at >= cutoff,
        ).limit(1)).first()
        return row is not None
    finally:
        s.close()


@contextmanager
def project_lock(project_id: int, kind: str = "generate",
                 ttl_seconds: int = DEFAULT_TTL_SECONDS):
    """持有某个项目的锁；冲突时抛 ProjectBusy。kind 仅用于提示文案。"""
    owner = _owner()
    s = SessionLocal()
    try:
        cutoff = datetime.now() - timedelta(seconds=ttl_seconds)
        try:
            s.execute(delete(GenerationLock).where(GenerationLock.acquired_at < cutoff))
            s.commit()
            s.add(GenerationLock(project_id=project_id, kind="project",
                                 owner=owner, acquired_at=datetime.now()))
            s.commit()
        except IntegrityError as e:
            s.rollback()
            raise ProjectBusy(PROJECT_BUSY_MSG) from e
        except OperationalError as e:
            s.rollback()
            raise ProjectBusy(
                "数据库正忙（并发写），请稍后重试") from e

        try:
            yield owner
        finally:
            # 释放失败不能让锁行静默残留到 TTL（2h）——期间该项目会被误判为
            # "正在生成/执行"。SQLite 写锁被占时短暂重试几次，仍失败则记错误日志。
            released = False
            for attempt in range(3):
                try:
                    s.execute(delete(GenerationLock).where(
                        GenerationLock.project_id == project_id,
                        GenerationLock.kind == "project",
                        GenerationLock.owner == owner))
                    s.commit()
                    released = True
                    break
                except Exception:
                    s.rollback()
                    logger.warning(
                        "项目锁释放失败，重试 %d/3（project=%s owner=%s）",
                        attempt + 1, project_id, owner)
                    if attempt < 2:
                        time.sleep(0.2 * (attempt + 1))
            if not released:
                logger.error(
                    "项目锁释放最终失败（project=%s owner=%s），锁行将残留至 TTL 清理，"
                    "期间该项目可能误判为正在生成/执行", project_id, owner)
    finally:
        s.close()
