from __future__ import annotations

import unittest
from types import SimpleNamespace

from app import slots
from app.pipeline import _fit_slot_cases, _slot_retry_note
from app.prompts.gen_cases import build as build_prompt


def _fp(dtu="filter", text="保留统计当日、客户类型为对公、额度状态可用"):
    return SimpleNamespace(name="测试点", dtu_type=dtu, logic_summary=text,
                           source_quote=text, source_tables=["T"],
                           target_table="", module="m", assertion_hints=["count"])


class SlotBuildTest(unittest.TestCase):
    def test_filter_slots_split_date_and_condition(self):
        keys = [s.key for s in slots.build_slots(_fp(), readonly=True)]
        self.assertEqual(keys, ["domain", "not_null",
                                "post_filter.date", "post_filter.condition"])

    def test_filter_without_condition_has_one_post_filter(self):
        keys = [s.key for s in slots.build_slots(
            _fp(text="保留 ETL_DATE 等于统计当日"), readonly=True)]
        self.assertIn("post_filter.date", keys)
        self.assertNotIn("post_filter.condition", keys)

    def test_derive_direction_has_two_slots_and_unique_when_dedup(self):
        keys = [s.key for s in slots.build_slots(
            _fp("derive", "按客户编号去重统计，标记为是"), readonly=True)]
        self.assertIn("direction.missing", keys)
        self.assertIn("direction.orphan", keys)
        self.assertIn("unique", keys)
        self.assertEqual(len(keys), 5)

    def test_derive_without_dedup_has_no_unique(self):
        keys = [s.key for s in slots.build_slots(
            _fp("derive", "存在记录则标记为是"), readonly=True)]
        self.assertNotIn("unique", keys)
        self.assertEqual(len(keys), 4)

    def test_fallback_case_is_deterministic(self):
        slot = slots.build_slots(_fp(), readonly=True)[0]
        c = slots.fallback_case(_fp(), slot)
        self.assertEqual(c["slot"], slot.key)
        self.assertEqual(c["dimension"], slot.dimension)
        self.assertEqual(c["assertion_kind"], slot.assertion_kind)
        self.assertTrue(c["title"])


class SlotFitTest(unittest.TestCase):
    def setUp(self):
        self.fp = _fp()
        self.slots = slots.build_slots(self.fp, readonly=True)

    def test_fit_maps_direction_and_post_filter_and_drops_extra(self):
        cases = [
            {"title": "源表有但目标未标记", "dimension": "direction",
             "assertion_kind": "compare"},
            {"title": "源表无但目标已标记", "dimension": "direction",
             "assertion_kind": "compare"},
            {"title": "统计当日残留", "dimension": "post_filter",
             "assertion_kind": "domain"},
            {"title": "条件残留", "dimension": "post_filter",
             "assertion_kind": "count"},
            {"title": "整表条数", "dimension": "normal", "assertion_kind": "count"},
        ]
        out, missing, dropped, merged = _fit_slot_cases(cases, self.slots)
        self.assertEqual([c["slot"] for c in out],
                         ["post_filter.date", "post_filter.condition"])
        self.assertEqual([s.key for s in missing], ["domain", "not_null"])
        self.assertEqual(dropped, 3)   # 两个 direction 没有对应槽位 + normal
        self.assertEqual(merged, 0)

    def test_fit_prefers_better_duplicate(self):
        a = {"title": "码值越界", "dimension": "domain", "assertion_kind": "domain",
             "value_basis": "model_inferred", "priority": "P2",
             "expected_desc": "x"}
        b = {"title": "码值越界", "dimension": "domain", "assertion_kind": "domain",
             "value_basis": "from_requirement", "priority": "P0",
             "expected_desc": "y"}
        out, missing, dropped, merged = _fit_slot_cases([a, b], self.slots)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["value_basis"], "from_requirement")
        self.assertEqual(merged, 1)

    def test_prompt_contains_slot_contract(self):
        fp = {"name": "测试点", "dtu_type": "filter", "source_tables": ["T"],
              "target_table": "", "logic_summary": "条件", "assertion_hints": ["count"]}
        system, user = build_prompt(
            fp, "CREATE TABLE T(ID INT)", ["domain", "not_null", "post_filter"],
            "", True, slots=self.slots)
        for s in self.slots:
            self.assertIn(s.key, user)
            self.assertIn(s.expected_desc, user)
        self.assertIn('"slot"', user)
        self.assertIn(f"恰好 {len(self.slots)} 条", user)


class SlotToleranceTest(unittest.TestCase):
    def _row_count_slot(self):
        return slots.CaseSlot(
            "rule.row_count", "reconcile", "reconcile", "内置规则—数据量核对",
            "按内置规则「数据量核对」核查：标准层数据去重后条数和源表全量层数据条数差值<=1时通过",
            "两侧差额绝对值 ≤ 1 时通过（期望值执行时取源侧实时条数）", "0", "P0",
            tol_type="abs", tol_value=1.0)

    def test_fallback_and_fit_carry_slot_tolerance(self):
        s = self._row_count_slot()
        fb = slots.fallback_case(_fp("clean"), s)
        self.assertEqual(fb["tolerance_type"], "abs")
        self.assertEqual(fb["tolerance_value"], 1.0)
        self.assertEqual(fb["expected_value"], "")
        out, missing, _, _ = _fit_slot_cases(
            [{"title": "标准层去重条数与源表一致", "dimension": "reconcile",
              "assertion_kind": "reconcile"}], [s])
        self.assertEqual(out[0]["slot"], "rule.row_count")
        self.assertEqual((out[0]["tolerance_type"], out[0]["tolerance_value"]), ("abs", 1.0))

    def test_plain_slot_clears_model_supplied_tolerance(self):
        fp = _fp("filter", "保留统计当日")
        ss = slots.build_slots(fp, readonly=True)
        out, _, _, _ = _fit_slot_cases(
            [{"title": "码值越界", "dimension": "domain", "assertion_kind": "domain",
              "tolerance_type": "rel", "tolerance_value": 0.5}], ss)
        self.assertEqual(out[0]["slot"], "domain")
        self.assertEqual((out[0]["tolerance_type"], out[0]["tolerance_value"]), ("", 0.0))

    def test_case_tolerance_prefers_slot_and_respects_readonly(self):
        from app.pipeline import _case_tolerance
        from app.tolerance import Tolerance
        pt = Tolerance("rel", 0.001)
        row = {"tolerance_type": "abs", "tolerance_value": 1.0}
        tol = _case_tolerance(row, "reconcile", pt, True)
        self.assertEqual((tol.type, tol.value), ("abs", 1.0))
        self.assertEqual(tol.sql_condition("t.actual", "t.expected"),
                         "ABS(t.actual - t.expected) <= 1")
        self.assertTrue(tol.judge(183995, 183994)[0])
        self.assertFalse(tol.judge(183995, 183993)[0])
        tol2 = _case_tolerance({}, "reconcile", pt, True)
        self.assertEqual((tol2.type, tol2.value), ("rel", 0.001))
        tol3 = _case_tolerance(row, "reconcile", pt, False)
        self.assertEqual((tol3.type, tol3.value), ("rel", 0.001))


class SlotContextTest(unittest.TestCase):
    def test_code_valid_slot_gets_dictionary_table_ddl(self):
        from app import ddl, pipeline
        ddl_text = (
            "CREATE TABLE SDM_T (APLY_RUNG_NO VARCHAR(20), CERT_TP_CODE VARCHAR(5));\n"
            "CREATE TABLE WDM_S (SERIALNO VARCHAR(20), CERTTYPE VARCHAR(20));\n"
            "CREATE TABLE WDM_DICT (JOB_NAME VARCHAR(64), ORIG_CODEVL VARCHAR(64),"
            " STD_CODEVL VARCHAR(64));\n"
        )
        proj = SimpleNamespace(ddl_text=ddl_text)
        fp = SimpleNamespace(target_table="SDM_T", source_tables=["WDM_S"])
        tables = ddl.parse_ddl(ddl_text)
        ctx, _ = pipeline._point_context(proj, fp, tables, "", slot="rule.code_valid")
        self.assertIn("WDM_DICT", ctx)
        self.assertIn("STD_CODEVL", ctx)
        plain, _ = pipeline._point_context(proj, fp, tables, "")
        self.assertNotIn("WDM_DICT", plain)


if __name__ == "__main__":
    unittest.main()
