"""评审工单 B1 批回归：A1 中断清理边界 / A2 重生成恢复 / C1 Key 外带 / C2 DSN 注入 / C4 回填信任。"""
from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import backfill, db as appdb, dbconn, pipeline, sqlguard
from app.api_common import ModelIn
from app.models import (Base, FunctionPoint, ModelProfile, Project, Run,
                        SqlScript, Task, TestCase)
from app.routers import models as models_router


def _mem_engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                        poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng)
    return eng


class InterruptedBoundaryTest(unittest.TestCase):
    """A1：init_db 不再清中断，只有 Web 启动调用的 mark_interrupted 才清。"""

    def setUp(self):
        self.engine = _mem_engine()
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        p = Project(name="p")
        self.db.add(p)
        self.db.flush()
        self.db.add(Run(project_id=p.id, status="running", total=1))
        self.db.add(Task(project_id=p.id, kind="async-all", status="running"))
        self.db.add(Task(project_id=p.id, kind="async-all", status="queued"))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_init_db_keeps_running_rows(self):
        with mock.patch.object(appdb, "engine", self.engine):
            appdb.init_db()
        self.assertEqual(self.db.scalar(select(Run.status)), "running")
        self.assertEqual(
            [t.status for t in self.db.scalars(select(Task)).all()],
            ["running", "queued"])

    def test_mark_interrupted_cleans_stale_rows(self):
        with mock.patch.object(appdb, "engine", self.engine):
            appdb.mark_interrupted()
        self.db.expire_all()
        self.assertEqual(self.db.scalar(select(Run.status)), "interrupted")
        self.assertEqual(
            {t.status for t in self.db.scalars(select(Task)).all()},
            {"interrupted"})


class PipelineRestoreTest(unittest.TestCase):
    """A2：逐阶段提交下用例阶段失败/异常，旧功能点/用例/SQL 原样恢复。"""

    def setUp(self):
        self.engine = _mem_engine()
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        p = Project(name="重生成", req_text="规则", status="done",
                    gen_warnings=["旧告警"])
        self.db.add(p)
        self.db.flush()
        fp = FunctionPoint(project_id=p.id, seq=1, name="旧点")
        self.db.add(fp)
        self.db.flush()
        c = TestCase(project_id=p.id, point_id=fp.id, seq=1,
                     case_code="TC-OLD", title="旧用例")
        self.db.add(c)
        self.db.flush()
        self.db.add(SqlScript(project_id=p.id, case_id=c.id, assert_sql="SELECT 1"))
        self.db.commit()
        self.pid, self.fpid, self.cid = p.id, fp.id, c.id

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _fake_extract(self, db, project, *, replace=True):
        for old in list(project.points):
            db.delete(old)
        db.flush()
        db.add(FunctionPoint(project_id=project.id, seq=1, name="新点"))
        project.status = "points"
        db.flush()
        return pipeline.StepResult(ok=True, message="新点", count=1)

    def _assert_old_restored(self):
        self.db.expire_all()
        p = self.db.get(Project, self.pid)
        self.assertEqual(p.status, "done")
        self.assertEqual(p.gen_warnings, ["旧告警"])
        self.assertEqual([fp.id for fp in p.points], [self.fpid])
        fp = p.points[0]
        self.assertEqual(fp.name, "旧点")
        self.assertEqual([c.id for c in fp.cases], [self.cid])
        self.assertEqual(fp.cases[0].script.assert_sql, "SELECT 1")

    def test_cases_failure_restores_old_artifacts(self):
        with mock.patch.object(pipeline, "extract_points", self._fake_extract), \
             mock.patch.object(pipeline, "gen_cases",
                               return_value=pipeline.StepResult(ok=False, message="模拟失败")):
            r = pipeline.run_pipeline(self.db, self.db.get(Project, self.pid),
                                      commit_stages=True)
        self.assertFalse(r.ok)
        self.assertTrue(any("已恢复上一版" in w for w in r.warnings))
        self._assert_old_restored()

    def test_cases_exception_restores_old_artifacts(self):
        with mock.patch.object(pipeline, "extract_points", self._fake_extract), \
             mock.patch.object(pipeline, "gen_cases", side_effect=RuntimeError("崩")):
            with self.assertRaises(RuntimeError):
                pipeline.run_pipeline(self.db, self.db.get(Project, self.pid),
                                      commit_stages=True)
        self._assert_old_restored()


class ModelKeyExfilTest(unittest.TestCase):
    """C1：新建/改址过白名单；换址必须带 Key；PATCH 只动显式字段。"""

    def setUp(self):
        self.engine = _mem_engine()
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        self.patcher = mock.patch.object(models_router.settings, "allowed_hosts", [])
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.db.close()
        self.engine.dispose()

    def test_create_rejects_non_whitelisted_host(self):
        with self.assertRaises(HTTPException) as ctx:
            models_router.create_model(
                ModelIn(name="x", base_url="http://evil.example/v1", api_key="k"),
                self.db)
        self.assertEqual(ctx.exception.status_code, 400)

    def test_patch_name_only_keeps_url_and_key(self):
        m = models_router.create_model(
            ModelIn(name="x", base_url="http://127.0.0.1:8000/v1", api_key="k"),
            self.db)
        out = models_router.update_model(m["id"], ModelIn(name="改名"), self.db)
        self.assertEqual(out["name"], "改名")
        self.assertEqual(out["base_url"], "http://127.0.0.1:8000/v1")
        self.assertTrue(out["api_key_set"])

    def test_patch_url_change_requires_key(self):
        m = models_router.create_model(
            ModelIn(name="x", base_url="http://127.0.0.1:8000/v1", api_key="k"),
            self.db)
        with self.assertRaises(HTTPException) as ctx:
            models_router.update_model(
                m["id"], ModelIn(base_url="http://127.0.0.1:9/v1"), self.db)
        self.assertEqual(ctx.exception.status_code, 400)
        row = self.db.get(ModelProfile, m["id"])
        self.assertEqual(row.base_url, "http://127.0.0.1:8000/v1")
        self.assertTrue(row.api_key_enc)

    def test_patch_url_change_with_key_ok(self):
        m = models_router.create_model(
            ModelIn(name="x", base_url="http://127.0.0.1:8000/v1", api_key="k"),
            self.db)
        out = models_router.update_model(
            m["id"], ModelIn(base_url="http://127.0.0.1:9/v1", api_key="k2"),
            self.db)
        self.assertEqual(out["base_url"], "http://127.0.0.1:9/v1")

    def test_patch_rejects_non_whitelisted_host(self):
        m = models_router.create_model(
            ModelIn(name="x", base_url="http://127.0.0.1:8000/v1", api_key="k"),
            self.db)
        with self.assertRaises(HTTPException):
            models_router.update_model(
                m["id"], ModelIn(base_url="http://evil.example/v1", api_key="k2"),
                self.db)


class DsnInjectionTest(unittest.TestCase):
    """C2：dbname/host 注入被转义或拒绝，白名单看到的 host 即实连 host。"""

    def test_dbname_query_injection_is_escaped(self):
        dsn = dbconn.build_dsn(
            {"type": "mysql", "host": "127.0.0.1", "port": 3306,
             "dbname": "poc?host=evil.example", "user": "u"}, "p")
        self.assertIn("%3F", dsn)
        self.assertEqual(dbconn.parse_host(dsn), "127.0.0.1")
        ok, _ = sqlguard.check_dsn_host(dsn, [])
        self.assertTrue(ok)

    def test_host_with_url_chars_rejected(self):
        self.assertEqual(dbconn.build_dsn(
            {"type": "mysql", "host": "127.0.0.1?host=evil", "dbname": "d"}, ""), "")

    def test_non_numeric_port_rejected(self):
        self.assertEqual(dbconn.build_dsn(
            {"type": "mysql", "host": "127.0.0.1", "port": "3306?x=1",
             "dbname": "d"}, ""), "")

    def test_handwritten_dsn_host_override_rejected(self):
        ok, why = sqlguard.check_dsn_host(
            "mysql+pymysql://u:p@127.0.0.1:3306/db?host=evil.example", [])
        self.assertFalse(ok)
        self.assertIn("覆盖主机", why)


class BackfillExpectedTrustTest(unittest.TestCase):
    """C4：非勾稽类期望值以用例库为准，回填表不能制造 PASS。"""

    def setUp(self):
        self.engine = _mem_engine()
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        self.tmp = tempfile.TemporaryDirectory()
        p = Project(name="回填信任", req_text="规则")
        self.db.add(p)
        self.db.flush()
        fp = FunctionPoint(project_id=p.id, seq=1, name="点1")
        self.db.add(fp)
        self.db.flush()
        self.db.add(TestCase(
            project_id=p.id, point_id=fp.id, seq=1, case_code="TC-001",
            title="计数", assertion_kind="count", expected_value="0",
            tolerance_type="exact", tolerance_value=0))
        self.db.add(TestCase(
            project_id=p.id, point_id=fp.id, seq=2, case_code="TC-002",
            title="勾稽", assertion_kind="reconcile", expected_value="0",
            tolerance_type="rel", tolerance_value=0.001))
        self.db.commit()
        self.project = self.db.get(Project, p.id)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _csv(self, rows):
        path = Path(self.tmp.name) / "r.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["用例编号", "期望值", "实际值", "结论", "备注"])
            w.writeheader()
            w.writerows(rows)
        return path

    def test_copied_actual_as_expected_does_not_pass(self):
        path = self._csv([{"用例编号": "TC-001", "期望值": "5", "实际值": "5",
                           "结论": "PASS", "备注": ""}])
        out = backfill.backfill(self.db, self.project, path,
                                report_dir=Path(self.tmp.name))
        self.assertEqual(out["passed"], 0)
        self.assertEqual(out["failed"], 1)
        cr = self.db.scalars(select(backfill.CaseResult)).first()
        self.assertEqual(cr.expected, "0")
        self.assertIn("按用例库判定", cr.message)

    def test_reconcile_still_uses_csv_expected(self):
        path = self._csv([{"用例编号": "TC-002", "期望值": "100", "实际值": "100",
                           "结论": "", "备注": ""}])
        out = backfill.backfill(self.db, self.project, path,
                                report_dir=Path(self.tmp.name))
        self.assertEqual(out["passed"], 1)


if __name__ == "__main__":
    unittest.main()