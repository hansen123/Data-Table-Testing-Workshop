"""需求输入支持 CSV：字段元数据 CSV 反推 DDL，需求表 CSV 拍平成正文，编码兜底。"""
from __future__ import annotations

import io
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import ingest

ROOT = Path(__file__).resolve().parent.parent


class CsvIngestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, name: str, content: str, encoding: str = "utf-8") -> Path:
        p = self.dir / name
        p.write_bytes(content.encode(encoding))
        return p

    def test_csv_is_readable(self):
        self.assertIn(".csv", ingest.READABLE_SUFFIXES)
        p = self._write("需求.csv", "字段名,类型\nA,NUMBER\nB,VARCHAR\n")
        r = ingest.ingest(p)
        self.assertTrue(r.ok, r.warnings)
        self.assertNotIn("暂不支持", "".join(r.warnings))

    def test_unsupported_suffix_lists_csv(self):
        p = self._write("a.xyz", "hello")
        r = ingest.ingest(p)
        self.assertFalse(r.ok)
        self.assertIn("CSV", r.warnings[0])

    def test_field_metadata_csv_becomes_table(self):
        p = self._write(
            "SDM_DEMO_APPLY.csv",
            "字段名,中文名,类型,长度,主键,可空\n"
            "APLY_RUNG_NO,申请流水号,VARCHAR,150,是,否\n"
            "CUST_NM,客户名称,VARCHAR,1500,否,是\n",
        )
        r = ingest.ingest(p)
        self.assertTrue(r.ok, r.warnings)
        self.assertEqual(len(r.tables), 1)
        t = r.tables[0]
        self.assertEqual(t.name, "SDM_DEMO_APPLY")
        self.assertEqual([c["name"] for c in t.columns],
                         ["APLY_RUNG_NO", "CUST_NM"])
        self.assertFalse(t.columns[0]["nullable"])
        self.assertIn("CREATE TABLE SDM_DEMO_APPLY", r.ddl_text)
        self.assertIn("VARCHAR2(150)", r.ddl_text)
        self.assertIn("PRIMARY KEY (APLY_RUNG_NO)", r.ddl_text)

    def test_requirement_table_csv_flattened_to_req_text(self):
        p = self._write(
            "作业清单.csv",
            "作业名,源表,目标表,加工规则\n"
            "JOB_X,WDM_DEMO_APPLY,SDM_DEMO_APPLY,"
            "按 ETL_DATE 过滤\n",
        )
        r = ingest.ingest(p)
        self.assertTrue(r.ok, r.warnings)
        self.assertEqual(r.tables, [])
        self.assertIn("JOB_X", r.req_text)
        self.assertIn("按 ETL_DATE 过滤", r.req_text)
        self.assertNotIn("表名：", r.req_text)
        self.assertTrue(any("并入需求正文" in w for w in r.warnings), r.warnings)

    def test_single_column_csv_read_as_text_lines(self):
        p = self._write("作业清单.csv", "SDM_T_A\nSDM_T_B\n")
        r = ingest.ingest(p)
        self.assertTrue(r.ok, r.warnings)
        self.assertEqual(r.tables, [])
        self.assertIn("SDM_T_A", r.req_text)
        self.assertIn("SDM_T_B", r.req_text)
        self.assertFalse(any("并入需求正文" in w for w in r.warnings), r.warnings)

    def test_gbk_csv_decoded(self):
        p = self._write(
            "SDM_DEMO_APPLY.csv",
            "字段名,中文名,类型,长度,主键,可空\n"
            "APLY_RUNG_NO,申请流水号,VARCHAR,150,是,否\n"
            "CUST_NM,客户名称,VARCHAR,1500,否,是\n",
            encoding="gbk",
        )
        r = ingest.ingest(p)
        self.assertTrue(r.ok, r.warnings)
        self.assertEqual(len(r.tables), 1)
        self.assertIn("客户名称", r.ddl_text)

    def test_utf8_bom_header_recognized(self):
        p = self.dir / "T_APPLY.csv"
        p.write_bytes(
            ("\ufeff字段名,中文名,类型\n"
             "ID,主键,NUMBER\nCUST_NM,客户名,VARCHAR\n").encode("utf-8")
        )
        r = ingest.ingest(p)
        self.assertTrue(r.ok, r.warnings)
        self.assertEqual(len(r.tables), 1)
        self.assertEqual([c["name"] for c in r.tables[0].columns],
                         ["ID", "CUST_NM"])

    def test_upload_temp_name_uses_original_filename(self):
        p = self._write(
            "3f2a9c4d.csv",
            "字段名,中文名,类型,长度,主键,可空\n"
            "APLY_RUNG_NO,申请流水号,VARCHAR,150,是,否\n"
            "CUST_NM,客户名称,VARCHAR,1500,否,是\n",
        )
        r = ingest.ingest(p, filename="SDM_DEMO_APPLY.csv")
        self.assertTrue(r.ok, r.warnings)
        self.assertEqual([t.name for t in r.tables],
                         ["SDM_DEMO_APPLY"])
        self.assertEqual(r.filename, "SDM_DEMO_APPLY.csv")

    def test_upload_accept_includes_csv(self):
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        m = re.search(r'id="fileInput"[^>]*accept="([^"]+)"', html)
        self.assertIsNotNone(m, "index.html 缺 fileInput accept")
        self.assertIn(".csv", m.group(1).split(","))


class CsvUploadRouteTest(unittest.IsolatedAsyncioTestCase):
    RAW = (
        "字段名,中文名,类型,长度,主键,可空\n"
        "APLY_RUNG_NO,申请流水号,VARCHAR,150,是,否\n"
        "CUST_NM,客户名称,VARCHAR,1500,否,是\n"
    ).encode("utf-8")

    async def test_api_ingest_uses_original_filename(self):
        from fastapi import UploadFile
        from app.routers import projects as api_projects
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(api_projects, "DATA_DIR", Path(d)):
            res = await api_projects.api_ingest(
                UploadFile(io.BytesIO(self.RAW),
                           filename="SDM_DEMO_APPLY.csv"))
        self.assertTrue(res["ok"], res.get("warnings"))
        self.assertEqual(res["filename"], "SDM_DEMO_APPLY.csv")
        self.assertEqual([t["name"] for t in res["tables"]],
                         ["SDM_DEMO_APPLY"])

    async def test_parse_and_merge_uses_original_filename(self):
        from fastapi import UploadFile
        from app import api_common
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(api_common, "DATA_DIR", Path(d)):
            out = await api_common._parse_and_merge([
                UploadFile(io.BytesIO(self.RAW),
                           filename="SDM_DEMO_APPLY.csv")])
        self.assertEqual([t["name"] for t in out["tables"]],
                         ["SDM_DEMO_APPLY"])


if __name__ == "__main__":
    unittest.main()
