"""需求状态筛选与默认时间倒序的回归测试。

覆盖：
- /api/projects 默认按 updated_at 倒序（卡片展示的时间字段）
- status 筛选：具体状态 / __manual__（手工）/ __unset__（未记录）/ 全部
- /api/projects/status-options 从数据聚合枚举，归档项目不参与
- 序列化带上 source_status，且不泄露密文列
"""
from __future__ import annotations

import unittest
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import Base, Project
from app.routers import projects as api_projects


class SourceStatusFilterTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False},
            poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    expire_on_commit=False, future=True)
        self.db = self.Session()
        # 四个项目：两种平台状态 + 手工 + 有来源但状态未记录；时间刻意乱序
        rows = [
            ("老平台项目", "T001", "", datetime(2026, 11, 20, 10, 0)),
            ("待测试项目", "T002", "待测试", datetime(2026, 12, 1, 9, 0)),
            ("手工项目", "", "", datetime(2026, 12, 2, 8, 0)),
            ("开发中项目", "T003", "开发中", datetime(2026, 11, 25, 15, 0)),
        ]
        for name, tid, st, ts in rows:
            self.db.add(Project(name=name, source_task_id=tid, source_status=st,
                                created_at=ts, updated_at=ts))
        # 归档项目：不应出现在列表与选项里
        self.db.add(Project(name="已归档", source_task_id="T009",
                            source_status="待测试",
                            deleted_at=datetime(2026, 12, 1, 12, 0),
                            created_at=datetime(2026, 11, 1),
                            updated_at=datetime(2026, 12, 2, 9, 0)))
        # 老手工项目：source_task_id 为 NULL（列后加前的存量数据），应归入「手工」
        self.db.add(Project(name="NULL手工", source_task_id=None, source_status="",
                            created_at=datetime(2026, 11, 2),
                            updated_at=datetime(2026, 11, 2)))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_default_order_updated_at_desc(self):
        out = api_projects.list_projects(db=self.db)
        self.assertEqual([p["name"] for p in out],
                         ["手工项目", "待测试项目", "开发中项目", "老平台项目", "NULL手工"])

    def test_filter_by_status(self):
        out = api_projects.list_projects(status="待测试", db=self.db)
        self.assertEqual([p["name"] for p in out], ["待测试项目"])
        out = api_projects.list_projects(status="开发中", db=self.db)
        self.assertEqual([p["name"] for p in out], ["开发中项目"])
        self.assertEqual(api_projects.list_projects(status="不存在", db=self.db), [])

    def test_filter_manual_and_unset(self):
        out = api_projects.list_projects(status="__manual__", db=self.db)
        self.assertEqual([p["name"] for p in out], ["手工项目", "NULL手工"])
        out = api_projects.list_projects(status="__unset__", db=self.db)
        self.assertEqual([p["name"] for p in out], ["老平台项目"])

    def test_status_options(self):
        o = api_projects.project_status_options(db=self.db)
        self.assertEqual(o["statuses"], ["开发中", "待测试"])
        self.assertTrue(o["has_manual"])
        self.assertTrue(o["has_unset"])

    def test_source_status_serialized_no_secrets(self):
        out = api_projects.list_projects(db=self.db)
        for p in out:
            self.assertIn("source_status", p)
            self.assertFalse(any(k.endswith("_enc") for k in p))


if __name__ == "__main__":
    unittest.main()