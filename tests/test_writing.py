from __future__ import annotations

import unittest

from app.writing import tidy


class TidyTest(unittest.TestCase):
    def test_zero_notation_unified(self):
        self.assertEqual(tidy("空值条数为零"), "空值条数为 0")
        self.assertEqual(tidy("重复组数等于0"), "重复组数为 0")
        self.assertEqual(tidy("越界条数为0"), "越界条数为 0")
        self.assertEqual(tidy("差额为 0"), "差额为 0")
        self.assertEqual(tidy("差值等于 0"), "差值为 0")

    def test_zero_notation_keeps_decimals_and_sql(self):
        self.assertEqual(tidy("条数为 0.5"), "条数为 0.5")
        self.assertEqual(tidy("BAL=0 的账户"), "BAL=0 的账户")
        self.assertEqual(tidy("STAT_CD='0'"), "STAT_CD='0'")

    def test_machine_tone_cleaned(self):
        self.assertEqual(tidy("核查口径：销户账户不计入汇总"), "销户账户不计入汇总")
        self.assertEqual(tidy("源表 → 目标表"), "源表，目标表")
        self.assertEqual(tidy("**余额**合计`TOTAL_BAL`"), "余额合计TOTAL_BAL")
        self.assertEqual(tidy("差额不为 0；任一不为 0 即判定失败"), "差额不为 0")

    def test_meaning_and_length_not_sacrificed(self):
        s = "保留账户的账户号、状态码、余额空值条数为 0；出现一条即不合格"
        self.assertEqual(tidy(s), s)
        long = "目标表有、源表 ODS_ACCT 无对应 CUST_NO 与 DT 的汇总行条数等于 0"
        self.assertEqual(tidy(long),
                         "目标表有、源表 ODS_ACCT 无对应 CUST_NO 与 DT 的汇总行条数为 0")

    def test_empty_and_none(self):
        self.assertEqual(tidy(""), "")
        self.assertEqual(tidy(None), "")


if __name__ == "__main__":
    unittest.main()