"""平台测试管理接口接入回归（取任务改走接口，不再连平台库）。

夹具来源声明：下方 MockTransport 的响应体按开发《测试管理接口文档》的请求/响应
示例构造（subTaskId=202310010001 那组），不是真实平台数据；真实联调待内网可达。
覆盖：字段映射/状态标签/命名拼装、分页与截断、code 500/999 语义、
拉取建项目（需求/口径留空+warning、DDL 三段链）、未配置拦截。
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import platform_api as papi
from app.api_common import PullTaskIn
from app.models import Base, Project
from app.routers import task_source as ts

ROW = {
    "subTaskId": "202310010001", "projectId": "P001", "projectName": "数据平台",
    "demandName": "客户信息整合", "subDemandName": "客户基本信息",
    "taskId": "T001", "taskName": "FDM层客户表开发",
    "subTaskName": "FDM-客户基本信息作业", "subtaskLayer": "FDM",
    "updateTime": "2026-12-01 10:30:00", "developerName": "张三",
    "status": "05",
}
DDL = ("CREATE TABLE FDM_CUST_BASE_INFO (CUST_ID VARCHAR(32) NOT NULL, "
       "BAL_AMT DECIMAL(18,2));")
CONF = {"base_url": "http://stub.local", "corpo_id": "", "tst_env": "sit",
        "system_type": "02", "default_dialect": "oracle", "verify_tls": True,
        "login_code": ""}


def handler(request: httpx.Request) -> httpx.Response:
    body = request.read()
    import json
    q = json.loads(body) if body else {}
    path = request.url.path
    if path == "/api/tbsubtask/queryTstTaskPage":
        if q.get("subTaskId"):
            hit = str(q["subTaskId"]) == ROW["subTaskId"]
            return httpx.Response(200, json={"code": "0", "total": 1 if hit else 0,
                                             "data": [ROW] if hit else []})
        page, size = q.get("page", 1), q.get("size", 100)
        rows = [ROW, dict(ROW, subTaskId="202310010002"),
                dict(ROW, subTaskId="202310010003"),
                dict(ROW, subTaskId="202310010004"),
                dict(ROW, subTaskId="202310010005")]
        chunk = rows[(page - 1) * size: page * size]
        return httpx.Response(200, json={"code": "0", "total": len(rows), "data": chunk})
    if path == "/api/tbsubtask/jobListPage":
        return httpx.Response(200, json={"code": "0", "total": 1, "data": [
            {"subTaskId": ROW["subTaskId"], "jobName": "J_FDM_CUST_INFO",
             "tabName": "FDM_CUST_BASE_INFO"}]})
    if path == "/api/tbtstinfo/tstInfoListPage":
        return httpx.Response(200, json={"code": "0", "total": 1, "data": [
            {"tstId": "202310020001", "jobName": "J_FDM_CUST_INFO",
             "tstStartTime": "2026-12-10 09:00:00"}]})
    if path == "/api/tbtstinfo/queryTstFinRpt":
        return httpx.Response(200, json={"code": "0", "data": {
            "ddlEtlSqlReq": {"ddlSql": DDL, "etlSql": "INSERT INTO ..."}}})
    if path == "/fail500":
        return httpx.Response(200, json={"code": "500", "message": "平台内部错误"})
    if path == "/warn999":
        return httpx.Response(200, json={"code": "999", "message": "打回开发任务"})
    return httpx.Response(404, json={"code": "500", "message": f"未知路径 {path}"})


REAL_CLIENT = httpx.Client   # 补丁打在 httpx 模块上，工厂内部必须用真 Client


def mock_client(**kw):
    return REAL_CLIENT(transport=httpx.MockTransport(handler), **kw)


class MapAndPageTest(unittest.TestCase):
    def test_map_task(self):
        t = papi.map_task(ROW)
        self.assertEqual(t["TASK_ID"], "202310010001")
        self.assertEqual(t["TASK_NAME"], "FDM_客户基本信息_FDM-客户基本信息作业")
        self.assertEqual(t["STATUS"], "SIT测试中")
        self.assertEqual(t["STATUS_CODE"], "05")
        self.assertEqual(t["DEVELOPER"], "张三")
        self.assertEqual(t["TARGET_DIALECT"], "")   # 接口未提供，不编造

    def test_map_task_fallbacks(self):
        t = papi.map_task({"subTaskId": 9, "status": "99"})
        self.assertEqual(t["TASK_NAME"], "未分层_未命名需求_任务9")
        self.assertEqual(t["STATUS"], "99")        # 未知码原样保留，不冒充已知标签

    def test_pagination_and_cap(self):
        with patch.object(papi.httpx, "Client", mock_client), \
                patch.object(papi, "PAGE_SIZE", 2):
            tasks, trunc, total = papi.list_tasks(CONF)
            self.assertEqual((len(tasks), trunc, total), (5, False, 5))
            tasks, trunc, total = papi.list_tasks(CONF, cap=2)
            self.assertEqual((len(tasks), trunc), (2, True))

    def test_error_codes(self):
        with patch.object(papi.httpx, "Client", mock_client):
            with self.assertRaises(papi.PlatformApiError) as c:
                papi._post(CONF, "/fail500", {})
            self.assertIn("平台内部错误", str(c.exception))
            with self.assertRaises(papi.PlatformApiError) as c:
                papi._post(CONF, "/warn999", {})
            self.assertIn("打回开发任务", str(c.exception))

    def test_fetch_task_guard(self):
        with patch.object(papi.httpx, "Client", mock_client):
            with self.assertRaises(papi.PlatformApiError):
                papi.fetch_task(CONF, "T001")     # 非数字：接口 subTaskId 为 Long
            self.assertIsNone(papi.fetch_task(CONF, "999"))


class DdlChainTest(unittest.TestCase):
    def test_ddl_via_three_calls(self):
        with patch.object(papi.httpx, "Client", mock_client):
            ddl, warns = papi.fetch_ddl(CONF, papi.map_task(ROW))
            self.assertIn("FDM_CUST_BASE_INFO", ddl)
            self.assertEqual(warns, [])

    def test_no_jobs_warns_not_fabricates(self):
        def empty_jobs(request):
            if request.url.path == "/api/tbsubtask/jobListPage":
                return httpx.Response(200, json={"code": "0", "total": 0, "data": []})
            return handler(request)
        with patch.object(papi.httpx, "Client",
                          lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(empty_jobs), **kw)):
            ddl, warns = papi.fetch_ddl(CONF, papi.map_task(ROW))
            self.assertEqual(ddl, "")
            self.assertTrue(any("作业列表" in w for w in warns))


class PullViaApiTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        row = papi.get_api(self.db)
        row.conn = {"base_url": "http://stub.local", "tst_env": "sit",
                    "system_type": "02", "default_dialect": "oracle", "verify_tls": True}
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_unconfigured_blocked(self):
        row = papi.get_api(self.db)
        row.conn = {}
        self.db.commit()
        with self.assertRaises(Exception) as c:
            ts.list_platform_tasks(self.db)
        self.assertIn("接口地址", str(c.exception))

    def test_pull_creates_project_with_honest_gaps(self):
        with patch.object(papi.httpx, "Client", mock_client):
            r = ts.pull_task(PullTaskIn(task_id="202310010001"), self.db)
        self.assertTrue(r["ok"])
        self.assertEqual(r["source_task_id"], "202310010001")
        self.assertEqual(r["developer"], "张三")
        p = self.db.get(Project, r["project_id"])
        self.assertEqual(p.req_text, "")          # 接口没给，不编造
        self.assertEqual(p.rule_notes, "")
        self.assertIn("FDM_CUST_BASE_INFO", p.ddl_text)
        self.assertEqual(p.source_status, "SIT测试中")
        self.assertTrue(any("需求原文" in w for w in p.gen_warnings))
        self.assertTrue(any("口径" in w for w in p.gen_warnings))
        self.assertTrue(any("方言" in w for w in p.gen_warnings))
        self.assertIn("提示", r["message"])

    def test_pull_dedup_409(self):
        with patch.object(papi.httpx, "Client", mock_client):
            ts.pull_task(PullTaskIn(task_id="202310010001"), self.db)
            with self.assertRaises(Exception) as c:
                ts.pull_task(PullTaskIn(task_id="202310010001"), self.db)
        self.assertIn("已建过项目", str(c.exception))


if __name__ == "__main__":
    unittest.main()