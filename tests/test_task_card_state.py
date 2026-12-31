"""左侧任务卡状态选择：运行中优先显示进度条，项目忙被拒的旧失败记录不遮蔽真实状态。"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "web" / "app.js"
STYLES_CSS = ROOT / "web" / "styles.css"
NODE = shutil.which("node")

_BUSY_MSG = "该项目正在生成/执行中，请等当前操作完成后再操作"

_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8').replace(/\nboot\(\);\s*$/, '\n');
function el() {
  return new Proxy(function () {}, {
    get(t, p) {
      if (p === 'classList') return { add() {}, remove() {}, toggle() {}, contains() { return false; } };
      if (p === 'style' || p === 'dataset') return {};
      if (p === 'querySelectorAll') return () => [];
      if (p === 'querySelector') return () => null;
      if (p === 'children') return [];
      if (['addEventListener', 'removeEventListener', 'focus', 'click', 'appendChild',
           'remove', 'closest', 'contains', 'setAttribute', 'getAttribute'].includes(p)) return () => {};
      if (['value', 'checked', 'hidden', 'disabled'].includes(p)) return false;
      if (['textContent', 'innerHTML', 'title', 'className'].includes(p)) return '';
      if (p === 'then') return undefined;
      return el();
    },
    set() { return true; },
  });
}
const ctx = {
  console,
  document: {
    getElementById: () => el(), querySelectorAll: () => [], querySelector: () => el(),
    addEventListener() {}, removeEventListener() {}, hidden: false, activeElement: null,
    body: el(), documentElement: el(), createElement: () => el(),
  },
  localStorage: { getItem: () => null, setItem() {} },
  matchMedia: () => ({ matches: false }),
  fetch: () => Promise.reject(new Error('fetch disabled')),
  MutationObserver: class { observe() {} },
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
  FormData: class {},
};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(src, ctx);
const scenarios = JSON.parse(process.argv[2]);
const out = scenarios.map((sc) => vm.runInContext(`(() => {
  S.tasks = ${JSON.stringify(sc.tasks)};
  const t = latestTaskFor(${sc.pid});
  const line = taskLineHTML(t);
  return {
    id: t ? t.id : null,
    status: t ? t.status : null,
    live: !!(t && ['queued', 'running'].includes(t.status)),
    hasBar: line.includes('tl-bar'),
    hasCancel: line.includes('tl-cancel'),
    tagClass: (line.match(/class="tag ([^"]+)"/) || [])[1] || '',
  };
})()`, ctx));
process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(NODE, "需要 node 执行前端函数")
class TaskCardStateTest(unittest.TestCase):
    def _pick(self, tasks):
        res = subprocess.run(
            [NODE, "-e", _HARNESS, str(APP_JS), json.dumps(tasks)],
            capture_output=True, text=True, check=True, timeout=20,
        )
        return json.loads(res.stdout)

    def test_running_task_wins_over_newer_failed_busy_row(self):
        """项目 46 现场：task 87 被锁拒绝的 failed 行比正在跑的 86 新。"""
        tasks = [
            {"id": 87, "project_id": 46, "kind": "async-all", "status": "failed",
             "progress": 0, "message": _BUSY_MSG},
            {"id": 86, "project_id": 46, "kind": "async-all", "status": "running",
             "progress": 40, "message": "生成用例"},
        ]
        got = self._pick([{"pid": 46, "tasks": tasks}])[0]
        self.assertEqual(got["id"], 86)
        self.assertTrue(got["live"])
        self.assertTrue(got["hasBar"])
        self.assertTrue(got["hasCancel"])
        self.assertEqual(got["tagClass"], "run")

    def test_running_tag_and_progress_bar_are_green(self):
        """执行中的标签和进度条用绿色，不再沿用品牌青蓝。"""
        css = STYLES_CSS.read_text(encoding="utf-8")

        def rule(selector: str) -> str:
            m = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
            self.assertIsNotNone(m, f"styles.css 缺少 {selector} 规则")
            return m.group(1)

        tag = rule(".task-line .tag.run")
        bar = rule(".task-line .tl-bar > span")
        live = rule(".proj-item.live")
        live_active = rule(".proj-item.live.active")
        self.assertIn("#8ce6b0", tag)
        self.assertIn("46, 184, 114", tag)
        self.assertIn("#42c88a", bar)
        self.assertIn("66, 200, 138", live)
        self.assertIn("#42c88a", live_active)
        self.assertNotIn("#4ea9c6", tag + bar + live + live_active)

    def test_legacy_busy_reject_does_not_hide_completed_task(self):
        tasks = [
            {"id": 87, "project_id": 46, "kind": "async-all", "status": "failed",
             "progress": 0, "message": _BUSY_MSG},
            {"id": 86, "project_id": 46, "kind": "async-all", "status": "done",
             "progress": 100, "message": "功能点 8 个，用例 16 条，SQL 16 份"},
        ]
        got = self._pick([{"pid": 46, "tasks": tasks}])[0]
        self.assertEqual(got["id"], 86)
        self.assertEqual(got["status"], "done")
        self.assertFalse(got["live"])

    def test_real_latest_failure_still_shown(self):
        tasks = [
            {"id": 88, "project_id": 45, "kind": "async-all", "status": "failed",
             "progress": 5, "message": "未拆出功能点：需求里没有可识别的数据加工描述"},
            {"id": 86, "project_id": 45, "kind": "async-all", "status": "done",
             "progress": 100, "message": "ok"},
        ]
        got = self._pick([{"pid": 45, "tasks": tasks}])[0]
        self.assertEqual(got["id"], 88)
        self.assertEqual(got["status"], "failed")

    def test_latest_done_shown_when_no_live(self):
        tasks = [
            {"id": 88, "project_id": 44, "kind": "async-all", "status": "done",
             "progress": 100, "message": "ok"},
            {"id": 86, "project_id": 44, "kind": "async-all", "status": "failed",
             "progress": 0, "message": "old"},
        ]
        got = self._pick([{"pid": 44, "tasks": tasks}])[0]
        self.assertEqual(got["id"], 88)
        self.assertFalse(got["live"])


if __name__ == "__main__":
    unittest.main()
