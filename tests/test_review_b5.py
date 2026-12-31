"""B5 回归：事实源唯一与交付安全（A6/A7/A8/A9/A10/C13/C14）。"""
from __future__ import annotations

import inspect
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app import deliver, report, slots
from app.config import SecretBox, SecretStorageUnavailable
from app.labels import DTU_LABELS
from app.prompts import gen_sql
from app.tolerance import Tolerance


def _fp(dtu="derive", text="按客户号去重后一客一行"):
    return SimpleNamespace(name="测试点", dtu_type=dtu, logic_summary=text,
                           source_quote=text, source_tables=["T"],
                           target_table="", module="m", assertion_hints=["count"])


def _proj(title="普通标题", expected="3", basis="from_dictionary"):
    c = SimpleNamespace(case_code="C001", title=title, dimension="unique",
                        assertion_kind="unique", tolerance_type="exact",
                        tolerance_value=0.0, expected_value=expected,
                        expected_desc="重复键应为 0", value_basis=basis,
                        priority="P1")
    fp = SimpleNamespace(name="功能点", source_tables=["T1"],
                         target_table="T2", cases=[c])
    return SimpleNamespace(points=[fp])


class DedupKeywordTest(unittest.TestCase):
    """A6：slots 的去重关键词与 pipeline 对齐，「一客一行」也要出唯一槽。"""

    def test_yi_ke_yi_xing_triggers_unique_slot(self):
        keys = [s.key for s in slots.build_slots(_fp(), readonly=True)]
        self.assertIn("unique", keys)

    def test_no_dedup_keyword_no_unique_slot(self):
        keys = [s.key for s in slots.build_slots(
            _fp(text="按客户号汇总金额"), readonly=True)]
        self.assertNotIn("unique", keys)


class BasisLabelTest(unittest.TestCase):
    """A7：交付 CSV 的依据列认得 from_dictionary。"""

    def test_cases_csv_labels_dictionary_basis(self):
        out = deliver._cases_csv(_proj(basis="from_dictionary"))
        self.assertIn("数据字典", out)
        self.assertNotIn("未标注", out)


class TolInterpolationTest(unittest.TestCase):
    """A8：提示词里的容差占位符必须被实际容差替换。"""

    def test_system_contains_real_tolerance(self):
        system, _user = gen_sql.build(
            case={}, fp={}, ddl_text="CREATE TABLE T(a INT)", rule_card="",
            dialect_code="oracle", tol=Tolerance("abs", 0.01))
        self.assertNotIn("{tol_desc}", system)
        self.assertIn("0.01", system)

    def test_readonly_rules_appended(self):
        system, _user = gen_sql.build(
            case={}, fp={}, ddl_text="", rule_card="",
            dialect_code="oracle", readonly=True)
        self.assertIn("只读模式 · 最高优先级", system)


class ReportToleranceFootnoteTest(unittest.TestCase):
    """A9：两份页脚不再宣称全部精确匹配；总览按用例展示容差。"""

    def test_both_footers_use_accurate_wording(self):
        src = inspect.getsource(report)
        self.assertEqual(src.count("容差规则：条数 / 唯一性"), 2)
        self.assertIn("勾稽 / 精度类按各用例设定的容差判定", src)

    def test_overview_shows_per_case_tolerance(self):
        row = dict(verdict="fail", case_code="C001", task="任务", title="标题",
                   test_point="点", point="功能点", sql="SELECT 1",
                   expected="100", tol="绝对容差 0.01", actual="99",
                   diff="1", message="", report="R1")
        html = report._overview_html([row], with_report=True)
        self.assertIn("绝对容差 0.01", html)


class MetaDtuSingleSourceTest(unittest.TestCase):
    """A10：/api/meta 的 dtu_types 与 labels.DTU_LABELS 同源。"""

    def test_meta_dtu_types_match_labels(self):
        from app.main import meta
        m = meta()
        self.assertEqual(m["dtu_types"],
                         [{"code": k, "label": v} for k, v in DTU_LABELS.items()])


class CsvFormulaInjectionTest(unittest.TestCase):
    """C13：交付 CSV 的不可信字段要有公式注入前缀转义。"""

    def test_guard_prefixes_dangerous_leads(self):
        for lead in ("=", "+", "-", "@"):
            self.assertEqual(deliver._csv_safe(lead + "cmd"), "'" + lead + "cmd")
        self.assertEqual(deliver._csv_safe("正常文本"), "正常文本")
        self.assertEqual(deliver._csv_safe(None), "")

    def test_cases_csv_escapes_title_and_expected(self):
        out = deliver._cases_csv(_proj(title='=HYPERLINK("http://x")',
                                       expected="=1+1"))
        self.assertIn("'=HYPERLINK", out)
        self.assertIn("'=1+1", out)

    def test_result_template_escapes_expected(self):
        out = deliver._result_template(_proj(expected="=1+1"))
        self.assertIn("'=1+1", out)


class SecretNoPlaintextTest(unittest.TestCase):
    """C14：缺 cryptography 时拒绝落库，不再 plain:: 明文；历史明文仍可读。"""

    def test_encrypt_refuses_without_fernet(self):
        with tempfile.TemporaryDirectory() as d:
            box = SecretBox(Path(d) / ".key")
            box._multi = None
            with self.assertRaises(SecretStorageUnavailable):
                box.encrypt("sk-secret")
            self.assertEqual(box.encrypt(""), "")

    def test_legacy_plaintext_still_readable(self):
        with tempfile.TemporaryDirectory() as d:
            box = SecretBox(Path(d) / ".key")
            box._multi = None
            self.assertEqual(box.decrypt("plain::old-key"), "old-key")

    def test_roundtrip_with_fernet(self):
        with tempfile.TemporaryDirectory() as d:
            box = SecretBox(Path(d) / ".key")
            if not box.available:
                self.skipTest("cryptography 未安装")
            token = box.encrypt("sk-secret")
            self.assertTrue(token.startswith("enc::"))
            self.assertEqual(box.decrypt(token), "sk-secret")


if __name__ == "__main__":
    unittest.main()