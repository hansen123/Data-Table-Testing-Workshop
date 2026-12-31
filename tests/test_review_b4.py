"""评审工单 B4 批回归：U5 接力下沉 / C9 取消语义 / C10 锁释放重试 / C11 每句超时 / C12 回滚失败中止。"""
from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import api_common, executor, locks, tasks
from app.config import DATA_DIR
from app.models import Base, GenerationLock, Project
from app.policy import ExecutionPolicy


def _mem_session():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                        poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng)
    return eng, sessionmaker(bind=eng, autoflush=False,
                             expire_on_commit=False, future=True)


def _demo_dsn() -> str:
    return f"sqlite:///{DATA_DIR / 'demo.db'}"


class SpawnOnSuccessTest(unittest.TestCase):
    """U5：_spawn 成功且锁释放后才调用 on_success；失败不调用。"""

    def setUp(self):
        self.eng, self.Session = _mem_session()
        self.patchers = [
            mock.patch.object(api_common, "SessionLocal", self.Session),
            mock.patch.object(tasks, "SessionLocal", self.Session),
            mock.patch.object(locks, "SessionLocal", self.Session),
        ]
        for p in self.patchers:
            p.start()
        db = self.Session()
        p = Project(name="接力项目")
        db.add(p)
        db.commit()
        self.pid = p.id
        db.close()

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        self.eng.dispose()

    def _wait(self, pred, timeout=5.0):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if pred():
                return True
            time.sleep(0.02)
        return False

    def test_on_success_called_after_done(self):
        called = []
        tid = api_common._spawn(self.pid, "async-all",
                                lambda s, p: (True, "ok"),
                                on_success=lambda pid: called.append(pid))
        self.assertTrue(self._wait(lambda: called), "on_success 未被调用")
        self.assertEqual(called, [self.pid])
        self.assertEqual(tasks.get(tid)["status"], "done")

    def test_on_success_not_called_on_failure(self):
        called = []
        tid = api_common._spawn(self.pid, "async-all",
                                lambda s, p: (False, "boom"),
                                on_success=lambda pid: called.append(pid))
        self.assertTrue(self._wait(lambda: tasks.get(tid)["status"] == "failed"))
        time.sleep(0.1)
        self.assertEqual(called, [])


class LockReleaseRetryTest(unittest.TestCase):
    """C10：释放锁失败时重试，最终成功；彻底失败则记错误日志。"""

    def setUp(self):
        self.eng, self.Session = _mem_session()
        self.patcher = mock.patch.object(locks, "SessionLocal", self._factory)
        self.patcher.start()
        self.sleep_patcher = mock.patch.object(locks.time, "sleep", lambda *a: None)
        self.sleep_patcher.start()
        self.fail_release = False
        self.fail_always = False

    def tearDown(self):
        self.patcher.stop()
        self.sleep_patcher.stop()
        self.eng.dispose()

    def _factory(self):
        s = self.Session()
        orig = s.commit
        state = {"n": 0}

        def commit():
            state["n"] += 1
            # 第 3 次 commit 是释放锁（前两次是获取锁）
            if state["n"] >= 3 and (self.fail_always or
                                    (self.fail_release and state["n"] == 3)):
                raise RuntimeError("database is locked")
            return orig()

        s.commit = commit
        return s

    def _lock_count(self):
        s = self.Session()
        try:
            return len(s.scalars(select(GenerationLock)).all())
        finally:
            s.close()

    def test_transient_release_failure_retried(self):
        self.fail_release = True
        with locks.project_lock(7, "generate"):
            pass
        self.assertEqual(self._lock_count(), 0, "重试后锁应被释放")

    def test_persistent_release_failure_logged(self):
        self.fail_always = True
        with mock.patch.object(locks.logger, "error") as err:
            with locks.project_lock(7, "generate"):
                pass
            self.assertTrue(err.called, "彻底失败应记错误日志")
        self.assertEqual(self._lock_count(), 1, "释放失败锁行残留待 TTL")


class StmtDeadlineTest(unittest.TestCase):
    """C11：SQLite 超时窗口按每条语句重置，不是整批共用。"""

    def test_reset_moves_deadline(self):
        eng = create_engine(_demo_dsn(), future=True)
        try:
            conn = eng.connect()
            try:
                note = executor._apply_statement_timeout(conn, "sqlite", 5)
                self.assertIsNone(note)
                h = conn.info.get("dg_deadline")
                self.assertIsNotNone(h, "应挂上可变 deadline 容器")
                self.assertEqual(h["sec"], 5)
                old = h["deadline"]
                time.sleep(0.01)
                executor._reset_stmt_deadline(conn)
                self.assertGreater(h["deadline"], old, "重置后 deadline 应前移")
            finally:
                conn.close()
        finally:
            eng.dispose()

    def test_fast_batch_not_killed(self):
        items = [{"case_id": i, "case_code": f"C{i}", "title": f"t{i}",
                  "assert_sql": "SELECT 1 AS actual, 1 AS expected, 'pass' AS verdict"}
                 for i in range(20)]
        summ = executor.run_scripts(
            _demo_dsn(), "sqlite", items,
            policy=ExecutionPolicy(assert_only=True, statement_timeout=2))
        self.assertEqual(summ.errored, 0, summ.log)
        self.assertEqual(summ.passed, 20)


class SavepointAbortTest(unittest.TestCase):
    """C12：SAVEPOINT 回滚失败时中止整批，剩余用例标跳过。"""

    def test_abort_on_rollback_failure(self):
        class FakeSave:
            def commit(self):
                pass

            def rollback(self):
                raise RuntimeError("savepoint rollback failed")

        items = [
            {"case_id": 1, "case_code": "C1", "title": "坏表",
             "assert_sql": "SELECT * FROM nonexistent_table_xyz"},
            {"case_id": 2, "case_code": "C2", "title": "后续",
             "assert_sql": "SELECT 1 AS actual, 1 AS expected, 'pass' AS verdict"},
        ]
        with mock.patch("sqlalchemy.engine.Connection.begin_nested",
                        lambda self: FakeSave()):
            summ = executor.run_scripts(
                _demo_dsn(), "sqlite", items,
                policy=ExecutionPolicy(assert_only=True))
        self.assertEqual(summ.results[0].verdict, "error")
        self.assertIn("整批中止", summ.results[0].message)
        self.assertEqual(summ.results[1].verdict, "skip")
        self.assertIn("整批中止", summ.log)
        self.assertEqual(len(summ.results), 2)


if __name__ == "__main__":
    unittest.main()