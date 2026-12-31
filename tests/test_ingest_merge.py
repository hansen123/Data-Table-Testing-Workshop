from __future__ import annotations

import unittest

from app import ingest


class IngestMergeTest(unittest.TestCase):
    def test_ddl_only_file_keeps_create_table(self):
        r = ingest.IngestResult(filename="ddl.sql", has_existing_ddl=True,
                                ddl_text="CREATE TABLE T (ID NUMBER);")
        merged = ingest.merge_parsed([("ddl.sql", r)])
        self.assertIn("CREATE TABLE T", merged["ddl_text"])
        self.assertEqual(merged["tables"], [])

    def test_empty_input_raises(self):
        r = ingest.IngestResult(filename="empty.md", req_text="")
        with self.assertRaises(ValueError):
            ingest.merge_parsed([("empty.md", r)])

    def test_requirement_and_ddl_are_combined(self):
        a = ingest.IngestResult(filename="req.md", req_text="需求：按客户汇总。")
        b = ingest.IngestResult(filename="ddl.sql", ddl_text="CREATE TABLE T (ID NUMBER);")
        merged = ingest.merge_parsed([("req.md", a), ("ddl.sql", b)])
        self.assertIn("按客户汇总", merged["req_text"])
        self.assertIn("CREATE TABLE T", merged["ddl_text"])


if __name__ == "__main__":
    unittest.main()
