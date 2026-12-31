"""项目忙（重复点击/已有任务在跑）时的任务记录边界。

被项目锁拒绝的请求没有执行任何工作，不能落一条 failed 任务顶掉真正在跑或
刚跑完的任务——否则左侧卡片显示"失败 + 该项目正在生成/执行中"而不是进度条，
历史成功记录也会被盖住。
"""
from __future__ import annotations

import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import api_common, locks, tasks
from app.api_common import ExecIn
from app.models import Base, GenerationLock, Project, Task
from app.routers import projects as projects_router
from app.routers import runs as runs_router


def _file_session(path: Path):
    eng = create_engine(f"sqlite:///{path}", connect_args={"timeout": 5},
                        future=True)
    Base.metadata.create_all(eng)
    return eng, sessionmaker(bind=eng, autoflush=False,
                             expire_on_commit=False, future=True)


class BusyRejectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng, self.Session = _file_session(Path(self.tmp.name) / "t.db")
        self.db = self.Session()
        p = Project(name="忙项目", req_text="规则")
        self.db.add(p)
        self.db.commit()
        self.pid = p.id
        self.patchers = [
            mock.patch.object(api_common, "SessionLocal", self.Session),
            mock.patch.object(tasks, "SessionLocal", self.Session),
            mock.patch.object(locks, "SessionLocal", self.Session),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        self.db.close()
        self.eng.dispose()
        self.tmp.cleanup()

    def _seed_busy(self) -> int:
        """项目已有运行中任务 + 项目锁，模拟用户再次点击。"""
        t = Task(project_id=self.pid, kind="async-all", status="running",
                 progress=40, message="生成用例")
        self.db.add(t)
        self.db.add(GenerationLock(project_id=self.pid, kind="project", owner="other"))
        self.db.commit()
        return t.id

    def _count_tasks(self) -> int:
        self.db.expire_all()
        return self.db.scalar(select(func.count()).select_from(Task))

    def _wait(self, pred, timeout=3.0) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if pred():
                return True
            time.sleep(0.02)
        return False

    def test_generate_async_busy_returns_409_without_ghost_task(self):
        self._seed_busy()
        with self.assertRaises(HTTPException) as cm:
            projects_router.api_generate_async(self.pid, "all", self.db)
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn("正在生成/执行中", cm.exception.detail)
        self.assertEqual(self._count_tasks(), 1)

    def test_execute_async_busy_returns_409_without_ghost_task(self):
        self._seed_busy()
        with self.assertRaises(HTTPException) as cm:
            runs_router.api_execute_async(self.pid, ExecIn(), self.db)
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(self._count_tasks(), 1)

    def test_sync_execute_busy_returns_409_without_ghost_task(self):
        self._seed_busy()
        with self.assertRaises(HTTPException) as cm:
            runs_router.api_execute(self.pid, ExecIn(), self.db)
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(self._count_tasks(), 1)

    def test_sync_pipeline_busy_returns_409_without_ghost_task(self):
        self._seed_busy()
        with self.assertRaises(HTTPException) as cm:
            projects_router.api_pipeline(self.pid, "all", self.db)
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(self._count_tasks(), 1)

    def test_spawn_precheck_rejects_before_creating_task(self):
        self._seed_busy()
        called = []
        with self.assertRaises(HTTPException) as cm:
            api_common._spawn(self.pid, "async-all",
                              lambda s, p: (called.append(1) or True, "ok"))
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(called, [])
        self.assertEqual(self._count_tasks(), 1)

    def test_spawn_race_busy_discards_placeholder_task(self):
        """预检通过后锁被抢走的竞态：占位任务删除，不冒充失败任务。"""
        @contextmanager
        def busy_lock(*args, **kwargs):
            raise locks.ProjectBusy(locks.PROJECT_BUSY_MSG)
            yield

        with mock.patch.object(api_common, "project_lock", busy_lock):
            tid = api_common._spawn(self.pid, "async-all",
                                    lambda s, p: (True, "ok"))
            self.assertTrue(
                self._wait(lambda: tasks.get(tid) is None),
                "被锁拒绝的占位任务应被清理，而不是留下 failed 记录",
            )
        self.assertEqual(self._count_tasks(), 0)


if __name__ == "__main__":
    unittest.main()
