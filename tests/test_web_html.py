"""前端 index.html 结构守卫。

背景：qdbModal 曾因缺一个 </div> 把后续 batchModal / editModal / toastWrap 吞成
自己（display:none）的子节点，弹窗加 show 类也看不见，规则库「查看/编辑」点不动。
这里用解析器把「标签配平」和「弹窗必须在 body 下」钉死，避免再静默复发。
"""
from __future__ import annotations

import unittest
from html.parser import HTMLParser
from pathlib import Path

INDEX = Path(__file__).resolve().parent.parent / "web" / "index.html"
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
         "link", "meta", "param", "source", "track", "wbr"}


class _Struct(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.mismatch: list[str] = []
        self.masks: dict[str, str] = {}     # 弹窗/浮层 id -> 父元素
        self.childless: list[str] = []      # 自闭合/空元素不压栈

    def handle_starttag(self, tag, attrs):
        if tag in _VOID:
            return
        a = dict(attrs)
        cls = (a.get("class") or "").split()
        if "modal-mask" in cls or "toast-wrap" in cls:
            self.masks[a.get("id") or "(无id)"] = self.stack[-1] if self.stack else ""
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        if not self.stack:
            self.mismatch.append(f"多余的 </{tag}>（行 {self.getpos()[0]}）")
            return
        top = self.stack.pop()
        if top != tag:
            self.mismatch.append(
                f"第 {self.getpos()[0]} 行：遇到 </{tag}>，但还没闭合的是 <{top}>")


class IndexHtmlStructureTest(unittest.TestCase):
    def setUp(self):
        self.p = _Struct()
        self.p.feed(INDEX.read_text(encoding="utf-8"))

    def test_tags_balanced(self):
        leftover = "、".join(self.p.stack) if self.p.stack else ""
        self.assertEqual(
            self.p.mismatch, [],
            "index.html 标签不配平：" + "；".join(self.p.mismatch)
            + (f"；未闭合：<{leftover}>" if leftover else ""))
        self.assertEqual(self.p.stack, [], "index.html 有未闭合标签：" + leftover)

    def test_modal_masks_are_direct_body_children(self):
        for mid in ("cfModal", "llmModal", "dbModal", "qdbModal",
                    "batchModal", "editModal", "toastWrap"):
            self.assertIn(mid, self.p.masks, f"index.html 缺少 #{mid}")
        nested = {k: v for k, v in self.p.masks.items() if v != "body"}
        self.assertEqual(nested, {}, "弹窗/浮层被包进了别的元素，隐藏父级会导致弹窗不可见")


if __name__ == "__main__":
    unittest.main()
