from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import api_common, main, report
from app.routers import projects as api_projects
from app.models import Base, FunctionPoint, Project, Run, TestCase


class ApiContractTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False},
            poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        self.tmp = tempfile.TemporaryDirectory()

        p = Project(name="接口测试", req_text="规则", ddl_text="",
                    llm_api_key_enc="enc::abc", db_password_enc="enc::def",
                    db_conn={"host": "10.0.0.1", "type": "oracle", "dbname": "X",
                             "user": "u"}, readonly_mode=True)
        self.db.add(p)
        self.db.flush()
        fp = FunctionPoint(project_id=p.id, seq=1, name="点1")
        self.db.add(fp)
        self.db.flush()
        self.db.add(TestCase(project_id=p.id, point_id=fp.id, seq=1,
                             case_code="TC-001", title="用例", expected_desc="0"))
        self.db.add(Run(project_id=p.id, status="done", total=1, passed=1))
        self.db.commit()
        self.pid = p.id

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def test_list_never_returns_ciphertext(self):
        rows = api_projects.list_projects(self.db)
        self.assertEqual(len(rows), 1)
        self.assertFalse([k for k in rows[0] if k.endswith("_enc")])
        self.assertNotIn("req_text", rows[0])

    def test_detail_never_returns_ciphertext(self):
        d = api_common._project_detail(self.db, self.pid)
        self.assertFalse([k for k in d if k.endswith("_enc")])
        self.assertTrue(d["db_password_set"])
        self.assertTrue(d["llm_api_key_set"])

    def test_soft_deleted_project_hidden_but_run_kept(self):
        p = self.db.get(Project, self.pid)
        p.deleted_at = datetime.now()
        self.db.commit()
        self.assertEqual(api_projects.list_projects(self.db), [])
        from sqlalchemy import select
        self.assertEqual(len(self.db.scalars(select(Run)).all()), 1)
        with self.assertRaises(HTTPException):
            api_common._require_project(self.db, self.pid)

    def test_probe_credentials_refuses_stored_key_for_new_url(self):
        key, err = api_common._probe_credentials(
            "http://10.0.0.1:8000/v1", "http://evil.example/v1", "", "sk-real")
        self.assertEqual(key, "")
        self.assertIn("必须同时提供", err)

    def test_probe_credentials_allows_same_url_or_explicit_key(self):
        self.assertEqual(
            api_common._probe_credentials("http://a/v1", "http://a/v1", "", "sk"), ("sk", ""))
        self.assertEqual(
            api_common._probe_credentials("http://a/v1", "http://b/v1", "sk2", "sk"),
            ("sk2", ""))

    def test_llm_host_whitelist(self):
        self.assertTrue(api_common._llm_host_allowed("http://127.0.0.1:8000/v1"))
        self.assertTrue(api_common._llm_host_allowed("http://localhost:8000/v1"))
        self.assertFalse(api_common._llm_host_allowed("http://169.254.169.254/latest"))
        self.assertFalse(api_common._llm_host_allowed("not-a-url"))

    def test_llm_host_allowlist_is_independent_from_db_allowlist(self):
        """数据库放行的主机不能被当成模型端点放行。

        这两份名单混在一起的后果，是为了让模型通而去改 DG_ALLOWED_HOSTS，
        等于顺手放宽了执行面能连的数据库范围。
        """
        with mock.patch.object(api_common.settings, "allowed_hosts", ["db.example.com"]), \
             mock.patch.object(api_common.settings, "llm_allowed_hosts", ["api.deepseek.com"]):
            self.assertTrue(api_common._llm_host_allowed("https://api.deepseek.com/"))
            self.assertFalse(api_common._llm_host_allowed("https://db.example.com/"))
            self.assertTrue(api_common._llm_host_allowed("http://127.0.0.1:8000/v1"))


class AppWiringTest(unittest.TestCase):
    def test_meta_builds_with_kinds(self):
        d = main.meta()
        self.assertGreaterEqual(len(d["assertion_kinds"]), 10)
        self.assertIn("coverage", [k["code"] for k in d["assertion_kinds"]])

    def test_openapi_contains_all_router_paths(self):
        schema = main.app.openapi()
        paths = schema["paths"]
        for p in ("/api/meta", "/api/projects", "/api/projects/{pid}/execute",
                  "/api/models", "/api/tasks/{tid}",
                  "/api/projects/{pid}/generate/async",
                  "/api/projects/{pid}/execute/async",
                  "/api/tasks/{tid}/cancel",
                  "/api/projects/{pid}/export/sql"):
            self.assertIn(p, paths, p)

    def test_if_match_conflict(self):
        obj = SimpleNamespace(updated_at=datetime(2026, 1, 1, 1, 2, 3))
        api_common._check_if_match(obj, "2026-01-01 01:02:03")
        api_common._check_if_match(obj, None)
        with self.assertRaises(HTTPException) as cm:
            api_common._check_if_match(obj, "2025-01-01 00:00:00")
        self.assertEqual(cm.exception.status_code, 409)


class ExcelSanitizeTest(unittest.TestCase):
    def test_formula_and_control_chars(self):
        self.assertEqual(report._safe_cell("=HYPERLINK(1)"), "'=HYPERLINK(1)")
        self.assertEqual(report._safe_cell("+1"), "'+1")
        self.assertEqual(report._safe_cell("-1"), "'-1")
        self.assertEqual(report._safe_cell("@x"), "'@x")
        self.assertNotIn("\x00", report._safe_cell("a\x00b"))
        self.assertEqual(report._safe_cell(None), "")
        self.assertEqual(report._safe_cell(3), 3)
        self.assertEqual(report._safe_cell("正常"), "正常")


class PullDedupTest(unittest.TestCase):
    """拉取去重：同任务已有未删除项目时默认 409，显式 allow_duplicate 才放行。"""

    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False},
            poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _seed(self, tid="T1", name="同源项目", deleted=False):
        p = Project(name=name, req_text="规则", source_task_id=tid,
                    readonly_mode=True)
        if deleted:
            p.deleted_at = datetime.now()
        self.db.add(p)
        self.db.commit()
        return p

    def _pull(self, tid="T1", allow_duplicate=False):
        from app.routers import task_source
        return task_source.pull_task(
            api_common.PullTaskIn(task_id=tid, allow_duplicate=allow_duplicate),
            self.db)

    def test_duplicate_blocked_with_409_before_touching_platform(self):
        p = self._seed(name="张工的任务")
        with self.assertRaises(HTTPException) as cm:
            self._pull()
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn("张工的任务", cm.exception.detail)
        self.assertIn(str(p.id), cm.exception.detail)
        self.assertEqual(len(self.db.scalars(select(Project)).all()), 1)

    def test_allow_duplicate_passes_guard(self):
        self._seed()
        # 放行去重后应走到平台接口配置检查（测试库未配接口 → 400），而不是 409
        with self.assertRaises(HTTPException) as cm:
            self._pull(allow_duplicate=True)
        self.assertEqual(cm.exception.status_code, 400)
        self.assertIn("平台接口地址", cm.exception.detail)

    def test_deleted_project_does_not_block(self):
        self._seed(deleted=True)
        with self.assertRaises(HTTPException) as cm:
            self._pull()
        self.assertEqual(cm.exception.status_code, 400)

    def test_existing_projects_newest_first(self):
        from app.routers import task_source
        self._seed(name="旧")
        p2 = self._seed(name="新")
        self._seed(tid="T2", name="别的任务")
        ex = task_source._existing_projects(self.db, "T1")
        self.assertEqual([e["id"] for e in ex], [p2.id, p2.id - 1])
        self.assertEqual(ex[0]["name"], "新")
        self.assertIn("created_at", ex[0])
        self.assertIn("is_rehearsal", ex[0])


if __name__ == "__main__":
    unittest.main()
