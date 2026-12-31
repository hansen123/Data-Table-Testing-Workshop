from __future__ import annotations

import unittest

from app import outcome


class OutcomeTest(unittest.TestCase):
    def test_all_pass_is_ok(self):
        self.assertTrue(outcome.is_complete(10, 10, 0, 0, 0))
        self.assertEqual(outcome.exit_code(10, 10, 0, 0, 0), outcome.EXIT_OK)

    def test_all_skipped_is_incomplete_not_ok(self):
        # P0：全部 skip 不能算通过，也不能返回退出码 0
        self.assertFalse(outcome.is_complete(10, 0, 0, 0, 10))
        self.assertEqual(outcome.exit_code(10, 0, 0, 0, 10), outcome.EXIT_INCOMPLETE)

    def test_partial_skip_is_incomplete(self):
        self.assertEqual(outcome.exit_code(10, 7, 0, 0, 3), outcome.EXIT_INCOMPLETE)

    def test_failed_beats_incomplete(self):
        self.assertEqual(outcome.exit_code(10, 7, 2, 0, 1), outcome.EXIT_FAILED)

    def test_errored_beats_failed(self):
        self.assertEqual(outcome.exit_code(10, 5, 2, 3, 0), outcome.EXIT_ERROR)

    def test_zero_total_is_incomplete(self):
        self.assertEqual(outcome.exit_code(0, 0, 0, 0, 0), outcome.EXIT_INCOMPLETE)

    def test_worst_code_uses_business_severity(self):
        # 4(未完成) 比 1(失败) 数值大，但业务上失败更严重
        self.assertEqual(outcome.worst_code([outcome.EXIT_OK, outcome.EXIT_INCOMPLETE]),
                         outcome.EXIT_INCOMPLETE)
        self.assertEqual(outcome.worst_code([outcome.EXIT_INCOMPLETE, outcome.EXIT_FAILED]),
                         outcome.EXIT_FAILED)
        self.assertEqual(outcome.worst_code([outcome.EXIT_FAILED, outcome.EXIT_ERROR]),
                         outcome.EXIT_ERROR)

    def test_incomplete_note_mentions_missing(self):
        note = outcome.incomplete_note(10, 3, 0, 0, 7)
        self.assertIn("10", note)
        self.assertIn("7", note)
        self.assertEqual(outcome.incomplete_note(10, 10, 0, 0, 0), "")


if __name__ == "__main__":
    unittest.main()
