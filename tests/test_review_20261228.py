"""2026-12-28 代码评审修复回归：H1/H2 出站边界、M1-M5、L1-L5。"""
from __future__ import annotations

import asyncio
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import ingest, pipeline, platform_api as papi, sqlguard
from app.api_common import ModelIn, ProjectIn, _parse_and_merge
from app.config import SecretBox, settings
from app.llm import LLMClient, LLMError
from app.models import (Base, FunctionPoint, ModelProfile, Project, Run,
                        SqlScript, TestCase)
from app.policy import ExecutionPolicy
from app.routers import models as models_router
from app.routers import projects as projects_router
from app.routers import runs as runs_router
from app.routers import task_source


def _mem_engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                        poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng)
    return eng


class OutboundBoundaryTest(unittest.TestCase):
    """H1/H2：模型地址与平台接口地址都受白名单约束，换址不得带走已保存凭据。"""

    def setUp(self):
        self.engine = _mem_engine()
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        self.p1 = mock.patch.object(settings, "llm_allowed_hosts", [])
        self.p2 = mock.patch.object(settings, "platform_allowed_hosts", [])
        self.p1.start()
        self.p2.start()

    def tearDown(self):
        self.p1.stop()
        self.p2.stop()
        self.db.close()
        self.engine.dispose()

    def test_llm_client_backstop_rejects_unlisted_host(self):
        c = LLMClient(mode="openai_compat", base_url="http://169.254.169.254/v1",
                      api_key="k")
        with self.assertRaises(LLMError) as ctx:
            c.chat("s", "u", json_mode=False)
        self.assertIn("白名单", str(ctx.exception))

    def test_model_create_rejects_bad_url_even_in_mock(self):
        with self.assertRaises(HTTPException) as ctx:
            models_router.create_model(
                ModelIn(name="x", mode="openai_compat",
                        base_url="http://evil.example/v1"), self.db)
        self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(HTTPException):
            models_router.create_model(
                ModelIn(name="m", mode="mock", base_url="http://evil.example/v1"),
                self.db)

    def test_model_update_validates_final_mode_and_url(self):
        m = models_router.create_model(ModelIn(name="m", mode="mock"), self.db)
        with self.assertRaises(HTTPException):
            models_router.update_model(
                m["id"], ModelIn(mode="openai_compat",
                                 base_url="http://169.254.169.254/v1",
                                 api_key="k"), self.db)
        self.db.rollback()
        row = self.db.get(ModelProfile, m["id"])
        self.assertEqual(row.mode, "mock")

    def test_project_create_patch_url_and_dialect(self):
        with self.assertRaises(HTTPException):
            projects_router.create_project(
                ProjectIn(name="p", dialect="oracle",
                          llm_base_url="http://evil.example/v1"), self.db)
        with self.assertRaises(HTTPException):
            projects_router.create_project(
                ProjectIn(name="p", dialect="nosuch"), self.db)
        p = projects_router.create_project(
            ProjectIn(name="ok", dialect="oracle"), self.db)
        with self.assertRaises(HTTPException):
            projects_router.patch_project(
                p["id"], projects_router.ProjectPatch(
                    llm_base_url="http://evil.example/v1"), None, self.db)

    def test_platform_url_change_requires_new_login_code(self):
        task_source.set_platform_api(
            task_source.ApiConfIn(base_url="http://good.local",
                                  login_code="code1"), self.db)
        with self.assertRaises(HTTPException) as ctx:
            task_source.set_platform_api(
                task_source.ApiConfIn(base_url="http://other.local"), self.db)
        self.assertEqual(ctx.exception.status_code, 400)
        # 带新 loginCode（或显式清除）才允许换址
        task_source.set_platform_api(
            task_source.ApiConfIn(base_url="http://other.local",
                                  login_code="code2"), self.db)
        self.assertEqual(papi.api_conf(papi.get_api(self.db))["base_url"],
                         "http://other.local")

    def test_platform_host_whitelist_enforced(self):
        settings.platform_allowed_hosts = ["good.local"]
        with self.assertRaises(HTTPException):
            task_source.set_platform_api(
                task_source.ApiConfIn(base_url="http://evil.example"), self.db)
        conf = {"base_url": "http://evil.example", "corpo_id": "",
                "login_code": "secret", "verify_tls": True}
        with self.assertRaises(papi.PlatformApiError):
            papi._post(conf, "/x", {})


class SqlGuardPolicyTest(unittest.TestCase):
    """M2/L4：allow_dml=False 的绕过形态；ExecutionPolicy 安全默认。"""

    def test_allow_dml_false_blocks_bypass_forms(self):
        for sql in ("WITH x AS (SELECT 1 a FROM DUAL) DELETE FROM T",
                    "WITH x AS (SELECT 1 a FROM DUAL) UPDATE T SET a=1",
                    "SELECT * FROM T FOR UPDATE",
                    "LOAD DATA INFILE 'x' INTO TABLE T",
                    "CALL proc()"):
            self.assertTrue(sqlguard.inspect(sql, allow_dml=False).blocked, sql)
        self.assertFalse(sqlguard.inspect("SELECT * FROM T",
                                          allow_dml=False).blocked)

    def test_policy_defaults_are_readonly(self):
        p = ExecutionPolicy()
        self.assertTrue(p.readonly)
        self.assertFalse(p.allow_dml)


class PipelineSqlFailureTest(unittest.TestCase):
    """M3：gen_sql 返回失败时不能标 done，逐阶段提交下恢复上一版产物。"""

    def setUp(self):
        self.engine = _mem_engine()
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        p = Project(name="p", status="done", gen_warnings=["旧告警"])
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
        self.pid, self.fpid = p.id, fp.id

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

    def test_sql_failure_restores_and_returns_not_ok(self):
        with mock.patch.object(pipeline, "extract_points", self._fake_extract), \
             mock.patch.object(pipeline, "gen_cases",
                               return_value=pipeline.StepResult(ok=True, count=1)), \
             mock.patch.object(pipeline, "gen_sql",
                               return_value=pipeline.StepResult(ok=False, message="未生成任何 SQL")):
            r = pipeline.run_pipeline(self.db, self.db.get(Project, self.pid),
                                      commit_stages=True)
        self.assertFalse(r.ok)
        self.assertTrue(any("已恢复上一版" in w for w in r.warnings))
        self.db.expire_all()
        p = self.db.get(Project, self.pid)
        self.assertEqual(p.status, "done")
        self.assertEqual([fp.id for fp in p.points], [self.fpid])


class SecretBoxAtomicTest(unittest.TestCase):
    """M4：密钥环原子写且权限 0600；损坏时给出可读提示而不是启动崩。"""

    def test_ring_mode_and_corrupt_message(self):
        d = Path(tempfile.mkdtemp())
        b = SecretBox(d / ".secret_keys")
        tok = b.encrypt("hello")
        self.assertEqual(b.decrypt(tok), "hello")
        self.assertEqual(stat.S_IMODE(os.stat(d / ".secret_keys").st_mode), 0o600)
        (d / ".bad").write_text("{broken", encoding="utf-8")
        b2 = SecretBox(d / ".bad")
        self.assertFalse(b2.available)
        self.assertIn("损坏", b2.ring_error)
        with self.assertRaises(Exception):
            b2.encrypt("x")


class TokenMiddlewareTest(unittest.TestCase):
    """M5：可选 Token + 局域网需显式开启。"""

    def test_token_required_for_non_local_client(self):
        from app.main import app
        c = TestClient(app, base_url="http://127.0.0.1")
        with mock.patch.object(settings, "api_token", "s3cret"), \
             mock.patch.dict(os.environ, {"DG_ALLOW_LAN": "true"}):
            self.assertEqual(c.get("/api/meta").status_code, 401)
            self.assertEqual(c.get("/api/meta",
                                   headers={"X-API-Token": "s3cret"}).status_code, 200)
            self.assertEqual(c.get("/api/meta",
                                   headers={"Authorization": "Bearer s3cret"}).status_code, 200)
            self.assertEqual(c.get("/api/meta",
                                   headers={"X-API-Token": "bad"}).status_code, 401)
            cl = TestClient(app, base_url="http://192.168.1.5:8010")
            self.assertEqual(cl.get("/api/meta",
                                    headers={"Host": "192.168.1.5:8010"}).status_code, 401)
            self.assertEqual(cl.get("/api/meta", headers={
                "Host": "192.168.1.5:8010", "X-API-Token": "s3cret"}).status_code, 200)
        # 未配置 Token 时，非回环 Host 仍按只服务本机拒绝
        self.assertEqual(TestClient(app, base_url="http://evil.example")
                         .get("/api/meta").status_code, 403)


class LowFixesTest(unittest.TestCase):
    """L2/L3/L5：归档执行记录、上传总量、压缩炸弹、脚本编辑参与项目锁。"""

    def setUp(self):
        self.engine = _mem_engine()
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_archived_project_runs_hidden(self):
        from datetime import datetime
        p = Project(name="p", deleted_at=datetime.now())
        self.db.add(p)
        self.db.flush()
        r = Run(project_id=p.id, status="done", total=1)
        self.db.add(r)
        self.db.commit()
        with self.assertRaises(HTTPException):
            runs_router.get_run(r.id, self.db)
        with self.assertRaises(HTTPException):
            runs_router.list_runs(p.id, self.db)

    def test_upload_file_count_limit(self):
        with mock.patch.object(settings, "max_upload_files", 3):
            with self.assertRaises(HTTPException):
                asyncio.run(_parse_and_merge([None, None, None, None]))

    def test_zip_bomb_rejected(self):
        d = Path(tempfile.mkdtemp())
        z = d / "big.docx"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("word/document.xml", "x" * 1000)
        with mock.patch.object(settings, "max_unzip_mb", 0):
            res = ingest.ingest(z)
        self.assertFalse(res.ok)
        self.assertTrue(any("超过上限" in w for w in res.warnings))


if __name__ == "__main__":
    unittest.main()
