"""评审工单 B2 批回归：C3 方言词法 / C5 危险函数 / A3 项目级锁 / C8 拉取串行 / C6 下载边界 / C7 本地校验。"""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import locks, readonly_sql, report, sqlguard, sqllex
from app.api_common import PullTaskIn
from app.models import Base, Project, Run
from app.routers import runs as runs_router
from app.routers import task_source


def _mem_session():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                        poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng)
    return eng, sessionmaker(bind=eng, autoflush=False,
                             expire_on_commit=False, future=True)


class DialectLexTest(unittest.TestCase):
    """C3：转义/dollar-quote 按方言判定，未知方言按标准 SQL（宁多拦不漏拦）。"""

    def test_pg_backslash_does_not_swallow_write(self):
        sql = "SELECT 'a\\'; DELETE FROM t; --'"
        self.assertIn("DELETE", readonly_sql.find_forbidden(sql, "postgresql"))
        self.assertIn("DELETE", readonly_sql.find_forbidden(sql))
        self.assertTrue(sqlguard.inspect(sql, readonly=True,
                                         dialect="postgresql").blocked)

    def test_mysql_backslash_still_escape(self):
        self.assertEqual(readonly_sql.find_forbidden(
            "SELECT 'it\\'s SET' AS s", "mysql"), [])

    def test_dollar_quote_only_pg(self):
        self.assertEqual(readonly_sql.find_forbidden(
            "SELECT $$ SET $$ AS s", "postgresql"), [])
        self.assertIn("SET", readonly_sql.find_forbidden(
            "SELECT $$ SET $$ AS s", "mysql"))

    def test_split_dialect_aware(self):
        sql = "SELECT 'a\\'; DELETE FROM t; --'"
        self.assertEqual(len(sqllex.split_statements(sql, "postgresql")), 2)
        self.assertEqual(len(sqllex.split_statements(sql, "mysql")), 1)


class DangerousFunctionTest(unittest.TestCase):
    """C5：藏在 SELECT 里的危险函数按函数名拦。"""

    def test_dblink_exec_blocked(self):
        hits = readonly_sql.find_forbidden(
            "SELECT dblink_exec('dbname=x', 'DELETE FROM t')", "postgresql")
        self.assertIn("DBLINK_EXEC", hits)
        self.assertTrue(sqlguard.inspect(
            "SELECT dblink_exec('c', 'DELETE FROM t')",
            readonly=True, dialect="postgresql").blocked)

    def test_lo_import_and_utl_file_blocked(self):
        self.assertIn("LO_IMPORT", readonly_sql.find_forbidden(
            "SELECT lo_import('/etc/passwd')", "postgresql"))
        self.assertIn("UTL_FILE", readonly_sql.find_forbidden(
            "SELECT UTL_FILE.FOPEN('d', 'f', 'r') FROM DUAL", "oracle"))

    def test_plain_column_name_not_blocked(self):
        self.assertEqual(readonly_sql.find_forbidden(
            "SELECT load_file FROM t", "mysql"), [])


class ProjectLockTest(unittest.TestCase):
    """A3：生成与执行共用一把项目锁。"""

    def setUp(self):
        self.eng, self.Session = _mem_session()
        self.patcher = mock.patch.object(locks, "SessionLocal", self.Session)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.eng.dispose()

    def test_generate_and_execute_mutually_exclusive(self):
        with locks.project_lock(7, "generate"):
            with self.assertRaises(locks.ProjectBusy):
                with locks.project_lock(7, "execute"):
                    pass

    def test_different_projects_not_blocked(self):
        with locks.project_lock(7, "generate"):
            with locks.project_lock(8, "execute"):
                pass

    def test_lock_released_after_exit(self):
        with locks.project_lock(7, "generate"):
            pass
        with locks.project_lock(7, "execute"):
            pass


class PullSerializeTest(unittest.TestCase):
    """C8：拉取去重检查在全局锁内，锁被占时 409。"""

    def setUp(self):
        self.eng, self.Session = _mem_session()
        self.patcher = mock.patch.object(locks, "SessionLocal", self.Session)
        self.patcher.start()
        self.db = self.Session()

    def tearDown(self):
        self.patcher.stop()
        self.db.close()
        self.eng.dispose()

    def test_pull_blocked_while_another_pull_holds_lock(self):
        with locks.project_lock(0, "pull-task"):
            with self.assertRaises(HTTPException) as ctx:
                task_source.pull_task(PullTaskIn(task_id="T001"), self.db)
            self.assertEqual(ctx.exception.status_code, 409)


class ReportConfinementTest(unittest.TestCase):
    """C6：报告下载只认 reports/ 内的 html/xlsx。"""

    def setUp(self):
        self.eng, self.Session = _mem_session()
        self.db = self.Session()
        p = Project(name="下载边界")
        self.db.add(p)
        self.db.flush()
        self.pid = p.id

    def tearDown(self):
        self.db.close()
        self.eng.dispose()

    def _run(self, path: str) -> Run:
        r = Run(project_id=self.pid, status="done", total=0,
                report_html=path, report_format=report.REPORT_FORMAT)
        self.db.add(r)
        self.db.commit()
        return r

    def test_cwd_file_rejected(self):
        r = self._run(str(Path.cwd() / "smoke_test.py"))
        with self.assertRaises(HTTPException) as ctx:
            runs_router.download_report(r.id, "html", self.db)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_reports_dir_html_allowed(self):
        report.REPORT_DIR.mkdir(parents=True, exist_ok=True)
        f = report.REPORT_DIR / "_b2_confinement_probe.html"
        f.write_text("<html></html>", encoding="utf-8")
        try:
            r = self._run(str(f))
            resp = runs_router.download_report(r.id, "html", self.db)
            self.assertEqual(resp.status_code, 200)
        finally:
            f.unlink(missing_ok=True)


class LocalOnlyTest(unittest.TestCase):
    """C7：Host/Origin 钉死回环地址。"""

    @classmethod
    def setUpClass(cls):
        from app.main import app
        cls.app = app

    def test_non_local_host_rejected(self):
        c = TestClient(self.app, base_url="http://evil.example")
        r = c.get("/api/meta")
        self.assertEqual(r.status_code, 403)

    def test_cross_origin_rejected(self):
        c = TestClient(self.app, base_url="http://127.0.0.1")
        r = c.get("/api/meta", headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status_code, 403)

    def test_local_ok(self):
        c = TestClient(self.app, base_url="http://127.0.0.1")
        r = c.get("/api/meta", headers={"Origin": "http://127.0.0.1:8770"})
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()