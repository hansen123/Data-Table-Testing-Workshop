from __future__ import annotations

import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.compare import compare
from app.models import Base, FunctionPoint, Project, TestCase


class CompareTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _project(self, name, cases):
        p = Project(name=name)
        self.db.add(p)
        self.db.flush()
        fp = FunctionPoint(project_id=p.id, seq=1, name="打标",
                           dtu_type="derive", source_tables=["T"],
                           target_table="R", logic_summary="指标英文名称：M1")
        self.db.add(fp)
        self.db.flush()
        for i, (dim, kind) in enumerate(cases, start=1):
            self.db.add(TestCase(project_id=p.id, point_id=fp.id, seq=i,
                                 case_code=f"TC-{i:03d}", title=f"c{i}",
                                 dimension=dim, assertion_kind=kind,
                                 expected_desc="0", expected_value="0"))
        self.db.commit()
        return p

    def test_same_skeleton_coverage_diff(self):
        a = self._project("A", [("domain", "domain"), ("unique", "unique")])
        b = self._project("B", [("domain", "domain"), ("domain", "domain")])
        r = compare(a, b)
        self.assertTrue(r["same_skeleton"])
        self.assertFalse(r["same_coverage"])
        self.assertTrue(r["coverage_diff"])

    def test_different_skeleton(self):
        a = self._project("A", [("domain", "domain")])
        b = self._project("B", [("domain", "domain")])
        b.points[0].dtu_type = "aggregate"
        self.db.commit()
        r = compare(a, b)
        self.assertFalse(r["same_skeleton"])
        self.assertTrue(r["only_a"])
        self.assertTrue(r["only_b"])


if __name__ == "__main__":
    unittest.main()
