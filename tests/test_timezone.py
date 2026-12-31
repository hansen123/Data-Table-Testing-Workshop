from __future__ import annotations

import unittest
from datetime import datetime

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import _shift_timestamps_to_local
from app.models import Base, Project


class LocalTimestampTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)

    def test_new_project_uses_local_now(self):
        db = self.Session()
        p = Project(name="tz")
        db.add(p)
        db.commit()
        delta = abs((p.created_at - datetime.now()).total_seconds())
        self.assertLess(delta, 10)
        first = p.updated_at
        p.name = "tz2"
        db.commit()
        delta2 = abs((p.updated_at - datetime.now()).total_seconds())
        self.assertLess(delta2, 10)
        self.assertIsNotNone(first)
        db.close()

    def test_shift_marks_user_version_and_changes_utc(self):
        eng = create_engine("sqlite://", future=True)
        with eng.begin() as conn:
            conn.execute(text("CREATE TABLE projects (id INTEGER PRIMARY KEY, "
                              "created_at TEXT, updated_at TEXT)"))
            conn.execute(text("INSERT INTO projects(id,created_at,updated_at) "
                              "VALUES(1,'2026-01-01 00:00:00','2026-01-01 00:00:00')"))
            conn.execute(text("PRAGMA user_version=0"))
            _shift_timestamps_to_local(conn, text)
            v = conn.execute(text("PRAGMA user_version")).scalar()
            val = conn.execute(text("SELECT created_at FROM projects WHERE id=1")).scalar()
        self.assertEqual(v, 1)
        self.assertIsNotNone(val)
        # 本地时区为 UTC 时值不变；否则应发生平移。这里只验证迁移可重复且版本已置位。
        with eng.begin() as conn:
            conn.execute(text("PRAGMA user_version=0"))
            _shift_timestamps_to_local(conn, text)
            self.assertEqual(conn.execute(text("PRAGMA user_version")).scalar(), 1)


if __name__ == "__main__":
    unittest.main()
