"""遍历覆盖证明：功能点×规则库对账、规则SQL语义核对、目标表字段覆盖矩阵、接口/报告/前端联动。"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import audit, case_rules, coverage, report
from app.models import (
    Base, CaseResult, CaseRule, FunctionPoint, Project, Run, SqlScript, TestCase,
)
from app.routers import projects as projects_router

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "web" / "app.js"
NODE = shutil.which("node")

SDM_DDL = """
CREATE TABLE FDM_CUST_SRC (
    CUST_ID VARCHAR2(32) NOT NULL,
    CUST_NAME VARCHAR2(100),
    CERT_TYPE VARCHAR2(10),
    OPEN_DT VARCHAR2(10),
    REMARK VARCHAR2(200),
    PRIMARY KEY (CUST_ID)
);
CREATE TABLE SDM_CUST (
    CUST_ID VARCHAR2(32) NOT NULL,
    CUST_NAME VARCHAR2(100),
    CERT_TYPE VARCHAR2(10),
    OPEN_DT VARCHAR2(10),
    REMARK VARCHAR2(200),
    PRIMARY KEY (CUST_ID)
);
"""


def _mem_session():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                        poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng)
    db = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False, future=True)()
    case_rules.ensure_seed(db)
    db.commit()
    return eng, db


def _rule_id(db, layer: str, slot: str) -> int:
    r = db.scalars(
        select(CaseRule).where(
            CaseRule.layer == layer,
            CaseRule.group_key == slot,
            CaseRule.enabled.is_(True),
        )
    ).first()
    assert r is not None, f"missing seeded rule for {layer}/{slot}"
    return r.id


def _seed_sdm_project(db, *, llm_mode: str = "openai_compat",
                      cases_spec: list[tuple[str, str, str | None]]):
    """cases_spec: [(slot, case_code, assert_sql_or_None), ...]"""
    req = "将全量层 FDM_CUST_SRC 加工写入标准层 SDM_CUST，按 CUST_ID 去重并校验码值、日期默认值、空值、数据量及截断。"
    p = Project(
        name="SDM客户加工",
        req_text=req,
        ddl_text=SDM_DDL,
        llm_mode=llm_mode,
        readonly_mode=True,
        dialect="oracle",
    )
    db.add(p)
    db.flush()
    fp = FunctionPoint(
        project_id=p.id,
        seq=1,
        name="标准层客户表加工",
        module="客户",
        dtu_type="clean",
        source_tables=["FDM_CUST_SRC"],
        target_table="SDM_CUST",
        source_quote=req,
        logic_summary="从 FDM_CUST_SRC 加工到 SDM_CUST",
    )
    db.add(fp)
    db.flush()
    for idx, (slot, code, sql) in enumerate(cases_spec, start=1):
        tc = TestCase(
            project_id=p.id,
            point_id=fp.id,
            seq=idx,
            case_code=code,
            title=f"核查 {slot}",
            slot=slot,
            dimension="unique",
            assertion_kind="unique",
            expected_desc="违规条数应为 0",
            expected_value="0",
            value_basis="from_rules" if slot.startswith("rule.") else "from_requirement",
        )
        db.add(tc)
        db.flush()
        if sql is not None:
            ref = f"rule#{_rule_id(db, 'sdm', slot)}｜内置规则" if slot.startswith("rule.") else "需求口径"
            db.add(SqlScript(
                project_id=p.id,
                case_id=tc.id,
                assert_sql=sql,
                basis=ref,
            ))
    db.commit()
    return p


FULL_SDM_CASES = [
    ("rule.pk_unique", "TC-001",
     "SELECT COUNT(*) AS actual, 0 AS expected FROM ("
     "SELECT CUST_ID FROM SDM_CUST GROUP BY CUST_ID HAVING COUNT(*) > 1) t"),
    ("rule.code_valid", "TC-002",
     "SELECT COUNT(*) AS actual, 0 AS expected FROM SDM_CUST "
     "WHERE CERT_TYPE IS NOT NULL AND CERT_TYPE NOT IN ('01','02')"),
    ("rule.date_default", "TC-003",
     "SELECT COUNT(*) AS actual, 0 AS expected FROM SDM_CUST "
     "WHERE OPEN_DT IN ('0001-01-01','9999-12-31')"),
    ("rule.null_rate", "TC-004",
     "SELECT COUNT(*) AS actual, 0 AS expected FROM SDM_CUST "
     "WHERE CUST_ID IS NULL OR CUST_NAME IS NULL"),
    ("rule.row_count", "TC-005",
     "SELECT ABS((SELECT COUNT(*) FROM SDM_CUST) - (SELECT COUNT(*) FROM FDM_CUST_SRC)) AS actual, 0 AS expected FROM DUAL"),
    ("rule.truncation", "TC-006",
     "SELECT COUNT(*) AS actual, 0 AS expected FROM SDM_CUST t "
     "JOIN FDM_CUST_SRC s ON t.CUST_ID = s.CUST_ID "
     "WHERE LENGTH(t.CUST_NAME) < LENGTH(s.CUST_NAME)"),
]


class CoverageProofCoreTest(unittest.TestCase):
    def setUp(self):
        self.eng, self.db = _mem_session()

    def tearDown(self):
        self.db.close()
        self.eng.dispose()

    def test_full_sdm_traversal_separates_manual_and_auto(self):
        p = _seed_sdm_project(self.db, cases_spec=FULL_SDM_CASES)
        proof = coverage.build_coverage_proof(p, db=self.db)
        s = proof["summary"]
        self.assertEqual(s["rule_slots_total"], 6)
        self.assertEqual(s["rule_slots_covered"], 6)
        self.assertEqual(s["rule_slots_missing"], 0)
        self.assertEqual(s["rule_slots_suspect"], 0)
        self.assertEqual(s["rule_slots_case_only"], 0)
        # 68 种子里 sdm 有 2 条仅人工核查项，独立计列不混入自动分母
        self.assertEqual(s["rule_manual_total"], 2)
        self.assertAlmostEqual(s["rule_ratio"], 1.0)

        pt = proof["points"][0]
        self.assertEqual(pt["layer"], "sdm")
        self.assertEqual(len(pt["manual_rules"]), 2)
        self.assertTrue(all(r["status"] == "manual" for r in pt["manual_rules"]))
        self.assertTrue(all(r["status"] == "covered" for r in pt["auto_rules"]))

    def test_column_coverage_matrix_tracks_covered_and_zero_coverage_cols(self):
        p = _seed_sdm_project(self.db, cases_spec=FULL_SDM_CASES)
        proof = coverage.build_coverage_proof(p, db=self.db)
        s = proof["summary"]
        # SDM_CUST 有 5 列，SQL 显式引用了 CUST_ID, CUST_NAME, CERT_TYPE, OPEN_DT；REMARK 为 0 覆盖
        # TC-005 的 COUNT(*) 不应误算覆盖 REMARK
        self.assertEqual(s["columns_total"], 5)
        self.assertEqual(s["columns_covered"], 4)
        self.assertEqual(s["columns_uncovered"], 1)
        pt = proof["points"][0]
        self.assertEqual(pt["uncovered_columns"], ["REMARK"])
        by_name = {c["name"]: c for c in pt["columns"]}
        self.assertTrue(by_name["CUST_ID"]["covered"])
        self.assertIn("TC-001", [x["code"] for x in by_name["CUST_ID"]["cases"]])
        self.assertFalse(by_name["REMARK"]["covered"])
        self.assertEqual(by_name["REMARK"]["cases"], [])

    def test_missing_and_case_only_slots_detected_and_warned(self):
        partial = [
            FULL_SDM_CASES[0],
            FULL_SDM_CASES[1],
            ("rule.null_rate", "TC-003", None),  # 仅用例无 SQL
        ]
        p = _seed_sdm_project(self.db, cases_spec=partial)
        res = audit.audit_project(p, db=self.db)
        s = res.coverage["summary"]
        self.assertEqual(s["rule_slots_total"], 6)
        self.assertEqual(s["rule_slots_covered"], 2)
        self.assertEqual(s["rule_slots_case_only"], 1)
        self.assertEqual(s["rule_slots_missing"], 3)
        # 遗漏为 warn，不阻断 _guard_evidence 硬错误闸门
        self.assertEqual(res.errors, [])
        warn_codes = [f.code for f in res.warns]
        self.assertIn("RULE_SLOT_MISSING", warn_codes)

    def test_mock_mode_reports_coverage_without_false_missing_warning(self):
        p = _seed_sdm_project(self.db, llm_mode="mock", cases_spec=[])
        res = audit.audit_project(p, db=self.db)
        s = res.coverage["summary"]
        self.assertEqual(s["rule_slots_total"], 6)
        self.assertEqual(s["rule_slots_covered"], 0)
        self.assertTrue(s["mode_note"])
        self.assertNotIn("RULE_SLOT_MISSING", [f.code for f in res.warns])

    def test_rule_sql_semantic_catches_hollow_or_mismatched_sql(self):
        hollow = list(FULL_SDM_CASES)
        # 把 pk_unique 换成无 FROM 假占位，把 truncation 换成未查长度的 COUNT(*)
        hollow[0] = ("rule.pk_unique", "TC-001", "SELECT 0 AS actual, 0 AS expected")
        hollow[5] = ("rule.truncation", "TC-006", "SELECT COUNT(*) AS actual, 0 AS expected FROM SDM_CUST")
        p = _seed_sdm_project(self.db, cases_spec=hollow)
        res = audit.audit_project(p, db=self.db)
        s = res.coverage["summary"]
        self.assertEqual(s["rule_slots_suspect"], 2)
        self.assertEqual(s["rule_slots_covered"], 4)
        sem_warns = [f for f in res.warns if f.code == "RULE_SQL_SEMANTIC"]
        self.assertEqual({f.ref for f in sem_warns}, {"TC-001", "TC-006"})


class CoverageIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.eng, self.db = _mem_session()

    def tearDown(self):
        self.db.close()
        self.eng.dispose()

    def test_audit_api_exposes_coverage_payload(self):
        p = _seed_sdm_project(self.db, cases_spec=FULL_SDM_CASES)
        body = projects_router.api_audit(p.id, self.db)
        self.assertIn("coverage", body)
        self.assertEqual(body["coverage"]["summary"]["rule_slots_covered"], 6)
        self.assertEqual(body["coverage"]["summary"]["columns_uncovered"], 1)

    def test_html_and_excel_reports_include_same_coverage_proof(self):
        self.assertGreaterEqual(report.REPORT_FORMAT, 3)
        p = _seed_sdm_project(self.db, cases_spec=FULL_SDM_CASES[:4])
        run = Run(
            project_id=p.id, dialect="oracle", status="done",
            total=4, passed=4, failed=0, errored=0, skipped=0,
            started_at=datetime(2026, 12, 24, 10, 0, 0),
            finished_at=datetime(2026, 12, 24, 10, 1, 0),
        )
        self.db.add(run)
        self.db.flush()
        cases = self.db.scalars(
            select(TestCase).where(TestCase.project_id == p.id).order_by(TestCase.seq)
        ).all()
        results = []
        for tc in cases:
            cr = CaseResult(
                run_id=run.id, case_id=tc.id, case_code=tc.case_code,
                title=tc.title, assertion_kind=tc.assertion_kind,
                verdict="pass", expected="0", actual="0",
            )
            self.db.add(cr)
            results.append(cr)
        self.db.commit()

        groups = report._group_by_point(self.db, p.id, results)
        html_text = report.build_html(self.db, p, run, results, groups)
        self.assertIn("遍历覆盖证明", html_text)
        self.assertIn("规则遍历", html_text)
        self.assertIn("4/6", html_text)
        self.assertIn("人工核查", html_text)
        self.assertIn("REMARK", html_text)
        self.assertIn("遗漏", html_text)

        with tempfile.TemporaryDirectory() as td:
            xlsx_path = Path(td) / "r.xlsx"
            report.build_excel(self.db, p, run, results, groups, xlsx_path)
            wb = load_workbook(xlsx_path)
            self.assertIn("遍历覆盖证明", wb.sheetnames)
            summary_ws = wb["执行汇总"]
            summary_kv = {summary_ws.cell(r, 1).value: summary_ws.cell(r, 2).value
                          for r in range(1, summary_ws.max_row + 1)}
            self.assertIn("规则遍历覆盖", summary_kv)
            self.assertIn("4/6", str(summary_kv["规则遍历覆盖"]))
            self.assertIn("目标表字段覆盖", summary_kv)
            cov_ws = wb["遍历覆盖证明"]
            flat = "\n".join(
                str(cov_ws.cell(r, c).value or "")
                for r in range(1, cov_ws.max_row + 1)
                for c in range(1, cov_ws.max_column + 1)
            )
            self.assertIn("SDM_CUST", flat)
            self.assertIn("REMARK", flat)
            self.assertIn("遗漏", flat)
            self.assertIn("仅人工核查", flat)

    @unittest.skipUnless(NODE, "需要 node 执行前端函数")
    def test_frontend_audit_bar_renders_coverage_summary_and_panel(self):
        p = _seed_sdm_project(self.db, cases_spec=FULL_SDM_CASES[:4])
        payload = projects_router.api_audit(p.id, self.db)
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8').replace(/\nboot\(\);\s*$/, '\n');
function el() {
  return new Proxy(function () {}, {
    get(t, p) {
      if (p === 'classList') return { add() {}, remove() {}, toggle() {}, contains() { return false; } };
      if (p === 'style' || p === 'dataset') return {};
      if (p === 'querySelectorAll') return () => [];
      if (p === 'querySelector') return () => null;
      if (p === 'children') return [];
      if (['addEventListener', 'removeEventListener', 'focus', 'click', 'appendChild',
           'remove', 'closest', 'contains', 'setAttribute', 'getAttribute'].includes(p)) return () => {};
      if (['value', 'checked', 'hidden', 'disabled'].includes(p)) return false;
      if (['textContent', 'innerHTML', 'title', 'className'].includes(p)) return '';
      if (p === 'then') return undefined;
      return el();
    },
    set() { return true; },
  });
}
const ctx = {
  console,
  document: {
    getElementById: () => el(), querySelectorAll: () => [], querySelector: () => el(),
    addEventListener() {}, removeEventListener() {}, hidden: false, activeElement: null,
    body: el(), documentElement: el(), createElement: () => el(),
  },
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: false }),
  fetch: () => Promise.reject(new Error('fetch disabled')),
  MutationObserver: class { observe() {} },
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
  FormData: class {},
};
ctx.window = ctx; ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(src, ctx);
const auditData = JSON.parse(process.argv[2]);
const out = vm.runInContext(`(() => {
  S.audit = ${JSON.stringify(auditData)};
  S.covOpen = false;
  const collapsed = renderAuditBar();
  S.covOpen = true;
  const expanded = renderAuditBar();
  return { collapsed, expanded };
})()`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = subprocess.run(
            [NODE, "-e", harness, str(APP_JS), json.dumps(payload, ensure_ascii=False)],
            capture_output=True, text=True, check=True, timeout=20,
        )
        out = json.loads(res.stdout)
        self.assertIn("规则遍历", out["collapsed"])
        self.assertIn("4/6", out["collapsed"])
        self.assertIn("展开遍历覆盖证明", out["collapsed"])
        self.assertIn("cov-panel", out["expanded"])
        self.assertIn("REMARK", out["expanded"])
        self.assertIn("仅人工核查", out["expanded"])
        self.assertIn("遗漏", out["expanded"])


if __name__ == "__main__":
    unittest.main()
