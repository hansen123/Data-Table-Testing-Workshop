"""真实 Hive/Inceptor 建表语句与参考附件 ingest 回归。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app import ddl, ingest

HIVE_DDL = """--WDM.DCTN_CODEVL_CVRSN_DEV
CREATE TABLE `WDM.DCTN_CODEVL_CVRSN_DEV`(
  `etl_md5` string DEFAULT NULL COMMENT 'MD5值', 
  `codevl_mppn_grpno` string DEFAULT NULL COMMENT '码值映射组编号', 
  `std_codevl` string DEFAULT NULL COMMENT '标准码值'
)
COMMENT '标准层开发态码值映射表'
PARTITIONED BY ( 
  `job_name` string) 
ROW FORMAT SERDE 
  'io.transwarp.inceptor.memstore2.LazySimpleSerDeWrapper' 
STORED BY 'x';

--SDM_DEMO_APPLY
CREATE TABLE `SDM.SDM_DEMO_APPLY`(
  `etl_md5` varchar(64) DEFAULT NULL COMMENT 'MD5值', 
  `aply_rung_no` varchar(150) DEFAULT NULL COMMENT '申请流水号',
  PRIMARY KEY (`etl_md5`)
)
COMMENT '演示申请（新表）';

--WDM.WDM_DEMO_APPLY
CREATE VIEW `WDM.WDM_DEMO_APPLY` AS SELECT `chain_md5` AS `etl_md5`, `_c1` AS `serialno`, trim(`CUSTOMERNAME`) AS `cust_nm`, CASE WHEN `a` = 'x,y' THEN 'p' ELSE 'q' END AS `flag` FROM (SELECT CHAIN_MD5, _c1, CUSTOMERNAME, a FROM `ODM`.`ODM_DEMO_APPLY`) t;
"""


class HiveDdlParseTest(unittest.TestCase):
    def test_backticked_tables_columns_and_hive_comment(self):
        tables = {t.full_name: t for t in ddl.parse_ddl(HIVE_DDL)}
        self.assertIn("WDM.DCTN_CODEVL_CVRSN_DEV", tables)
        self.assertIn("SDM.SDM_DEMO_APPLY", tables)
        t = tables["WDM.DCTN_CODEVL_CVRSN_DEV"]
        self.assertEqual(t.schema, "WDM")
        self.assertEqual(t.name, "DCTN_CODEVL_CVRSN_DEV")
        self.assertEqual([c.name for c in t.columns],
                         ["etl_md5", "codevl_mppn_grpno", "std_codevl"])
        self.assertEqual(t.columns[0].comment, "MD5值")
        self.assertEqual(t.columns[0].kind, "string")
        self.assertEqual(t.comment, "标准层开发态码值映射表")
        self.assertEqual(t.partitioned_by, ["job_name"])

        s = tables["SDM.SDM_DEMO_APPLY"]
        self.assertEqual([c.name for c in s.columns], ["etl_md5", "aply_rung_no"])
        self.assertEqual(s.columns[0].type_raw, "varchar(64)")
        self.assertEqual(s.primary_key, ["etl_md5"])
        self.assertTrue(s.columns[0].is_pk)
        self.assertEqual(s.comment, "演示申请（新表）")

    def test_create_view_alias_columns(self):
        tables = {t.full_name: t for t in ddl.parse_ddl(HIVE_DDL)}
        v = tables.get("WDM.WDM_DEMO_APPLY")
        self.assertIsNotNone(v)
        self.assertEqual([c.name for c in v.columns],
                         ["etl_md5", "serialno", "cust_nm", "flag"])

    def test_extract_for_matches_backticked_table_and_view(self):
        chunk = ddl.extract_for(HIVE_DDL, ["WDM.DCTN_CODEVL_CVRSN_DEV"],
                                max_chars=5000)
        self.assertIn("DCTN_CODEVL_CVRSN_DEV", chunk)
        self.assertIn("std_codevl", chunk)
        self.assertNotIn("SDM_DEMO_APPLY", chunk)
        vchunk = ddl.extract_for(HIVE_DDL, ["WDM.WDM_DEMO_APPLY"],
                                 max_chars=5000)
        self.assertIn("CREATE VIEW", vchunk)
        self.assertIn("cust_nm", vchunk)


class SqlAndReferenceIngestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_sql_file_comment_header_not_requirement(self):
        p = self.dir / "建表语句.sql"
        p.write_text(HIVE_DDL, encoding="utf-8")
        r = ingest.ingest(p, "建表语句.sql")
        self.assertTrue(r.ok, r.warnings)
        self.assertIn("CREATE TABLE", r.ddl_text)
        self.assertEqual((r.req_text or "").strip(), "")
        self.assertFalse(any("章节识别结果异常" in w for w in r.warnings),
                         r.warnings)
        merged = ingest.merge_parsed([("建表语句.sql", r)])
        self.assertEqual(merged["req_text"], "")
        self.assertIn("CREATE TABLE", merged["ddl_text"])

    def test_huge_table_is_not_poured_into_requirement_text(self):
        rows = ["作业名称,源表,目标表,加工规则"]
        rows += [f"JOB_{i},SRC_{i},TGT_{i},字段映射说明 {i}"
                 for i in range(ingest._MAX_FLAT_ROWS_FOR_REQ + 1)]
        p = self.dir / "SDM码值映射.csv"
        p.write_text("\n".join(rows) + "\n", encoding="utf-8")
        r = ingest.ingest(p, "SDM码值映射.csv")
        self.assertTrue(r.ok, r.warnings)
        self.assertEqual((r.req_text or "").strip(), "")
        self.assertTrue(any("未并入需求正文" in w for w in r.warnings),
                        r.warnings)


if __name__ == "__main__":
    unittest.main()
