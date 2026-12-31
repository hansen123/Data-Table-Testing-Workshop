from __future__ import annotations

import csv
import io
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import backfill
from app.models import Base, FunctionPoint, Project, TestCase


class BackfillCompletenessTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False},
            poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        self.tmp = tempfile.TemporaryDirectory()

        p = Project(name="回填测试", req_text="规则", ddl_text="", readonly_mode=True)
        self.db.add(p)
        self.db.flush()
        fp = FunctionPoint(project_id=p.id, seq=1, name="点1")
        self.db.add(fp)
        self.db.flush()
        for i, code in enumerate(("TC-001", "TC-002", "TC-003"), start=1):
            self.db.add(TestCase(
                project_id=p.id, point_id=fp.id, seq=i, case_code=code,
                title=f"用例{i}", assertion_kind="count",
                expected_desc="应为 0", expected_value="0",
                value_basis="from_rules", tolerance_type="exact", tolerance_value=0,
            ))
        self.db.commit()
        self.project = self.db.get(Project, p.id)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _csv(self, rows: list[dict]) -> Path:
        path = Path(self.tmp.name) / "result.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=[
                "用例编号", "用例标题", "期望值", "容差", "实际值", "结论", "备注"])
            w.writeheader()
            w.writerows(rows)
        return path

    def test_missing_rows_count_as_skipped_and_not_passed(self):
        path = self._csv([
            {"用例编号": "TC-001", "用例标题": "用例1", "期望值": "0", "容差": "精确",
             "实际值": "0", "结论": "", "备注": ""},
        ])
        out = backfill.backfill(self.db, self.project, path,
                                report_dir=Path(self.tmp.name))
        # 分母是项目全部用例，不是回填文件里的行数
        self.assertEqual(out["total"], 3)
        self.assertEqual(out["passed"], 1)
        self.assertEqual(out["skipped"], 2)
        html = Path(out["report_html"]).read_text(encoding="utf-8")
        self.assertNotIn("全部 3 条用例通过", html)
        self.assertIn("不构成有效验收", html)

    def test_human_pass_without_values_is_not_trusted(self):
        path = self._csv([
            {"用例编号": "TC-001", "用例标题": "用例1", "期望值": "", "容差": "精确",
             "实际值": "", "结论": "PASS", "备注": ""},
        ])
        out = backfill.backfill(self.db, self.project, path,
                                report_dir=Path(self.tmp.name))
        self.assertEqual(out["passed"], 0)
        self.assertEqual(out["total"], 3)
        self.assertEqual(out["skipped"], 3)

    def test_unknown_case_code_kept_in_log(self):
        path = self._csv([
            {"用例编号": "TC-999", "用例标题": "不存在", "期望值": "0", "容差": "精确",
             "实际值": "0", "结论": "", "备注": ""},
        ])
        with self.assertRaises(ValueError):
            backfill.backfill(self.db, self.project, path,
                              report_dir=Path(self.tmp.name))


if __name__ == "__main__":
    unittest.main()
