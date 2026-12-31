from __future__ import annotations

import unittest
from types import SimpleNamespace

from app.executor import _judge
from app.tolerance import parse


class JudgeTest(unittest.TestCase):
    tol = parse("exact", 0)

    def test_numeric_pass(self):
        self.assertEqual(_judge(3, 3, "PASS", self.tol)[0], "pass")
        self.assertEqual(_judge(3, 3, None, self.tol)[0], "pass")

    def test_numeric_fail(self):
        verdict, message, _ = _judge(4, 3, "FAIL", self.tol)
        self.assertEqual(verdict, "fail")
        self.assertIn("超出容差", message)

    def test_missing_actual_never_trusts_model_verdict(self):
        # P0：缺 actual 时不能因为 SQL 自报 PASS 就判通过
        verdict, message, _ = _judge(None, "", "PASS", self.tol)
        self.assertEqual(verdict, "error")
        self.assertIn("无法判定", message)

    def test_empty_expected_is_error_not_fail(self):
        # 之前会被判 fail，看起来像数据不符，实际是契约/回填问题
        self.assertEqual(_judge(0, "", "PASS", self.tol)[0], "error")
        self.assertEqual(_judge(1500.0, "", "PASS", self.tol)[0], "error")

    def test_sql_verdict_stricter_is_error(self):
        # SQL 判 FAIL、配置判 PASS：两侧不一致，应暴露而不是静默通过
        verdict, message, _ = _judge(3, 3, "FAIL", self.tol)
        self.assertEqual(verdict, "error")
        self.assertIn("不一致", message)

    def test_sql_verdict_looser_is_fail(self):
        # SQL 判 PASS、配置判 FAIL：以执行器为准
        verdict, message, _ = _judge(4, 3, "PASS", self.tol)
        self.assertEqual(verdict, "fail")
        self.assertIn("不一致", message)

    def test_text_comparison(self):
        self.assertEqual(_judge("PASS", "PASS", None, self.tol)[0], "pass")
        self.assertEqual(_judge("PASS", "FAIL", None, self.tol)[0], "fail")


class ConclusionTest(unittest.TestCase):
    def _concl(self, total, passed, failed, errored, skipped, rolled=True):
        from app.report import _conclusion
        run = SimpleNamespace(total=total, passed=passed, failed=failed,
                              errored=errored, skipped=skipped,
                              rolled_back=rolled)
        return _conclusion(run, SimpleNamespace(name="p"))

    def test_all_skipped_is_not_green(self):
        # P0：零证据不能输出"全部通过"
        text, level = self._concl(10, 0, 0, 0, 10)
        self.assertNotIn("全部 10 条用例通过", text)
        self.assertEqual(level, "warn")
        self.assertIn("不构成有效验收", text)

    def test_all_pass(self):
        text, level = self._concl(10, 10, 0, 0, 0)
        self.assertEqual(level, "ok")
        self.assertIn("全部 10 条用例通过", text)

    def test_partial_skip_is_warn(self):
        text, level = self._concl(10, 7, 0, 0, 3)
        self.assertEqual(level, "warn")
        self.assertIn("3", text)

    def test_failure_is_bad(self):
        text, level = self._concl(10, 7, 2, 0, 1)
        self.assertEqual(level, "bad")
        self.assertIn("2 条结果超出容差", text)
        self.assertIn("未执行", text)

    def test_all_error(self):
        text, level = self._concl(10, 0, 0, 10, 0)
        self.assertEqual(level, "bad")
        self.assertIn("全部用例执行异常", text)


if __name__ == "__main__":
    unittest.main()
