"""UI/UE 评审整改回归：验收结论、试连不落库、回填状态与响应式守卫。"""
from __future__ import annotations

import csv
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import backfill, db as dbmod
from app import platform_api as papi
from app.models import (Base, CaseResult, FunctionPoint, Project, Run,
                        TestCase)
from app.routers import task_source

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "web" / "app.js"
STYLES_CSS = ROOT / "web" / "styles.css"
INDEX = ROOT / "web" / "index.html"
NODE = shutil.which("node")


class BackfillStateTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False},
            poolclass=__import__("sqlalchemy.pool", fromlist=["StaticPool"]).StaticPool,
            future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        self.tmp = tempfile.TemporaryDirectory()
        p = Project(name="整改回填", req_text="规则", ddl_text="", readonly_mode=True)
        self.db.add(p)
        self.db.flush()
        fp = FunctionPoint(project_id=p.id, seq=1, name="点1")
        self.db.add(fp)
        self.db.flush()
        for i, code in enumerate(("TC-001", "TC-002"), start=1):
            self.db.add(TestCase(
                project_id=p.id, point_id=fp.id, seq=i, case_code=code,
                title=f"用例{i}", assertion_kind="count",
                expected_desc="应为 0", expected_value="0",
                value_basis="from_rules", tolerance_type="exact", tolerance_value=0,
            ))
        self.db.commit()
        self.project = self.db.get(Project, p.id)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _csv(self, rows):
        path = Path(self.tmp.name) / "result.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["用例编号", "实际值", "结论"])
            w.writeheader()
            w.writerows(rows)
        return path

    def test_partial_backfill_is_done_but_incomplete(self):
        path = self._csv([{"用例编号": "TC-001", "实际值": "0", "结论": "PASS"}])
        out = backfill.backfill(self.db, self.project, path,
                                report_dir=Path(self.tmp.name))
        run = self.db.get(Run, out["run_id"])
        self.assertEqual(run.status, "done")
        self.assertEqual(out["passed"], 1)
        self.assertEqual(out["skipped"], 1)
        self.assertEqual(out["total"], 2)
        html = Path(out["report_html"]).read_text(encoding="utf-8")
        self.assertNotIn("全部通过", html)
        self.assertIn("不构成有效验收", html)
        # 离线回填没有事务提交动作，不能误报「已提交」
        self.assertNotIn("数据状态：已提交", html)
        self.assertIn("离线回填（事务状态不适用）", html)

    def test_full_backfill_reports_all_passed(self):
        path = self._csv([
            {"用例编号": "TC-001", "实际值": "0", "结论": "PASS"},
            {"用例编号": "TC-002", "实际值": "0", "结论": "PASS"},
        ])
        out = backfill.backfill(self.db, self.project, path,
                                report_dir=Path(self.tmp.name))
        self.assertEqual(out["passed"], 2)
        self.assertEqual(out["skipped"], 0)
        html = Path(out["report_html"]).read_text(encoding="utf-8")
        self.assertIn("全部通过", html)


class PlatformTestDoesNotPersistTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False},
            poolclass=__import__("sqlalchemy.pool", fromlist=["StaticPool"]).StaticPool,
            future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_draft_test_does_not_create_or_modify_config(self):
        with mock.patch.object(papi, "test_api", return_value={"ok": False, "message": "x"}):
            r = task_source.test_platform_api(
                self.db, task_source.ApiConfIn(base_url="http://127.0.0.1:9/draft"))
        self.assertFalse(r["ok"])
        self.assertIsNone(self.db.get(papi.PlatformApi, 1))

    def test_draft_test_uses_saved_login_code_for_same_host(self):
        task_source.set_platform_api(
            task_source.ApiConfIn(base_url="http://good.local", login_code="code1"), self.db)
        seen = {}

        def fake_test(conf):
            seen.update(conf)
            return {"ok": True, "message": "ok"}

        with mock.patch.object(papi, "test_api", side_effect=fake_test):
            r = task_source.test_platform_api(
                self.db, task_source.ApiConfIn(base_url="http://good.local",
                                               corpo_id="changed"))
        self.assertTrue(r["ok"])
        self.assertEqual(seen["login_code"], "code1")
        self.assertEqual(seen["corpo_id"], "changed")
        saved = papi.api_conf(papi.get_api(self.db))
        self.assertEqual(saved["base_url"], "http://good.local")
        self.assertEqual(saved["corpo_id"], "")

    def test_changing_host_without_new_code_rejected(self):
        task_source.set_platform_api(
            task_source.ApiConfIn(base_url="http://good.local", login_code="code1"), self.db)
        with self.assertRaises(HTTPException) as ctx:
            task_source.test_platform_api(
                self.db, task_source.ApiConfIn(base_url="http://other.local"))
        self.assertEqual(ctx.exception.status_code, 400)
        saved = papi.api_conf(papi.get_api(self.db))
        self.assertEqual(saved["base_url"], "http://good.local")


class LegacyOfflineRunMigrationTest(unittest.TestCase):
    def test_mark_interrupted_repairs_finished_offline_run(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        eng = create_engine(f"sqlite:///{tmp.name}/legacy.db", future=True)
        Base.metadata.create_all(eng)
        S = sessionmaker(bind=eng, expire_on_commit=False, future=True)
        s = S()
        p = Project(name="p")
        s.add(p)
        s.flush()
        r = Run(project_id=p.id, trigger="offline", status="running", total=1,
                passed=1, finished_at=datetime.now())
        s.add(r)
        s.flush()
        s.add(CaseResult(run_id=r.id, case_code="TC-001", title="t", verdict="pass"))
        s.commit()
        s.close()
        with mock.patch.object(dbmod, "engine", eng):
            dbmod.mark_interrupted()
        s = S()
        self.assertEqual(s.get(Run, r.id).status, "done")
        s.close()
        eng.dispose()


class FrontendUiGuardsTest(unittest.TestCase):
    def test_responsive_and_contrast_rules(self):
        css = STYLES_CSS.read_text(encoding="utf-8")
        self.assertIn("max-width: 1120px", css)
        block = css.split("@media (max-width: 1120px)", 1)[1].split("}", 1)[0]
        self.assertIn("width: 52px", block)
        self.assertRegex(css, r"\.proj-item \.meta \.meta-txt \{[^}]*--side-2")
        self.assertIn("translateX(calc(-100% - 52px))", css)
        self.assertRegex(css, r"\.stats \{[^}]*flex-wrap: wrap")

    def test_start_guide_entry_points(self):
        html = INDEX.read_text(encoding="utf-8")
        for sid in ("startGuide", "sgPull", "sgUpload", "sgNew"):
            self.assertIn(f'id="{sid}"', html)

    @unittest.skipUnless(NODE, "需要 node 执行前端函数")
    def test_run_verdict_matches_report_semantics(self):
        src = APP_JS.read_text(encoding="utf-8")
        harness = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8').replace(/\nboot\(\);\s*$/, '\n');
function el() { return new Proxy(function () {}, {
  get(t, p) {
    if (p === 'classList') return { add() {}, remove() {}, toggle() {}, contains() { return false; } };
    if (p === 'style' || p === 'dataset') return {};
    if (p === 'querySelectorAll') return () => [];
    if (p === 'querySelector') return () => null;
    if (p === 'children') return [];
    if (['addEventListener','removeEventListener','focus','click','appendChild','remove',
         'closest','contains','setAttribute','getAttribute','replaceChildren'].includes(p)) return () => {};
    if (['value','checked','hidden','disabled'].includes(p)) return false;
    if (['textContent','innerHTML','title','className'].includes(p)) return '';
    if (p === 'then') return undefined;
    return el();
  }, set() { return true; },
}); }
const ctx = { console,
  document: { getElementById: () => el(), querySelectorAll: () => [], querySelector: () => el(),
    addEventListener() {}, removeEventListener() {}, hidden: false, activeElement: null,
    body: el(), documentElement: el(), createElement: () => el() },
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: false }),
  fetch: () => Promise.reject(new Error('fetch disabled')),
  MutationObserver: class { observe() {} },
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
  FormData: class {},
};
ctx.window = ctx; ctx.globalThis = ctx;
vm.createContext(ctx); vm.runInContext(src, ctx);
const cases = JSON.parse(process.argv[2]);
process.stdout.write(JSON.stringify(cases.map(c => vm.runInContext('runVerdict(' + JSON.stringify(c) + ')', ctx))));
"""
        cases = [
            {"total": 9, "passed": 1, "failed": 0, "errored": 0, "skipped": 8},
            {"total": 9, "passed": 9, "failed": 0, "errored": 0, "skipped": 0},
            {"total": 9, "passed": 8, "failed": 1, "errored": 0, "skipped": 0},
            {"total": 9, "passed": 8, "failed": 0, "errored": 1, "skipped": 0},
            {"total": 9, "passed": 0, "failed": 0, "errored": 0, "skipped": 0, "status": "running"},
        ]
        res = subprocess.run([NODE, "-e", harness, str(APP_JS), json.dumps(cases)],
                             capture_output=True, text=True, check=True, timeout=20)
        got = json.loads(res.stdout)
        self.assertEqual(got[0]["cls"], "warn")
        self.assertEqual(got[0]["label"], "验证不完整")
        self.assertEqual(got[1]["cls"], "pass")
        self.assertEqual(got[2]["cls"], "fail")
        self.assertEqual(got[3]["cls"], "fail")
        self.assertEqual(got[4]["label"], "执行中")


if __name__ == "__main__":
    unittest.main()
