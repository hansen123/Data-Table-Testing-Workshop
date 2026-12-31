"""追溯依据补强：需求原文核对（1）、rule.* 槽位依据定死（2）、SQL basis 落库与审计（3）。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import audit, case_rules, ddl, mock_engine, slots
from app import db as appdb
from app.models import Base, CaseRule, SqlScript
from app.pipeline import _enforce_readonly, _fit_slot_cases
from app.prompts import gen_sql
from app.tolerance import Tolerance


def _mem_engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                        poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng)
    return eng


def _mem_session():
    eng = _mem_engine()
    return sessionmaker(bind=eng, autoflush=False,
                        expire_on_commit=False, future=True)()


def _script(basis="", sql="SELECT 0 AS actual, 0 AS expected, 'PASS' AS verdict"):
    return SimpleNamespace(setup_sql="", act_sql="", assert_sql=sql,
                           teardown_sql="", basis=basis)


def _case(code, *, slot="", basis="from_rules", title="用例", desc="",
          expected="违规条数应为 0", script=None):
    return SimpleNamespace(case_code=code, slot=slot, value_basis=basis,
                           title=title, test_data_desc=desc,
                           expected_desc=expected, expected_value="0",
                           script=script)


def _project(req, cases, ddl_text=""):
    fp = SimpleNamespace(name="功能点", source_quote=req, target_table="",
                         source_tables=[], dtu_type="filter",
                         logic_summary="", cases=cases)
    return SimpleNamespace(ddl_text=ddl_text, req_text=req, rule_notes="",
                           readonly_mode=True, dialect="oracle",
                           points=[fp] if cases else [])


def _codes(res, ref):
    return [f.code for f in res.findings if f.ref == ref]


class RequirementBasisCheckTest(unittest.TestCase):
    def test_quoted_value_and_field_match(self):
        checked, missing = audit.requirement_basis_check(
            "加工后残留的 ETL_DATE 不等于 '2026-12-07' 的记录条数为 0",
            "批次日期 ETL_DATE 以文本 '2026-12-07' 存储。")
        self.assertEqual(missing, [])
        self.assertTrue(checked)

    def test_date_dash_and_compact_equivalent(self):
        _checked, missing = audit.requirement_basis_check(
            "快照日期应为 2026-12-07", "切片日期为 20261207。")
        self.assertEqual(missing, [])

    def test_percent_threshold_compared_by_value(self):
        _checked, missing = audit.requirement_basis_check(
            "空值率低于 5%", "空值率小于 2%")
        self.assertTrue(any("5%" in x for x in missing), missing)
        _c2, m2 = audit.requirement_basis_check("空值率低于 2.0%", "空值率小于 2%")
        self.assertEqual(m2, [])

    def test_fabricated_fragments_reported(self):
        checked, missing = audit.requirement_basis_check(
            "ETL_DATE 应为 '2026-12-07'，字段 ABC_XYZ 不得等于 '9999-01-01'",
            "ETL_DATE 等于 '2026-12-07'")
        self.assertIn("ETL_DATE", checked)
        self.assertIn("ABC_XYZ", missing)
        self.assertTrue(any("9999-01-01" in x for x in missing), missing)

    def test_generic_small_numbers_not_checked(self):
        checked, missing = audit.requirement_basis_check(
            "违规条数为 0 或 1", "ETL_DATE 等于 '2026-12-07'")
        self.assertEqual((checked, missing), ([], []))


class FromRequirementAuditTest(unittest.TestCase):
    REQ = "快照批次 ETL_DATE 以 '2026-12-07' 存储，非法记录条数应为 0。"

    def _audit(self, cases):
        db = _mem_session()
        try:
            return audit.audit_project(_project(self.REQ, cases), db=db)
        finally:
            db.close()

    def test_grounded_case_passes(self):
        ok = _case("TC-1", basis="from_requirement", title="过滤后日期正确",
                   desc="核查 ETL_DATE 是否等于 '2026-12-07'",
                   expected="加工后 ETL_DATE 不等于 '2026-12-07' 的条数为 0")
        res = self._audit([ok])
        self.assertNotIn("REQ_BASIS_UNVERIFIED", _codes(res, "TC-1"))

    def test_fabricated_desc_fragment_warns(self):
        bad_desc = _case("TC-1b", basis="from_requirement", title="过滤后正确",
                         desc="核查 ETL_DATE 是否等于 '2030-01-01'",
                         expected="条数为 0")
        res = self._audit([bad_desc])
        self.assertIn("REQ_BASIS_UNVERIFIED", _codes(res, "TC-1b"))

    def test_ddl_identifier_allowed(self):
        from app import audit as audit_mod
        c = _case("TC-1c", basis="from_requirement", title="过滤后正确",
                  desc="核查 SDM_T 的 ETL_DATE 是否等于 '2026-12-07'",
                  expected="条数为 0")
        db = _mem_session()
        try:
            proj = _project(self.REQ, [c],
                            ddl_text="CREATE TABLE SDM_T (ETL_DATE VARCHAR(8));")
            res = audit_mod.audit_project(proj, db=db)
            self.assertNotIn("REQ_BASIS_UNVERIFIED", _codes(res, "TC-1c"))
        finally:
            db.close()

    def test_fabricated_fragment_warns(self):
        bad = _case("TC-2", basis="from_requirement", title="字段 ABC_XYZ 校验",
                    expected="ABC_XYZ 不等于 '9999-01-01' 的条数为 0")
        res = self._audit([bad])
        self.assertIn("REQ_BASIS_UNVERIFIED", _codes(res, "TC-2"))

    def test_no_anchor_warns(self):
        vague = _case("TC-3", basis="from_requirement", title="加工结果正确",
                      expected="违规条数应为 0")
        res = self._audit([vague])
        self.assertIn("REQ_BASIS_UNVERIFIED", _codes(res, "TC-3"))


class RuleSlotBasisTest(unittest.TestCase):
    def test_fit_forces_from_rules_for_rule_slot(self):
        s = slots.CaseSlot("rule.pk_unique", "unique", "unique", "主键唯一",
                           "统计主键重复条数", "重复条数应为 0", "0", "P0")
        out, _missing, _dropped, _merged = _fit_slot_cases(
            [{"title": "主键重复检查", "dimension": "unique",
              "assertion_kind": "unique", "value_basis": "model_inferred"}], [s])
        self.assertEqual([c["slot"] for c in out], ["rule.pk_unique"])
        self.assertEqual(out[0]["value_basis"], "from_rules")

    def test_fit_keeps_model_basis_for_plain_slot(self):
        s = slots.CaseSlot("domain", "domain", "domain", "码值合法", "h",
                           "越界条数应为 0")
        out, *_ = _fit_slot_cases(
            [{"title": "码值越界", "dimension": "domain", "assertion_kind": "domain",
              "value_basis": "from_requirement"}], [s])
        self.assertEqual(out[0]["value_basis"], "from_requirement")

    def test_rule_slot_with_other_basis_warns(self):
        db = _mem_session()
        try:
            c = _case("TC-4", slot="rule.pk_unique", basis="from_requirement",
                      title="主键唯一", expected="重复条数应为 0")
            res = audit.audit_project(_project("需求原文", [c]), db=db)
            self.assertIn("BASIS_MISMATCH", _codes(res, "TC-4"))
            c2 = _case("TC-5", slot="rule.pk_unique", basis="from_rules",
                       title="主键唯一", expected="重复条数应为 0")
            res2 = audit.audit_project(_project("需求原文", [c2]), db=db)
            self.assertNotIn("BASIS_MISMATCH", _codes(res2, "TC-5"))
        finally:
            db.close()


class SqlBasisStampTest(unittest.TestCase):
    def test_basis_ref_for_rule_slot(self):
        r1 = SimpleNamespace(id=60, group_key="rule.pk_unique")
        r2 = SimpleNamespace(id=61, group_key="rule.code_valid")
        self.assertEqual(case_rules.basis_ref("rule.pk_unique", [r1, r2]), "rule#60")
        self.assertEqual(case_rules.basis_ref("domain", [r1]), "")
        self.assertEqual(case_rules.basis_ref("rule.code_valid", []), "")

    def test_prompt_asks_for_basis(self):
        system, user = gen_sql.build(case={}, fp={}, ddl_text="", rule_card="",
                                     dialect_code="oracle", readonly=True)
        self.assertIn('"basis"', user)
        self.assertIn("basis", system)

    def test_mock_sql_carries_basis(self):
        tables = ddl.parse_ddl("CREATE TABLE T (ID NUMBER NOT NULL, AMT NUMBER);")
        fp = {"name": "非空检查", "dtu_type": "clean", "source_tables": ["T"],
              "target_table": "T"}
        case = {"title": "ID 非空", "dimension": "not_null", "assertion_kind": "not_null"}
        rs = mock_engine.readonly_sql(case, fp, tables, "oracle",
                                      Tolerance("exact", 0.0))
        self.assertTrue((rs.get("basis") or "").strip())
        rs2 = mock_engine.mock_sql(case, fp, tables, "oracle",
                                   tol=Tolerance("exact", 0.0))
        self.assertTrue((rs2.get("basis") or "").strip())

    def test_enforce_readonly_keeps_model_basis(self):
        rs = {"assert_sql": "SELECT 0 AS actual, 0 AS expected, 'PASS' AS verdict",
              "expected_value": "0", "setup_sql": "", "act_sql": "",
              "teardown_sql": "", "notes": "", "basis": "主键 ID 取自 DDL 主键约束"}
        tc = SimpleNamespace(case_code="TC-1", tolerance_type="exact",
                             tolerance_value=0.0)
        proj = SimpleNamespace(dialect="oracle", readonly_mode=True)
        d = SimpleNamespace(supports_dml=True)
        out = _enforce_readonly(rs, tc, {}, {}, [], proj, d, [])
        self.assertEqual(out["basis"], "主键 ID 取自 DDL 主键约束")
        rs2 = dict(rs, setup_sql="INSERT INTO T(ID) VALUES (1)")
        out2 = _enforce_readonly(rs2, tc, {}, {}, [], proj, d, [])
        self.assertEqual(out2["basis"], "主键 ID 取自 DDL 主键约束")

    def test_enforce_readonly_fallback_basis_names_template(self):
        tables = ddl.parse_ddl("CREATE TABLE T (ID NUMBER NOT NULL, AMT NUMBER);")
        rs = {"assert_sql": "DELETE FROM T WHERE 1=1", "expected_value": "0",
              "setup_sql": "", "act_sql": "", "teardown_sql": "", "notes": "",
              "basis": "编的依据"}
        tc = SimpleNamespace(case_code="TC-2", tolerance_type="exact",
                             tolerance_value=0.0)
        proj = SimpleNamespace(dialect="oracle", readonly_mode=True)
        d = SimpleNamespace(supports_dml=True)
        case_dict = {"title": "ID 非空", "dimension": "not_null",
                     "assertion_kind": "not_null"}
        fp_dict = {"name": "非空检查", "source_tables": ["T"], "target_table": "T"}
        out = _enforce_readonly(rs, tc, case_dict, fp_dict, tables, proj, d, [])
        self.assertTrue(out["assert_sql"])
        self.assertIn("模板", out["basis"])


class SqlBasisAuditTest(unittest.TestCase):
    REQ = "快照批次 ETL_DATE 以 '2026-12-07' 存储。"

    def setUp(self):
        self.db = _mem_session()
        case_rules.ensure_seed(self.db)
        self.db.commit()
        self.pk = self.db.scalars(select(CaseRule).where(
            CaseRule.group_key == "rule.pk_unique")).first()
        self.assertTrue(self.pk is not None)

    def tearDown(self):
        self.db.close()

    def _audit(self, case):
        return audit.audit_project(_project(self.REQ, [case]), db=self.db)

    def test_missing_basis_warns(self):
        c = _case("TC-10", slot="rule.pk_unique", basis="from_rules",
                  title="主键唯一", expected="重复条数应为 0", script=_script(""))
        self.assertIn("NO_SQL_BASIS", _codes(self._audit(c), "TC-10"))

    def test_rule_slot_without_rule_ref_warns(self):
        c = _case("TC-11", slot="rule.pk_unique", basis="from_rules",
                  title="主键唯一", expected="重复条数应为 0",
                  script=_script("主键取自 DDL 主键约束"))
        self.assertIn("NO_RULE_REF", _codes(self._audit(c), "TC-11"))

    def test_unknown_rule_id_is_error(self):
        c = _case("TC-12", slot="rule.pk_unique", basis="from_rules",
                  title="主键唯一", expected="重复条数应为 0",
                  script=_script("rule#99999｜主键取自 DDL 主键约束"))
        res = self._audit(c)
        errs = [f for f in res.errors
                if f.ref == "TC-12" and f.code == "FAKE_RULE_REF"]
        self.assertEqual(len(errs), 1)

    def test_wrong_group_rule_ref_is_error(self):
        c = _case("TC-13", slot="rule.code_valid", basis="from_rules",
                  title="码值合法", expected="越界条数应为 0",
                  script=_script(f"rule#{self.pk.id}｜码值按字典表 STD_CODEVL 核对"))
        res = self._audit(c)
        errs = [f for f in res.errors
                if f.ref == "TC-13" and f.code == "FAKE_RULE_REF"]
        self.assertEqual(len(errs), 1)

    def test_matching_rule_ref_clean(self):
        c = _case("TC-14", slot="rule.pk_unique", basis="from_rules",
                  title="主键唯一", expected="重复条数应为 0",
                  script=_script(f"rule#{self.pk.id}｜主键取自 DDL 主键约束"))
        codes = _codes(self._audit(c), "TC-14")
        for bad in ("NO_SQL_BASIS", "NO_RULE_REF", "FAKE_RULE_REF"):
            self.assertNotIn(bad, codes)

    def test_plain_slot_needs_basis_text_only(self):
        c = _case("TC-15", slot="post_filter.date", basis="from_requirement",
                  title="过滤后日期正确",
                  desc="核查 ETL_DATE 是否等于 '2026-12-07'",
                  expected="ETL_DATE 不等于 '2026-12-07' 的条数为 0",
                  script=_script("日期口径取自需求原文 ETL_DATE='2026-12-07'"))
        codes = _codes(self._audit(c), "TC-15")
        for bad in ("NO_SQL_BASIS", "NO_RULE_REF", "FAKE_RULE_REF",
                    "REQ_BASIS_UNVERIFIED"):
            self.assertNotIn(bad, codes)


class SqlBasisSchemaTest(unittest.TestCase):
    def test_old_sql_scripts_gets_basis_column(self):
        eng = _mem_engine()
        with eng.begin() as conn:
            conn.execute(text("ALTER TABLE sql_scripts DROP COLUMN basis"))
        with mock.patch.object(appdb, "engine", eng):
            appdb.init_db()
        with eng.connect() as conn:
            have = {r[1] for r in conn.execute(text("PRAGMA table_info(sql_scripts)"))}
        self.assertIn("basis", have)
        eng.dispose()


class GenSqlBasisEndToEndTest(unittest.TestCase):
    def test_gen_sql_mock_persists_basis(self):
        from app import pipeline
        from app.models import FunctionPoint, Project, TestCase
        db = _mem_session()
        try:
            p = Project(name="依据", req_text="字段 ID 不得为空。",
                        ddl_text="CREATE TABLE T (ID NUMBER NOT NULL, AMT NUMBER);",
                        llm_mode="mock", readonly_mode=True, dialect="oracle")
            db.add(p)
            db.flush()
            fp = FunctionPoint(project_id=p.id, seq=1, name="非空检查",
                               dtu_type="clean", source_tables=["T"],
                               target_table="T", source_quote="字段 ID 不得为空。",
                               logic_summary="")
            db.add(fp)
            db.flush()
            tc = TestCase(project_id=p.id, point_id=fp.id, seq=1,
                          case_code="TC-001", title="ID 非空",
                          dimension="not_null", assertion_kind="not_null",
                          expected_desc="空值条数应为 0", expected_value="0",
                          value_basis="from_rules")
            db.add(tc)
            db.commit()
            res = pipeline.gen_sql(db, p)
            self.assertTrue(res.ok, res.message)
            sc = db.scalars(select(SqlScript)).first()
            self.assertIsNotNone(sc)
            self.assertTrue((sc.basis or "").strip())
            out = audit.audit_project(p, db=db)
            sql_codes = {f.code for f in out.findings if f.scope == "sql"}
            self.assertFalse(
                sql_codes & {"NO_SQL_BASIS", "NO_RULE_REF", "FAKE_RULE_REF"})
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
