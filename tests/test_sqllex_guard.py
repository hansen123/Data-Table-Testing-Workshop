from __future__ import annotations

import unittest

from app import audit, readonly_sql, sqlguard, sqllex


class SqlLexTest(unittest.TestCase):
    def test_strings_and_comments_are_removed(self):
        code = sqllex.code_only("SELECT '--' AS x -- DROP TABLE t\nFROM t /* DELETE */")
        self.assertNotIn("DROP", code)
        self.assertNotIn("DELETE", code)

    def test_dollar_quote_is_not_code(self):
        self.assertEqual(readonly_sql.find_forbidden(
            "SELECT $$ SET $$ AS s", "postgresql"), [])
        self.assertEqual(readonly_sql.find_forbidden(
            "SELECT $x$ DELETE $x$ AS s", "postgresql"), [])

    def test_backslash_escape_is_not_code(self):
        self.assertEqual(readonly_sql.find_forbidden(
            "SELECT 'it\\'s SET' AS s", "mysql"), [])

    def test_column_names_not_misdetected(self):
        self.assertEqual(readonly_sql.find_forbidden(
            "SELECT SET_CD, UPDATE_TIME FROM T"), [])

    def test_real_delete_after_string_is_found(self):
        self.assertEqual(readonly_sql.find_forbidden(
            "SELECT '--' AS X FROM T; DELETE FROM T"), ["DELETE"])

    def test_split_keeps_dollar_body_and_skips_semicolons(self):
        stmts = sqllex.split_statements(
            "CREATE FUNCTION f() RETURNS void AS $$ BEGIN; DELETE FROM t; END $$ LANGUAGE plpgsql;"
            " SELECT 1", "postgresql")
        self.assertEqual(len(stmts), 2)
        self.assertIn("DELETE FROM t", stmts[0])
        self.assertIn("$$", stmts[0])
        self.assertEqual(stmts[1], "SELECT 1")

    def test_tables_in_sql_handles_quotes_and_cte(self):
        got = sqllex.tables_in_sql(
            'WITH base AS (SELECT * FROM "ODS_A") '
            'SELECT * FROM base JOIN `DWD_B` b ON 1=1')
        self.assertEqual(got, {"ODS_A", "DWD_B"})

    def test_tables_in_sql_skips_table_function_and_dual(self):
        got = sqllex.tables_in_sql(
            "SELECT * FROM TABLE(fn(1)) JOIN DUAL d ON 1=1")
        self.assertEqual(got, set())

    def test_first_keyword(self):
        self.assertEqual(sqllex.first_keyword("  select * from t"), "SELECT")
        self.assertEqual(sqllex.first_keyword("-- c\nDELETE FROM t"), "DELETE")
        self.assertEqual(sqllex.first_keyword(""), "")


class FetchFirstNoiseTest(unittest.TestCase):
    """FETCH FIRST 子句不该被审计报成「DDL 中不存在的标识符」（2026-11-30 挂账，方案 A）。"""

    SCHEMA = {"DWD_X": {"CUST_NO", "TOTAL_BAL"}}

    def suspects(self, sql):
        return audit.columns_in_sql(sql, self.SCHEMA)[1]

    def test_fetch_first_rows_only_clean(self):
        self.assertEqual(self.suspects(
            "SELECT CUST_NO FROM DWD_X ORDER BY TOTAL_BAL DESC "
            "FETCH FIRST 5 ROWS ONLY"), set())

    def test_fetch_next_and_percent_clean(self):
        self.assertEqual(self.suspects(
            "SELECT CUST_NO FROM DWD_X FETCH NEXT 10 ROWS ONLY"), set())
        self.assertEqual(self.suspects(
            "SELECT CUST_NO FROM DWD_X FETCH FIRST 20 PERCENT ROWS ONLY"), set())

    def test_with_ties_clean(self):
        self.assertEqual(self.suspects(
            "SELECT CUST_NO FROM DWD_X ORDER BY TOTAL_BAL DESC "
            "FETCH FIRST 3 ROWS WITH TIES"), set())

    def test_fake_column_still_caught(self):
        self.assertEqual(self.suspects(
            "SELECT FAKE_COL FROM DWD_X FETCH FIRST 5 ROWS ONLY"), {"FAKE_COL"})

    def test_known_columns_still_recognized(self):
        known = audit.columns_in_sql(
            "SELECT CUST_NO, TOTAL_BAL FROM DWD_X FETCH FIRST 5 ROWS ONLY",
            self.SCHEMA)[0]
        self.assertEqual(known, {"CUST_NO", "TOTAL_BAL"})


class QuotedTableNoiseTest(unittest.TestCase):
    """带引号的表名不该被审计报成「DDL 中不存在的标识符」（TC-012 立案）。"""

    SCHEMA = {"DWD_CUST_ACCT_SUM": {"DT", "CUST_NO"}}

    def suspects(self, sql):
        return audit.columns_in_sql(sql, self.SCHEMA)[1]

    def test_quoted_from_table_clean(self):
        self.assertEqual(self.suspects(
            'SELECT "DT" FROM "DWD_CUST_ACCT_SUM" WHERE "DT" = 1'), set())

    def test_tc012_assert_shape_clean(self):
        sql = ('SELECT t.actual, t.expected, CASE WHEN ABS(t.actual - t.expected) = 0 '
               "THEN 'PASS' ELSE 'FAIL' END AS verdict FROM ("
               'SELECT (SELECT COUNT(*) FROM "DWD_CUST_ACCT_SUM" '
               "WHERE \"DT\" = '20241121') AS actual, (0) AS expected) t")
        self.assertEqual(self.suspects(sql), set())

    def test_schema_qualified_quoted_clean(self):
        self.assertEqual(self.suspects(
            'SELECT "DT" FROM "SCH"."DWD_CUST_ACCT_SUM"'), set())

    def test_quoted_insert_into_target_clean(self):
        self.assertEqual(self.suspects(
            'INSERT INTO "DWD_CUST_ACCT_SUM" ("CUST_NO") VALUES (\'1\')'), set())
        self.assertEqual(self.suspects(
            "INSERT INTO DWD_CUST_ACCT_SUM (CUST_NO) VALUES ('1')"), set())

    def test_fake_column_still_caught_with_quoted_table(self):
        self.assertEqual(self.suspects(
            'SELECT FAKE_COL FROM "DWD_CUST_ACCT_SUM"'), {"FAKE_COL"})


class GuardPolicyTest(unittest.TestCase):
    def assert_blocked(self, sql, **kw):
        self.assertTrue(sqlguard.inspect(sql, **kw).blocked, sql)

    def assert_allowed(self, sql, **kw):
        self.assertFalse(sqlguard.inspect(sql, **kw).blocked, sql)

    def test_ddl_blocked_by_default(self):
        self.assert_blocked("DROP TABLE T")
        self.assert_blocked("ALTER TABLE T DROP COLUMN C")
        self.assert_blocked("CREATE OR REPLACE PROCEDURE P AS BEGIN NULL; END;")
        self.assert_blocked("TRUNCATE TABLE T")

    def test_ddl_allowed_explicitly_but_drop_table_needs_both(self):
        self.assert_allowed("ALTER TABLE T DROP COLUMN C", allow_ddl=True)
        self.assert_blocked("DROP TABLE T", allow_ddl=True)
        self.assert_allowed("DROP TABLE T", allow_ddl=True, allow_drop_table=True)

    def test_ddl_warning_when_allowed(self):
        g = sqlguard.inspect("DROP TABLE T", allow_ddl=True, allow_drop_table=True)
        self.assertTrue(any("DROP TABLE" in w for w in g.warnings))

    def test_unconditional_delete_forms(self):
        self.assert_blocked("DELETE FROM T")
        self.assert_blocked("DELETE t1 FROM t1, t2")
        self.assert_blocked("DELETE FROM T WHERE 1=1")
        self.assert_blocked("DELETE FROM T WHERE 1 = 1;")
        self.assert_allowed("DELETE FROM T WHERE ID=1")

    def test_unconditional_update(self):
        self.assert_blocked("UPDATE T SET A=1")
        self.assert_blocked("UPDATE T SET A=1 WHERE TRUE")
        self.assert_allowed("UPDATE T SET A=1 WHERE ID=1")

    def test_readonly_blocks_cte_delete(self):
        self.assert_blocked(
            "WITH x AS (SELECT 1 a FROM DUAL) DELETE FROM T", readonly=True)
        self.assert_allowed("WITH x AS (SELECT 1 a FROM DUAL) SELECT * FROM x",
                            readonly=True)

    def test_select_into_blocked(self):
        self.assert_blocked("SELECT * INTO T2 FROM T")
        self.assert_allowed("SELECT * INTO T2 FROM T", allow_ddl=True)

    def test_dml_policy(self):
        self.assert_blocked("INSERT INTO T VALUES (1)", allow_dml=False)
        self.assert_allowed("INSERT INTO T VALUES (1)")

    def test_duplicate_reasons_are_deduped(self):
        g = sqlguard.inspect("DELETE FROM T")
        self.assertEqual(len(g.reasons), len(set(g.reasons)))

    def test_dsn_host_whitelist(self):
        self.assertTrue(sqlguard.check_dsn_host(
            "oracle+oracledb://u:p@localhost:1521/?service_name=X", [])[0])
        self.assertTrue(sqlguard.check_dsn_host(
            "mysql+pymysql://u:p@10.0.0.5:3306/db", ["10.0.0.5"])[0])
        self.assertFalse(sqlguard.check_dsn_host(
            "mysql+pymysql://u:p@evil.example:3306/db", ["10.0.0.5"])[0])


if __name__ == "__main__":
    unittest.main()
