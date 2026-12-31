"""TDD 测试：标准数据字典导入与 SDM 4 条要求 + 上轮 #48 三个缺陷回归。"""
from __future__ import annotations

import io
import re
import unittest
import zipfile

from openpyxl import Workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import audit, case_rules, coverage, ddl as ddlmod
from app.models import Base, DictEntry, FunctionPoint, ModelProfile, Project, SqlScript, TestCase


def _make_session():
    eng = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(eng)
    Session = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False, future=True)
    s = Session()
    case_rules.ensure_seed(s)
    s.commit()
    return s


def _build_report_xlsx(*, corrupt_dimension: bool = False) -> bytes:
    """构造与行内报送模板结构一致的双 sheet 工作簿，可选破坏 dimension 模拟实测坑。"""
    wb = Workbook()
    ws_d = wb.active
    ws_d.title = "数据字典"
    ws_d.append([
        "STD_ID", "STD_CHINA_NAME", "STD_ENG_NAME_ABBR", "STD_ENG_NAME",
        "CODE_CATEGORY_NAME", "ATOM_STD_CH_NAME", "ATOM_STD_ENG_ABBR",
        "ATOM_STD_ENG_NAME", "DATA_ELEM_ID", "DATA_ELEM_NAME", "STD_TYPE",
        "STD_FORMAT", "STD_LENGTH", "STD_PRECISION", "CREATE_TIME", "UPDATE_TIME",
    ])
    ws_d.append([
        "数据字典ID", "数据字典中文名称", "数据字典英文名称", "数据字典英文简称",
        "码值名称", "标准中文名", "标准英文缩写", "标准英文名", "域ID", "域名称",
        "业务数据类型", "逻辑数据类型", "长度", "精度", "创建时间", "更新时间",
    ])
    ws_d.append([
        "1", "客户编号", "CUST_NO", "CUST_NO", "", "", "", "", "", "编码",
        "编码类", "变长字符串", 32, 0, "", "",
    ])
    ws_d.append([
        "2", "名单状态代码", "LIST_STAT_CODE", "LIST_STAT_CODE", "名单状态代码", "", "", "", "", "代码",
        "代码类", "变长字符串", 2, 0, "", "",
    ])
    ws_d.append([
        "3", "无语义代码", "NO_SEM_CODE", "NO_SEM_CODE", "无语义代码表", "", "", "", "", "代码",
        "代码类", "变长字符串", 2, 0, "", "",
    ])
    ws_d.append([
        "4", "缺代码表分类", "ORPHAN_CAT_CODE", "ORPHAN_CAT_CODE", "缺失的代码分类", "", "", "", "", "代码",
        "代码类", "变长字符串", 2, 0, "", "",
    ])

    ws_c = wb.create_sheet("代码表")
    ws_c.append(["CODE_CATEGORY_NAME", "CODE_NAME", "CODE_VALUE", "CODE_DEFINITION", "CREATE_TIME", "UPDATE_TIME"])
    ws_c.append(["代码分类名称", "代码名称", "代码取值", "代码定义", "创建时间", "更新时间"])
    ws_c.append(["名单状态代码", "未生效", "0", "", "", ""])
    ws_c.append(["名单状态代码", "已生效", "1", "当前有效状态", "", ""])
    ws_c.append(["名单状态代码", "已失效", "2", "", "", ""])
    ws_c.append(["无语义代码表", "", "A", "", "", ""])
    ws_c.append(["无语义代码表", "", "B", "", "", ""])

    buf = io.BytesIO()
    wb.save(buf)
    raw = buf.getvalue()
    if not corrupt_dimension:
        return raw

    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename.startswith("xl/worksheets/sheet") and item.filename.endswith(".xml"):
                txt = data.decode("utf-8")
                txt = re.sub(r'<dimension ref="[^"]+"\s*/>', '<dimension ref="A1:P3"/>', txt)
                data = txt.encode("utf-8")
            zout.writestr(item, data)
    return out.getvalue()


class StdDictAndFixesTests(unittest.TestCase):
    def test_std_dict_import_handles_broken_dimension(self):
        from app import std_dict
        db = _make_session()
        raw = _build_report_xlsx(corrupt_dimension=True)
        res = std_dict.import_xlsx(db, raw, filename="报送表.xlsx")
        db.commit()

        self.assertEqual(res["fields_imported"], 4)
        self.assertEqual(res["code_fields"], 3)
        self.assertEqual(res["code_categories"], 2)
        self.assertEqual(res["code_items_imported"], 5)
        self.assertEqual(res["missing_categories"], 1)
        self.assertIn("缺失的代码分类", res["missing_category_samples"])
        self.assertTrue(std_dict.has_entries(db))

    def test_sdm_table_matching_covers_all_four_requirements(self):
        from app import std_dict
        db = _make_session()
        std_dict.import_xlsx(db, _build_report_xlsx(), filename="std.xlsx")
        db.add(DictEntry(
            kind="domain", table_name="SDM_DEMO_APPLY", column_name="LIST_STAT_CODE",
            payload={"raw": "0,1,9", "values": ["0", "1", "9"]},
            source_project_id=1, source_label="旧项目",
        ))
        db.commit()

        ddl_text = """
        CREATE TABLE SDM_DEMO_APPLY (
            CUST_NO VARCHAR2(32) PRIMARY KEY COMMENT '客户编号',
            LIST_STAT_CODE VARCHAR2(2) COMMENT '名单状态代码 [值域:0-未生效,1-已作废,9-非法值]',
            NO_SEM_CODE VARCHAR2(2) COMMENT '无语义代码',
            ORPHAN_CAT_CODE VARCHAR2(2) COMMENT '缺代码表分类',
            TURN_BAIL_STG_CODE VARCHAR2(2) COMMENT '转救济阶段代码',
            BAIL_REASON VARCHAR2(200) COMMENT '救济原因'
        );
        """
        tbl = ddlmod.parse_ddl(ddl_text)[0]
        m = std_dict.match_table_columns(db, tbl)
        by_col = {c["name"]: c for c in m["columns"]}

        self.assertEqual(by_col["CUST_NO"]["status"], "field_ok")
        self.assertEqual(by_col["BAIL_REASON"]["status"], "field_missing")
        self.assertEqual(by_col["TURN_BAIL_STG_CODE"]["status"], "code_std_missing")
        self.assertIn("码值标准不存在", by_col["TURN_BAIL_STG_CODE"]["note"])
        self.assertEqual(by_col["ORPHAN_CAT_CODE"]["status"], "code_table_missing")
        self.assertIn("码值标准不存在", by_col["ORPHAN_CAT_CODE"]["note"])

        self.assertEqual(by_col["LIST_STAT_CODE"]["status"], "code_ok")
        self.assertEqual(by_col["LIST_STAT_CODE"]["semantic_status"], "mismatch")
        self.assertTrue(any("1" in x and "已生效" in x for x in by_col["LIST_STAT_CODE"]["semantic_issues"]))
        self.assertEqual(by_col["NO_SEM_CODE"]["status"], "code_ok")
        self.assertEqual(by_col["NO_SEM_CODE"]["semantic_status"], "skipped")

        self.assertTrue(by_col["LIST_STAT_CODE"]["range_issues"])
        self.assertTrue(any("9" in x for x in by_col["LIST_STAT_CODE"]["range_issues"]))

    def test_audit_flags_std_dict_missing_out_of_range_and_semantic_mismatch(self):
        from app import std_dict
        db = _make_session()
        std_dict.import_xlsx(db, _build_report_xlsx(), filename="std.xlsx")
        prof = ModelProfile(name="deepseek", mode="openai_compat", base_url="http://localhost:9999", model="m")
        db.add(prof)
        db.flush()

        ddl_text = """
        CREATE TABLE SDM_DEMO_APPLY (
            CUST_NO VARCHAR2(32) PRIMARY KEY COMMENT '客户编号',
            LIST_STAT_CODE VARCHAR2(2) COMMENT '名单状态代码 [值域:0-未生效,1-已作废,9-越界]',
            TURN_BAIL_STG_CODE VARCHAR2(2) COMMENT '转救济阶段代码',
            BAIL_REASON VARCHAR2(200) COMMENT '救济原因'
        );
        """
        p = Project(
            name="SDM字典审计测试", dialect="oracle",
            req_text="按名单状态代码转码落 SDM_DEMO_APPLY",
            ddl_text=ddl_text, llm_mode="mock", model_profile_id=prof.id, readonly_mode=True,
        )
        db.add(p)
        db.flush()
        fp = FunctionPoint(
            project_id=p.id, seq=1, name="标准层码值加工", dtu_type="derive",
            source_tables=[], target_table="SDM_DEMO_APPLY",
            logic_summary="加工 SDM_DEMO_APPLY", source_quote="按名单状态代码转码落 SDM_DEMO_APPLY",
        )
        db.add(fp)
        db.flush()
        sdm_code_rule = next(r for r in case_rules.match_rules(db, fp) if r.group_key == "rule.code_valid")
        tc = TestCase(
            project_id=p.id, point_id=fp.id, seq=1, case_code="TC-001",
            title="码值合法性核查", dimension="domain", assertion_kind="domain",
            expected_desc="越界条数应为0", expected_value="0", value_basis="from_rules",
            slot="rule.code_valid",
        )
        db.add(tc)
        db.flush()
        db.add(SqlScript(
            project_id=p.id, case_id=tc.id, dialect="oracle",
            assert_sql=(
                "SELECT t.actual, t.expected, CASE WHEN t.actual = t.expected THEN 'PASS' ELSE 'FAIL' END AS verdict "
                "FROM (SELECT (SELECT COUNT(*) FROM SDM_DEMO_APPLY "
                "WHERE LIST_STAT_CODE NOT IN ('0','1','9')) AS actual, 0 AS expected FROM DUAL) t"
            ),
            expected_value="0", basis=f"rule#{sdm_code_rule.id}｜数据字典",
        ))
        db.commit()
        db.refresh(p)

        ar = audit.audit_project(p, db=db)
        codes = {f.code for f in ar.findings}
        self.assertIn("STD_DICT_CODE_MISSING", codes)
        self.assertIn("STD_DICT_FIELD_MISSING", codes)
        self.assertIn("CODE_VALUE_OUT_OF_RANGE", codes)
        self.assertIn("CODE_SEMANTIC_MISMATCH", codes)
        self.assertIn("DICT_OUT_OF_STD_RANGE", codes)

    def test_defect1_effective_llm_mode_respects_model_profile(self):
        db = _make_session()
        prof = ModelProfile(name="real", mode="openai_compat", base_url="http://localhost:8000", model="deepseek")
        db.add(prof)
        db.flush()
        p = Project(
            name="真实模型但llm_mode默认mock", dialect="oracle",
            req_text="加工 SDM_T", ddl_text="CREATE TABLE SDM_T (ID VARCHAR2(10) PRIMARY KEY);",
            llm_mode="mock", model_profile_id=prof.id, readonly_mode=True,
        )
        db.add(p)
        db.flush()
        fp = FunctionPoint(
            project_id=p.id, seq=1, name="加工", dtu_type="derive",
            source_tables=[], target_table="SDM_T", logic_summary="加工", source_quote="加工 SDM_T",
        )
        db.add(fp)
        db.flush()
        db.add(TestCase(
            project_id=p.id, point_id=fp.id, seq=1, case_code="TC-001",
            title="主键唯一", dimension="unique", assertion_kind="unique",
            expected_desc="0", expected_value="0", value_basis="from_rules",
            slot="rule.pk_unique",
        ))
        db.commit()
        db.refresh(p)

        ar = audit.audit_project(p, db=db)
        self.assertEqual(ar.coverage["summary"]["mode_note"], "")
        self.assertTrue(any(f.code == "RULE_SLOT_MISSING" for f in ar.findings))

    def test_defect2_check_rule_sql_semantics_catches_unbalanced_parens(self):
        bad_sql = (
            "SELECT t.actual, t.expected, CASE WHEN t.actual = t.expected THEN 'PASS' ELSE 'FAIL' END AS verdict "
            "FROM (SELECT (SELECT COUNT(*) FROM (SELECT ID FROM SDM_T GROUP BY ID HAVING COUNT(*) > 1)))) AS actual, "
            "0 AS expected FROM DUAL) t"
        )
        err = coverage.check_rule_sql_semantics("rule.pk_unique", bad_sql)
        self.assertTrue(err and "括号" in err)

    def test_defect3_multi_point_same_target_table_dedupes_project_column_denominator(self):
        db = _make_session()
        ddl_text = """
        CREATE TABLE SDM_SHARED (
            A VARCHAR2(10) PRIMARY KEY,
            B VARCHAR2(10),
            C VARCHAR2(10)
        );
        """
        p = Project(name="同表多点", dialect="oracle", req_text="r", ddl_text=ddl_text, readonly_mode=True)
        db.add(p)
        db.flush()
        fp1 = FunctionPoint(project_id=p.id, seq=1, name="点1", dtu_type="derive",
                            source_tables=[], target_table="SDM_SHARED", logic_summary="1", source_quote="r")
        fp2 = FunctionPoint(project_id=p.id, seq=2, name="点2", dtu_type="derive",
                            source_tables=[], target_table="SDM_SHARED", logic_summary="2", source_quote="r")
        db.add_all([fp1, fp2])
        db.flush()
        c1 = TestCase(project_id=p.id, point_id=fp1.id, seq=1, case_code="TC-001", title="查A",
                      dimension="unique", assertion_kind="unique", expected_desc="0", expected_value="0",
                      value_basis="from_rules", slot="rule.pk_unique")
        c2 = TestCase(project_id=p.id, point_id=fp2.id, seq=2, case_code="TC-002", title="查B",
                      dimension="not_null", assertion_kind="not_null", expected_desc="0", expected_value="0",
                      value_basis="from_rules", slot="rule.null_rate")
        db.add_all([c1, c2])
        db.flush()
        db.add_all([
            SqlScript(project_id=p.id, case_id=c1.id, dialect="oracle",
                      assert_sql="SELECT COUNT(*) AS actual, 0 AS expected, 'PASS' AS verdict FROM SDM_SHARED WHERE A IS NULL"),
            SqlScript(project_id=p.id, case_id=c2.id, dialect="oracle",
                      assert_sql="SELECT COUNT(*) AS actual, 0 AS expected, 'PASS' AS verdict FROM SDM_SHARED WHERE B IS NULL"),
        ])
        db.commit()
        db.refresh(p)

        proof = coverage.build_coverage_proof(p, db=db)
        s = proof["summary"]
        self.assertEqual(s["tables_checked"], 1)
        self.assertEqual(s["columns_total"], 3)
        self.assertEqual(s["columns_covered"], 2)
        self.assertEqual(s["columns_uncovered"], 1)
        self.assertEqual(len(s["tables_summary"]), 1)
        self.assertEqual(s["tables_summary"][0]["uncovered_columns"], ["C"])

    def test_std_dict_prompt_context_and_gen_sql_paren_retry(self):
        from app import pipeline, std_dict
        db = _make_session()
        std_dict.import_xlsx(db, _build_report_xlsx(), filename="std.xlsx")
        prof = ModelProfile(name="fake", mode="openai_compat", base_url="http://localhost:9999", model="fake")
        db.add(prof)
        db.flush()
        ddl_text = """
        CREATE TABLE SDM_DEMO_APPLY (
            CUST_NO VARCHAR2(32) PRIMARY KEY COMMENT '客户编号',
            LIST_STAT_CODE VARCHAR2(2) COMMENT '名单状态代码',
            TURN_BAIL_STG_CODE VARCHAR2(2) COMMENT '转救济阶段代码'
        );
        """
        p = Project(
            name="SDM重试测试", dialect="oracle", req_text="加工 SDM_DEMO_APPLY",
            ddl_text=ddl_text, llm_mode="openai_compat", model_profile_id=prof.id, readonly_mode=True,
        )
        db.add(p)
        db.flush()
        fp = FunctionPoint(
            project_id=p.id, seq=1, name="标准层码值", dtu_type="derive",
            source_tables=[], target_table="SDM_DEMO_APPLY", logic_summary="码值核查", source_quote="加工 SDM_DEMO_APPLY",
        )
        db.add(fp)
        db.flush()
        tc = TestCase(
            project_id=p.id, point_id=fp.id, seq=1, case_code="TC-001",
            title="码值合法性核查", dimension="domain", assertion_kind="domain",
            expected_desc="越界为0", expected_value="0", value_basis="from_rules",
            slot="rule.code_valid",
        )
        db.add(tc)
        db.commit()
        db.refresh(p)

        seen_prompts = []
        calls = {"n": 0}

        class FakeClient:
            is_mock = False
            def chat_json(self, system, user, **_kw):
                calls["n"] += 1
                seen_prompts.append(user)
                if calls["n"] == 1:
                    # 首次故意返回多一个右括号的 SQL
                    return {
                        "assert_sql": (
                            "SELECT t.actual, t.expected, CASE WHEN t.actual = t.expected THEN 'PASS' ELSE 'FAIL' END AS verdict "
                            "FROM (SELECT (SELECT COUNT(*) FROM SDM_DEMO_APPLY WHERE LIST_STAT_CODE NOT IN ('0','1','2')))) AS actual, "
                            "0 AS expected FROM DUAL) t"
                        ),
                        "expected_value": "0",
                        "basis": "rule#61｜标准数据字典",
                        "notes": "",
                    }
                return {
                    "assert_sql": (
                        "SELECT t.actual, t.expected, CASE WHEN t.actual = t.expected THEN 'PASS' ELSE 'FAIL' END AS verdict "
                        "FROM (SELECT (SELECT COUNT(*) FROM SDM_DEMO_APPLY WHERE LIST_STAT_CODE NOT IN ('0','1','2')) AS actual, "
                        "0 AS expected FROM DUAL) t"
                    ),
                    "expected_value": "0",
                    "basis": "rule#61｜标准数据字典",
                    "notes": "",
                }

        orig_build = pipeline.build_client
        pipeline.build_client = lambda _proj: FakeClient()
        try:
            res = pipeline.gen_sql(db, p)
        finally:
            pipeline.build_client = orig_build

        self.assertTrue(res.ok)
        self.assertEqual(calls["n"], 2)
        self.assertIn("标准数据字典对照", seen_prompts[0])
        self.assertIn("LIST_STAT_CODE", seen_prompts[0])
        self.assertIn("码值标准不存在", seen_prompts[0])
        self.assertIn("括号", seen_prompts[1])
        db.refresh(tc)
        self.assertEqual(coverage.check_sql_syntax_balance(tc.script.assert_sql), "")

    def test_std_dict_router_and_report_v4_render_std_dict_section(self):
        import tempfile
        from pathlib import Path
        from openpyxl import load_workbook
        from app import report
        from app.models import CaseResult, Run
        from app.routers import std_dict as std_dict_router

        self.assertGreaterEqual(report.REPORT_FORMAT, 4)

        db = _make_session()
        std_dict_router.import_std_dict_bytes(db, _build_report_xlsx(corrupt_dimension=True), "报送表.xlsx")
        summary = std_dict_router.get_summary(db=db)
        self.assertTrue(summary["loaded"])
        self.assertEqual(summary["fields_total"], 4)

        fields = std_dict_router.list_fields(q="LIST_STAT", code_only=1, limit=20, offset=0, db=db)
        self.assertEqual(fields["total"], 1)
        self.assertEqual(fields["items"][0]["code_count"], 3)

        codes = std_dict_router.list_codes(category="名单状态代码", db=db)
        self.assertEqual(len(codes["items"]), 3)

        ddl_text = """
        CREATE TABLE SDM_DEMO_APPLY (
            CUST_NO VARCHAR2(32) PRIMARY KEY COMMENT '客户编号',
            LIST_STAT_CODE VARCHAR2(2) COMMENT '名单状态代码',
            TURN_BAIL_STG_CODE VARCHAR2(2) COMMENT '转救济阶段代码'
        );
        """
        p = Project(name="报告字典测试", dialect="oracle", req_text="加工 SDM_DEMO_APPLY", ddl_text=ddl_text, readonly_mode=True)
        db.add(p)
        db.flush()
        fp = FunctionPoint(
            project_id=p.id, seq=1, name="标准层", dtu_type="derive",
            source_tables=[], target_table="SDM_DEMO_APPLY", logic_summary="加工", source_quote="加工 SDM_DEMO_APPLY",
        )
        db.add(fp)
        db.flush()
        tc = TestCase(
            project_id=p.id, point_id=fp.id, seq=1, case_code="TC-001",
            title="码值核查", dimension="domain", assertion_kind="domain",
            expected_desc="0", expected_value="0", value_basis="from_rules", slot="rule.code_valid",
        )
        db.add(tc)
        db.flush()
        db.add(SqlScript(
            project_id=p.id, case_id=tc.id, dialect="oracle",
            assert_sql="SELECT COUNT(*) AS actual, 0 AS expected, 'PASS' AS verdict FROM SDM_DEMO_APPLY WHERE LIST_STAT_CODE NOT IN ('0','1','2')",
            expected_value="0", basis="rule#61",
        ))
        run = Run(project_id=p.id, dialect="oracle", status="done", total=1, passed=1, failed=0, errored=0)
        db.add(run)
        db.flush()
        cr = CaseResult(run_id=run.id, case_id=tc.id, verdict="PASS", actual="0", expected="0")
        db.add(cr)
        db.commit()
        db.refresh(p)

        groups = [{"seq": 1, "name": fp.name, "dtu_type": fp.dtu_type, "total": 1, "passed": 1, "failed": 0, "errored": 0}]
        html_out = report.build_html(db, p, run, [cr], groups)
        self.assertIn("SDM 标准数据字典对账", html_out)
        self.assertIn("TURN_BAIL_STG_CODE", html_out)
        self.assertIn("码值标准不存在", html_out)

        with tempfile.TemporaryDirectory() as td:
            xl_path = Path(td) / "r.xlsx"
            report.build_excel(db, p, run, [cr], groups, xl_path)
            wb = load_workbook(xl_path)
            ws = wb["遍历覆盖证明"]
            flat = "\n".join(str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None)
            self.assertIn("SDM 标准数据字典对账", flat)
            self.assertIn("码值标准不存在", flat)
            wb.close()

    def test_frontend_renders_std_dict_panel_and_coverage_section(self):
        import json
        import shutil
        import subprocess
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        html_src = (root / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="navStdDict"', html_src)
        self.assertIn('id="panel-stddict"', html_src)

        node = shutil.which("node")
        if not node:
            self.skipTest("需要 node 校验前端渲染")

        app_js = root / "web" / "app.js"
        chk = subprocess.run([node, "--check", str(app_js)], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)

        from app import std_dict
        db = _make_session()
        std_dict.import_xlsx(db, _build_report_xlsx(corrupt_dimension=True), filename="报送表.xlsx")
        ddl_text = """
        CREATE TABLE SDM_DEMO_APPLY (
            CUST_NO VARCHAR2(32) PRIMARY KEY COMMENT '客户编号',
            LIST_STAT_CODE VARCHAR2(2) COMMENT '名单状态代码[值域:0-正常,1-冻结]',
            TURN_BAIL_STG_CODE VARCHAR2(2) COMMENT '转救济阶段代码'
        );
        """
        p = Project(name="前端渲染测试", dialect="oracle", req_text="加工 SDM_DEMO_APPLY", ddl_text=ddl_text, readonly_mode=True)
        db.add(p)
        db.flush()
        fp = FunctionPoint(
            project_id=p.id, seq=1, name="标准层", dtu_type="derive",
            source_tables=[], target_table="SDM_DEMO_APPLY", logic_summary="加工", source_quote="加工",
        )
        db.add(fp)
        db.commit()
        db.refresh(p)

        cov = coverage.build_coverage_proof(p, db=db)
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
const cov = JSON.parse(process.argv[2]);
const out = vm.runInContext(`(() => {
  S.covOpen = true;
  return renderCoverageStrip(${JSON.stringify(cov)});
})()`, ctx);
process.stdout.write(out);
"""
        proc = subprocess.run(
            [node, "-e", harness, str(app_js), json.dumps(cov, ensure_ascii=False)],
            capture_output=True, text=True, check=True,
        )
        rendered = proc.stdout
        self.assertIn("标准字典", rendered)
        self.assertIn("SDM 标准数据字典对账", rendered)
        self.assertIn("TURN_BAIL_STG_CODE", rendered)
        self.assertIn("码值标准不存在", rendered)
        self.assertIn("语义冲突", rendered)

    def test_ingest_sdm_interface_xlsx_star_headers_and_enum_sheet(self):
        import tempfile
        from pathlib import Path
        from openpyxl import Workbook
        from app import ingest, std_dict

        wb = Workbook()
        ws_tbl = wb.active
        ws_tbl.title = "表"
        ws_tbl.append(["所属系统*", "所属schema*", "表英文名*", "表中文名*", "表备注"])
        ws_tbl.append(["DEMO", "SDM", "SDM_DEMO_APPLY", "演示申请（新表）", "演示申请（新表）"])

        ws_col = wb.create_sheet("字段")
        ws_col.append([
            "所属系统*", "所属schema*", "所属表英文名*", "字段英文名*", "字段中文名*",
            "是否主键", "字段类型*", "字段长度*", "字段精度*", "字段序号*", "字段备注", "标准英文名", "枚举名称",
        ])
        ws_col.append(["DEMO", "SDM", "SDM_DEMO_APPLY", "ETL_MD5", "ETL_MD5", "", "string", "2147483647", "0", "0", "", "", ""])
        ws_col.append(["DEMO", "SDM", "SDM_DEMO_APPLY", "APLY_RUNG_NO", "申请流水号", "是", "VARCHAR", "150", "0", "1", "申请流水号", "APLY_RUNG_NO", ""])
        ws_col.append(["DEMO", "SDM", "SDM_DEMO_APPLY", "LIST_STAT_CODE", "名单状态代码", "", "VARCHAR", "2", "0", "2", "名单状态代码", "LIST_STAT_CODE", "ISUSE"])
        ws_col.append(["DEMO", "SDM", "SDM_DEMO_APPLY", "TURN_BAIL_STG_CODE", "转演示阶段代码", "", "VARCHAR", "3", "0", "3", "转演示阶段代码", "TURN_BAIL_STG_CODE", "YWOBJ"])

        ws_enum = wb.create_sheet("码值")
        ws_enum.append(["枚举名称", "枚举序号", "枚举Code", "枚举描述"])
        ws_enum.append(["ISUSE", "", "0", "未生效"])
        ws_enum.append(["ISUSE", "", "1", "冻结"])
        ws_enum.append(["ISUSE", "", "9", "越界状态"])
        ws_enum.append(["YWOBJ", "", "002", "授信"])

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "SDM接口文档.xlsx"
            wb.save(p)
            res = ingest.ingest(p)

        self.assertTrue(res.ok)
        self.assertEqual(len(res.tables), 1)
        td_obj = res.tables[0]
        self.assertEqual(td_obj.name, "SDM_DEMO_APPLY")
        self.assertEqual(td_obj.comment, "演示申请（新表）")
        by_col = {c["name"]: c for c in td_obj.columns}
        self.assertEqual(by_col["APLY_RUNG_NO"]["type"], "VARCHAR2(150)")
        self.assertEqual(by_col["LIST_STAT_CODE"]["type"], "VARCHAR2(2)")
        self.assertEqual(by_col["ETL_MD5"]["type"], "VARCHAR2(4000)")
        self.assertIn("0-未生效", res.ddl_text)
        self.assertIn("9-越界状态", res.ddl_text)

        # 生成的 DDL 喂给标准数据字典对账应立即识别出越界码值 9、语义冲突 1 与码值标准不存在
        from app import ddl
        db = _make_session()
        std_dict.import_xlsx(db, _build_report_xlsx(corrupt_dimension=True), filename="报送表.xlsx")
        parsed = ddl.parse_ddl(res.ddl_text)
        rep = std_dict.match_table_columns(db, parsed[0])
        c_map = {c["name"]: c for c in rep["columns"]}
        self.assertEqual(c_map["LIST_STAT_CODE"]["semantic_status"], "mismatch")
        self.assertTrue(any("9" in x for x in c_map["LIST_STAT_CODE"]["range_issues"]))
        self.assertEqual(c_map["TURN_BAIL_STG_CODE"]["status"], "code_std_missing")

        # 单传接口文档时 merge_parsed 应保留表元信息/码值正文而非清空 req_text；
        # 与独立需求文档同传时仍不把表结构文档正文混入需求
        single = ingest.merge_parsed([("SDM接口文档.xlsx", res)])
        self.assertIn("SDM_DEMO_APPLY", single["req_text"])
        req_only = ingest.IngestResult(filename="需求.docx", req_text="需求：演示申请日终入库至 SDM_DEMO_APPLY。")
        combo = ingest.merge_parsed([("需求.docx", req_only), ("SDM接口文档.xlsx", res)])
        self.assertIn("演示申请日终入库", combo["req_text"])
        self.assertNotIn("来源：SDM接口文档.xlsx", combo["req_text"])


if __name__ == "__main__":
    unittest.main()
