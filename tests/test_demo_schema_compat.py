"""演示库 SQLite 兼容：带分层 schema 的真实 DDL 表名要落到无 schema 的演示表。"""
from __future__ import annotations

import unittest

from app import demo


class DemoSchemaCompatTest(unittest.TestCase):
    def test_strip_schema_on_quoted_and_unquoted_table_names(self):
        sql = (
            'SELECT * FROM "SDM"."SDM_DEMO_APPLY" a '
            'JOIN "WDM.WDM_DEMO_APPLY" b ON a.etl_md5 = b.etl_md5 '
            'JOIN `WDM`.`DCTN_CODEVL_CVRSN_DEV` c ON 1 = 1 '
            'LEFT JOIN ODM.ODM_DEMO_APPLY d ON 1 = 1 '
            "WHERE a.etl_date = '20261207'"
        )
        out = demo.sqlite_compat(sql)
        self.assertIn('"SDM_DEMO_APPLY"', out)
        self.assertIn('"WDM_DEMO_APPLY"', out)
        self.assertIn('`DCTN_CODEVL_CVRSN_DEV`', out)
        self.assertIn('ODM_DEMO_APPLY', out)
        self.assertNotIn('SDM.', out)
        self.assertNotIn('WDM.', out)
        self.assertNotIn('ODM.', out)
        self.assertIn("a.etl_date = '20261207'", out)

    def test_alias_and_string_literal_not_rewritten(self):
        sql = (
            "SELECT tgt.aply_rung_no FROM \"SDM\".\"SDM_DEMO_APPLY\" tgt "
            "WHERE tgt.note = 'SDM.SDM_DEMO_APPLY'"
        )
        out = demo.sqlite_compat(sql)
        self.assertIn("tgt.aply_rung_no", out)
        self.assertIn("'SDM.SDM_DEMO_APPLY'", out)
        self.assertIn('"SDM_DEMO_APPLY"', out)

    def test_existing_oracle_compat_still_applies(self):
        out = demo.sqlite_compat(
            "SELECT NVL(a, 'x') FROM DUAL WHERE dt = DATE '2026-12-07'")
        self.assertIn("IFNULL(a, 'x')", out)
        self.assertNotIn("FROM DUAL", out)
        self.assertIn("'2026-12-07'", out)


if __name__ == "__main__":
    unittest.main()
