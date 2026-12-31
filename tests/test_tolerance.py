from __future__ import annotations

import unittest
from decimal import Decimal

from app.tolerance import Tolerance, default_for, parse, _num


class ToleranceTest(unittest.TestCase):
    def test_exact_requires_zero_diff(self):
        t = Tolerance("exact", 0.0)
        self.assertEqual(t.judge(3, 3)[0], True)
        self.assertEqual(t.judge(3, 3.0)[0], True)
        self.assertEqual(t.judge(3, 3.000001)[0], False)
        self.assertEqual(t.judge(-3, -3)[0], True)

    def test_abs_uses_inclusive_bound(self):
        t = Tolerance("abs", 0.01)
        self.assertEqual(t.judge(1.00, 1.01)[0], True)
        self.assertEqual(t.judge(1.00, 1.0101)[0], False)
        self.assertEqual(t.judge(-1.00, -1.01)[0], True)

    def test_rel_matches_sql_threshold(self):
        # SQL 与 Python 必须使用同一个阈值：|a-e| <= |e|*v + 1e-6
        t = Tolerance("rel", 0.001)
        self.assertEqual(t.judge(0.0005012, 0.0005)[0], True)   # 1.2e-6 <= 1.5e-6
        self.assertEqual(t.judge(0.0005021, 0.0005)[0], False)  # 2.1e-6 > 1.5e-6
        cond = t.sql_condition("a", "e")
        self.assertIn("1e-06", cond)
        self.assertIn("0.001", cond)

    def test_zero_expected_uses_absolute_epsilon(self):
        t = Tolerance("rel", 0.001)
        self.assertEqual(t.judge(0.0000005, 0)[0], True)
        self.assertEqual(t.judge(0.00001, 0)[0], False)

    def test_empty_and_none_are_not_comparable(self):
        t = Tolerance("exact", 0.0)
        self.assertEqual(t.judge(0, ""), (None, None))
        self.assertEqual(t.judge(None, 0), (None, None))
        self.assertEqual(t.judge("", ""), (None, None))
        self.assertEqual(t.judge("  ", "0"), (None, None))

    def test_numeric_vs_text_is_not_comparable(self):
        t = Tolerance("exact", 0.0)
        self.assertEqual(t.judge("abc", 0), (None, None))
        self.assertEqual(t.judge(0, "abc"), (None, None))
        self.assertEqual(t.judge(True, "True"), (None, None))

    def test_text_equality(self):
        t = Tolerance("exact", 0.0)
        self.assertEqual(t.judge("PASS", " PASS "), (True, None))
        self.assertEqual(t.judge("PASS", "FAIL"), (False, None))

    def test_tiny_abs_not_rounded_to_zero(self):
        self.assertEqual(_num(1e-12), "1e-12")
        t = Tolerance("abs", 1e-12)
        self.assertEqual(t.judge(1e-13, 0)[0], True)
        self.assertIn("1e-12", t.sql_condition("a", "e"))

    def test_parse_and_defaults(self):
        self.assertEqual(parse("exact", 0.01).type, "exact")
        self.assertEqual(parse("bogus", 1).type, "exact")
        self.assertEqual(parse("abs", 0).type, "exact")
        self.assertEqual(default_for("count").type, "exact")
        self.assertEqual(default_for("coverage").type, "exact")
        self.assertEqual(default_for("reconcile").type, "rel")
        self.assertEqual(default_for("numeric").type, "abs")
        self.assertEqual(default_for("numeric", Tolerance("abs", 0.5)).value, 0.01)

    def test_describe(self):
        self.assertEqual(Tolerance("exact", 0).short(), "精确")
        self.assertIn("0.01", Tolerance("abs", 0.01).short())
        self.assertIn("%", Tolerance("rel", 0.001).short())


if __name__ == "__main__":
    unittest.main()
