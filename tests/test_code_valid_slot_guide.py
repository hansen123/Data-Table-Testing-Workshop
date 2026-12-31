from __future__ import annotations

import unittest

from app import case_rules


class SlotSqlGuideTest(unittest.TestCase):
    def test_slot_sql_guide_for_code_valid(self):
        guide = case_rules.slot_sql_guide("rule.code_valid")
        self.assertIn("rule.code_valid", guide)
        self.assertIn("STD_CODEVL", guide)
        self.assertIn("禁止", guide)
        self.assertEqual(case_rules.slot_sql_guide("rule.pk_unique"), "")
        self.assertEqual(case_rules.slot_sql_guide(""), "")
        self.assertEqual(case_rules.slot_sql_guide(None), "")


if __name__ == "__main__":
    unittest.main()
