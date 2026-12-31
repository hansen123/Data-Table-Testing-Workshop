from __future__ import annotations

import unittest

from app import kinds, schema_probe, sqlgen
from app.ddl import Column, Table
from app.pipeline import _alias, _BASIS_ALIASES, _DTU_ALIASES, _KIND_ALIASES
from app.tolerance import EXACT_KINDS, default_for


def _table(cols, name="T"):
    return Table(schema="", name=name, columns=cols)


def _col(name, kind="string", **kw):
    raw = {"string": "VARCHAR2(20)", "date": "DATE", "number": "NUMBER(18,2)"}[kind]
    return Column(name=name, type_raw=raw, kind=kind, **kw)


class KindsTest(unittest.TestCase):
    def test_every_kind_has_label_and_suggestion(self):
        for code, spec in kinds.KINDS.items():
            self.assertTrue(spec.label, code)
            self.assertTrue(spec.suggestion, code)
            self.assertEqual(spec.code, code)

    def test_coverage_is_registered(self):
        self.assertIn("coverage", kinds.KINDS)
        self.assertIn("coverage", kinds.LABELS)
        self.assertIn("coverage", kinds.SUGGESTIONS)
        self.assertTrue(kinds.KINDS["coverage"].exact)

    def test_exact_kinds_single_source(self):
        self.assertEqual(set(EXACT_KINDS), {k for k, v in kinds.KINDS.items() if v.exact})
        self.assertEqual(default_for("coverage").type, "exact")
        self.assertEqual(default_for("reconcile").type, "rel")

    def test_unknown_kind_falls_back(self):
        self.assertEqual(kinds.suggestion("no_such_kind"), kinds.DEFAULT_SUGGESTION)
        self.assertEqual(kinds.label("no_such_kind"), "no_such_kind")


class AliasTest(unittest.TestCase):
    def test_english_substring_not_matched(self):
        # download 不能命中 load；consume 不能命中 sum
        self.assertEqual(_alias("download", _DTU_ALIASES, "derive"), "derive")
        self.assertEqual(_alias("abnormal", _BASIS_ALIASES, "model_inferred"),
                         "model_inferred")

    def test_longest_key_wins(self):
        self.assertEqual(_alias("data_dictionary", _BASIS_ALIASES, "model_inferred"),
                         "from_dictionary")
        self.assertEqual(_alias("from_data_dictionary", _BASIS_ALIASES, "model_inferred"),
                         "from_dictionary")

    def test_chinese_phrase_last_action_wins(self):
        self.assertEqual(_alias("清洗去重", _DTU_ALIASES, "derive"), "dedup")
        self.assertEqual(_alias("去重后清洗", _DTU_ALIASES, "derive"), "clean")

    def test_exact_match(self):
        self.assertEqual(_alias("dedup", _DTU_ALIASES, "derive"), "dedup")
        self.assertEqual(_alias("唯一", _KIND_ALIASES, "count"), "unique")


class SchemaProbeTest(unittest.TestCase):
    def test_flag_col_comment_fallback(self):
        t = _table([
            _col("FLAG_VALUE", comment="是否有效标记"),
        ])
        self.assertIsNotNone(schema_probe.flag_col(t))

    def test_metric_code_searches_source_quote(self):
        fp = {"name": "打标", "logic_summary": "给客户打标",
              "source_quote": "指标英文名称：CO_CUST_GSP_ENTP_FLG"}
        self.assertEqual(schema_probe.metric_code(fp), "CO_CUST_GSP_ENTP_FLG")

    def test_timeliness_cols_accepts_from_to(self):
        t = _table([
            _col("EFF_FROM_DT", "date"),
            _col("EFF_TO", "date"),
        ])
        start, end = schema_probe.timeliness_cols(t)
        self.assertEqual((start.name, end.name), ("EFF_FROM_DT", "EFF_TO"))

    def test_primary_key_and_common_key(self):
        src = _table([_col("CUST_NO", is_pk=True)], name="SRC")
        tgt = _table([_col("CUST_NO", is_pk=True)])
        self.assertEqual(schema_probe.pk_cols(tgt)[0].name, "CUST_NO")
        self.assertEqual(schema_probe.common_key(tgt, src)[0].name, "CUST_NO")


class SqlgenTest(unittest.TestCase):
    def test_contract_wrap_uses_tolerance(self):
        from app.tolerance import Tolerance
        sql = sqlgen.contract_wrap("1", "1", "oracle", Tolerance("exact", 0))
        self.assertIn("ABS(t.actual - t.expected) = 0", sql)
        self.assertIn("FROM DUAL", sql)
        self.assertIn("AS verdict", sql)

    def test_contract_wrap_requires_tolerance(self):
        with self.assertRaises(ValueError):
            sqlgen.contract_wrap("1", "1", "oracle", None)

    def test_quote_and_literal(self):
        self.assertEqual(sqlgen.quote("acct_no", "oracle"), "ACCT_NO")
        self.assertEqual(sqlgen.quote("acct_no", "mysql"), "acct_no")
        self.assertEqual(sqlgen.literal("O'Reilly", "string", "oracle"), "'O''Reilly'")
        self.assertEqual(sqlgen.literal(3, "number", "oracle"), "3")
        self.assertEqual(sqlgen.dual("oracle"), " FROM DUAL")
        self.assertEqual(sqlgen.dual("mysql"), "")


if __name__ == "__main__":
    unittest.main()
