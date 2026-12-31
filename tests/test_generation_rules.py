from __future__ import annotations

import unittest
from types import SimpleNamespace

from app import llm_cache
from app.pipeline import (_canonical_hints, _chat_json_retry, _dims_for,
                          _merge_filter_points)


class CanonicalHintsTest(unittest.TestCase):
    def test_dedup_text_adds_unique(self):
        hints, changed = _canonical_hints(
            "derive", ["domain", "count"], "按客户编号去重统计，存在记录则标记为是")
        self.assertIn("unique", hints)
        self.assertTrue(changed)

    def test_no_dedup_text_removes_model_unique(self):
        hints, changed = _canonical_hints(
            "derive", ["domain", "unique"], "科创企业标签包含科技小微企业即标记为是")
        self.assertNotIn("unique", hints)
        self.assertTrue(changed)

    def test_unique_kept_when_text_has_dedup(self):
        hints, changed = _canonical_hints(
            "derive", ["domain", "unique"], "取etl_date统计当日，按客户编号去重统计")
        self.assertIn("unique", hints)
        self.assertFalse(changed)

    def test_aggregate_hints_not_changed(self):
        hints, changed = _canonical_hints(
            "aggregate", ["reconcile", "unique"], "按客户汇总")
        self.assertIn("unique", hints)
        self.assertFalse(changed)

    def test_unique_survives_four_hint_truncation(self):
        hints, _ = _canonical_hints(
            "derive", ["domain", "not_null", "count", "compare"],
            "按客户编号去重统计，存在记录则标记")
        self.assertIn("unique", hints)
        self.assertLessEqual(len(hints), 4)

    def test_empty_hints_fallback_count(self):
        hints, _ = _canonical_hints("filter", [], "过滤条件")
        self.assertEqual(hints, ["count"])

    def test_dims_for_uses_text_when_hint_missing(self):
        fp = SimpleNamespace(dtu_type="derive", assertion_hints=["domain"],
                             name="不动产打标",
                             logic_summary="按客户编号去重统计，存在记录标记为是",
                             source_quote="按客户编号去重统计")
        self.assertIn("unique", _dims_for(fp, readonly=True))


class FilterMergeTest(unittest.TestCase):
    req = ("类型：需求指标；指标名称：普惠型企业；口径解析：《客户授信协议信息》"
           "取etl_Date是数据统计当日，客户类型代码是对公客户，额度状态代码为可用。\n"
           "类型：需求指标；指标名称：其他；")

    def _p(self, name, logic, quote):
        return {"name": name, "dtu_type": "filter", "logic_summary": logic,
                "source_tables": ["FDM_DEMO_AGMT_INF"],
                "source_quote": quote, "assertion_hints": ["count", "timeliness"],
                "priority": "P1"}

    def test_same_line_filters_are_merged(self):
        p1 = self._p("日期过滤", "保留统计当日",
                     "《客户授信协议信息》取etl_Date是数据统计当日")
        p2 = self._p("状态过滤", "保留对公且额度可用",
                     "客户类型代码是对公客户，额度状态代码为可用")
        warnings = []
        out = _merge_filter_points([p1, p2], self.req, warnings)
        self.assertEqual(len(out), 1)
        merged = out[0]
        self.assertIn("保留统计当日", merged["logic_summary"])
        self.assertIn("保留对公且额度可用", merged["logic_summary"])
        self.assertIn("取etl_Date是数据统计当日", merged["source_quote"])
        self.assertIn("额度状态代码为可用", merged["source_quote"])
        self.assertIn(merged["source_quote"], self.req)
        self.assertTrue(warnings)

    def test_different_lines_not_merged(self):
        req = "《T》取etl_Date是数据统计当日\n客户类型代码是对公客户"
        p1 = self._p("日期过滤", "日期", "《T》取etl_Date是数据统计当日")
        p2 = self._p("状态过滤", "状态", "客户类型代码是对公客户")
        out = _merge_filter_points([p1, p2], req, [])
        self.assertEqual(len(out), 2)

    def test_non_filter_not_merged(self):
        p1 = self._p("日期过滤", "日期", "《客户授信协议信息》取etl_Date是数据统计当日")
        p2 = dict(self._p("打标", "打标", "客户类型代码是对公客户"), dtu_type="derive")
        out = _merge_filter_points([p1, p2], self.req, [])
        self.assertEqual(len(out), 2)


class TemperatureTest(unittest.TestCase):
    def test_retry_uses_zero_temperature(self):
        class Fake:
            def __init__(self):
                self.temp = None

            def chat_json(self, system, user, *, temperature=0.2, max_tokens=None):
                self.temp = temperature
                return {}

        fake = Fake()
        _chat_json_retry(fake, "s", "u")
        self.assertEqual(fake.temp, 0.0)


class CacheKeyTest(unittest.TestCase):
    def test_same_input_same_key_and_changes_invalidate(self):
        kw = dict(base_url="http://a", model="m", temperature=0.0,
                  max_tokens=100, seed=None, system="s", user="u")
        k1 = llm_cache.make_key(**kw)
        self.assertEqual(k1, llm_cache.make_key(**kw))
        self.assertNotEqual(k1, llm_cache.make_key(**dict(kw, temperature=0.2)))
        self.assertNotEqual(k1, llm_cache.make_key(**dict(kw, user="u2")))
        self.assertNotEqual(k1, llm_cache.make_key(**dict(kw, seed=42)))



class ChatJsonCacheTest(unittest.TestCase):
    def test_second_chat_json_uses_cache(self):
        import tempfile
        from pathlib import Path
        from app.config import settings
        from app.llm import LLMClient, extract_json
        old_path, old_enabled = settings.db_path, settings.llm_cache
        with tempfile.TemporaryDirectory() as tmp:
            settings.db_path = str(Path(tmp) / "cache.db")
            settings.llm_cache = True
            try:
                client = LLMClient(mode="openai_compat", base_url="http://x",
                                   model="m", api_key="k")
                calls = []

                def fake(system, user, **kw):
                    calls.append(1)
                    return '{"points": [{"name": "p"}]}'

                client._chat_uncached = fake
                a = client.chat_json("sys", "user", temperature=0)
                b = client.chat_json("sys", "user", temperature=0)
                self.assertEqual(a, b)
                self.assertEqual(len(calls), 1)
            finally:
                settings.db_path, settings.llm_cache = old_path, old_enabled


class CacheStoreTest(unittest.TestCase):
    def test_put_get_clear_with_temp_db(self):
        import tempfile
        from pathlib import Path
        from app.config import settings
        old_path, old_enabled = settings.db_path, settings.llm_cache
        with tempfile.TemporaryDirectory() as tmp:
            settings.db_path = str(Path(tmp) / "cache.db")
            settings.llm_cache = True
            try:
                kw = dict(base_url="http://a", model="m", temperature=0.0,
                          max_tokens=10, seed=None, system="s", user="u")
                k = llm_cache.make_key(**kw)
                self.assertIsNone(llm_cache.get(k))
                llm_cache.put(k, model="m", base_url="http://a", temperature=0.0,
                              seed=None, response='{"ok":1}')
                self.assertEqual(llm_cache.get(k), '{"ok":1}')
                self.assertEqual(llm_cache.stats()["entries"], 1)
                self.assertEqual(llm_cache.clear(), 1)
                self.assertIsNone(llm_cache.get(k))
            finally:
                settings.db_path, settings.llm_cache = old_path, old_enabled


if __name__ == "__main__":
    unittest.main()
