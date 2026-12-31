"""把《测试点规则与案例对齐汇总.xlsx》的「对齐汇总表」转成内置种子 app/case_rules_seed.json。

用法：.venv/bin/python scripts/gen_case_rules_seed.py /path/to/测试点规则与案例对齐汇总.xlsx

逐行照录原文（口径说明里列出的已知文本瑕疵也照录，不润色不修正），只做列名映射：
  层级 → layer（中文层级名转代码：模型层 fdm / 集市层 adm / 指标层 idm /
         接口层 sil / 标准层 sdm / 新老比对 migration）
  测试点 → checkpoint（仅案例行写的是「（无对应测试点）」，记空串）
  规则描述 → rule_desc、提示词 → prompt
  对象名称 → name、测试字段中文名 → field_cn、测试字段英文名 → field_en
  原测试意图 → intent（仅规则无案例的行没有原测试意图，取测试点顶替，供分类用）
  测试描述 → description、预期结果 → expected、测试SQL → sql_template
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import openpyxl

LAYER_CODE = {"模型层": "fdm", "集市层": "adm", "指标层": "idm",
              "接口层": "sil", "标准层": "sdm", "新老比对": "migration"}
NO_CHECKPOINT = "（无对应测试点）"
OUT = Path(__file__).resolve().parent.parent / "app" / "case_rules_seed.json"


def _s(v) -> str:
    return "" if v is None else str(v)


def main(xlsx: str) -> int:
    wb = openpyxl.load_workbook(xlsx, data_only=True)
    ws = wb["对齐汇总表"]
    rows = list(ws.iter_rows(values_only=True))
    head = [_s(c).strip() for c in rows[0]]
    idx = {name: i for i, name in enumerate(head)}
    need = ["层级", "测试点", "规则描述", "提示词", "对象名称", "测试字段中文名",
            "测试字段英文名", "原测试意图", "测试描述", "预期结果", "测试SQL"]
    missing = [n for n in need if n not in idx]
    if missing:
        raise SystemExit(f"对齐汇总表缺少列：{missing}")

    out = []
    for r in rows[1:]:
        layer_cn = _s(r[idx["层级"]]).strip()
        if not layer_cn:
            continue
        if layer_cn not in LAYER_CODE:
            raise SystemExit(f"未知层级：{layer_cn}")
        cp = _s(r[idx["测试点"]]).strip()
        checkpoint = "" if cp == NO_CHECKPOINT else cp
        intent = _s(r[idx["原测试意图"]]).strip() or checkpoint
        out.append({
            "layer": LAYER_CODE[layer_cn],
            "checkpoint": checkpoint,
            "name": _s(r[idx["对象名称"]]),
            "field_cn": _s(r[idx["测试字段中文名"]]),
            "field_en": _s(r[idx["测试字段英文名"]]),
            "intent": intent,
            "description": _s(r[idx["测试描述"]]),
            "expected": _s(r[idx["预期结果"]]),
            "sql_template": _s(r[idx["测试SQL"]]),
            "rule_desc": _s(r[idx["规则描述"]]),
            "prompt": _s(r[idx["提示词"]]),
        })
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {len(out)} rows -> {OUT}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    sys.exit(main(sys.argv[1]))
