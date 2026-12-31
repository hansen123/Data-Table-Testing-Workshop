"""结果回填：把内网执行完的 CSV 读回来，还原成一次执行记录并出报告。

这是「外网生成、内网执行」链路的闭环：
工具在外网，跑不了内网库；交付包拿到内网，人工执行后把实际值填回模板；
模板传回来，这里负责判定、落库、出报告。

关键判断：**回填时不能盲信人填的"结论"列**。
人可能填错、可能整列留空、可能只填了实际值。所以只要"实际值"和"期望值"都在，
就用容差自己算一遍；只有在无法算的时候才采信人填的结论。
"""
from __future__ import annotations

import csv
import io
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from .labels import SCOPE_LABELS, label
from .models import CaseResult, Project, Run
from .tolerance import parse as parse_tol

# 结论列的各种写法
_VERDICT_ALIAS = {
    "pass": "pass", "通过": "pass", "p": "pass", "ok": "pass", "y": "pass", "是": "pass",
    "fail": "fail", "失败": "fail", "f": "fail", "ng": "fail", "n": "fail", "否": "fail",
    "error": "error", "异常": "error", "报错": "error", "err": "error",
    "skip": "skip", "跳过": "skip", "未执行": "skip", "": "skip",
}


def _norm_col(s: str) -> str:
    return (s or "").strip().replace(" ", "").replace("　", "")


def _pick(row: dict, *names: str) -> str:
    """按列名取值，容忍 Excel 另存时加的空格和编码问题。"""
    lut = {_norm_col(k): (v or "") for k, v in row.items() if k}
    for n in names:
        if _norm_col(n) in lut:
            return lut[_norm_col(n)].strip()
    return ""


def backfill(db: Session, project: Project, path: Path, *,
             operator: str = "", original_name: str = "",
             report_dir: Path | None = None) -> dict:
    """解析回填文件，生成 Run + CaseResult + 报告。

    完成度按**项目全部用例**计算，而不是只按回填文件里出现的行。
    否则"只传 3 行、3 行都通过"会被报告成 100%，验收结论失真。
    """
    raw = path.read_bytes()
    text = None
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("文件编码无法识别，请用 UTF-8 或 GBK 保存")

    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        raise ValueError("文件里没有数据行")

    # 建立用例索引。all_cases 是完成度的分母，缺行也要落一条 skip。
    cases = {}
    all_cases: list[tuple] = []
    for fp in project.points:
        for c in fp.cases:
            all_cases.append((c, fp))
            cases[(c.case_code or "").strip().upper()] = (c, fp)
    if not all_cases:
        raise ValueError("项目里没有用例，无法回填")

    run = Run(
        project_id=project.id,
        dialect=project.dialect,
        dsn_masked=f"离线回填 · {original_name or path.name}",
        total=len(all_cases),
        trigger="offline",
        rolled_back=False,
        started_at=datetime.now(),
        finished_at=datetime.now(),
    )
    db.add(run)
    db.flush()

    matched, unmatched = 0, []
    seen_case_ids: set[int] = set()
    results: list[CaseResult] = []
    for row in rows:
        code = _pick(row, "用例编号", "编号", "case_code", "case").upper()
        if not code:
            continue
        hit = cases.get(code)
        if not hit:
            unmatched.append(code)
            continue
        tc, fp = hit
        if tc.id in seen_case_ids:
            # 同一用例在回填文件里出现多次：只认第一行，避免通过刷行数抬高通过数
            unmatched.append(code + "(重复行)")
            continue
        matched += 1
        seen_case_ids.add(tc.id)

        actual = _pick(row, "实际值", "实际", "actual")
        note = _pick(row, "备注", "说明", "remark")
        verdict_raw = _pick(row, "结论", "结果", "verdict", "result").lower()
        verdict = _VERDICT_ALIAS.get(verdict_raw, "")

        # 勾稽类：期望值是执行时源表实时合计，库里存量可能是旧的 0，只认回填表。
        # 其余类型：用例库的期望值是验收依据，回填表人填的数不能覆盖 ——
        # 否则把实际值抄进期望值列就能制造 PASS。
        csv_expected = _pick(row, "期望值", "期望", "expected")
        if tc.assertion_kind == "reconcile":
            expected = csv_expected
        else:
            expected = (tc.expected_value or "").strip()
        tol = parse_tol(tc.tolerance_type, tc.tolerance_value)

        diff_text = ""
        message = ""
        # 唯一可信的判定来源：实际值 + 期望值，按容差自动算。
        # 人工填的"结论"只作备注，不能单独产生 pass —— 否则写一个 PASS 就能抬高通过数。
        ok, diff = tol.judge(actual, expected) if actual and expected else (None, None)
        if ok is not None:
            verdict = "pass" if ok else "fail"
            diff_text = "" if diff is None else str(diff)
            message = f"回填比对：实际值 {actual}，期望值 {expected}，容差 {tol.short()}"
            if tc.assertion_kind != "reconcile" and csv_expected and csv_expected != expected:
                message += (f"（回填表期望值 {csv_expected} 与用例库 {expected} 不一致，"
                            "按用例库判定）")
            if verdict_raw and _VERDICT_ALIAS.get(verdict_raw) not in ("", verdict):
                message += f"（人工填写为 {verdict_raw}，与按容差判定不一致，已按容差判定）"
        elif actual:
            # 有实际值但没期望值：不猜、不采信"通过"，明确标成待补
            verdict = "skip"
            message = "填了实际值但缺少期望值，无法自动判定"
            if tc.assertion_kind == "reconcile":
                message += "（勾稽类请把断言返回的 expected 一并填入回填表）"
            elif csv_expected:
                message += "（非勾稽类不采信回填表期望值，请先在用例库维护期望值）"
        elif verdict_raw:
            verdict = "skip"
            message = (f"仅填写人工结论（{verdict_raw}），缺少实际值与期望值，"
                       "未采信为通过；请补数值后重新回填")
        else:
            verdict = "skip"
            message = "既没有实际值也没有期望值，按未执行处理"
        if note:
            message += f"；备注：{note}"

        cr = CaseResult(
            run_id=run.id, case_id=tc.id, case_code=tc.case_code, title=tc.title,
            verdict=verdict, actual=actual, expected=expected, diff=diff_text,
            tolerance_desc=tol.describe(), assertion_kind=tc.assertion_kind,
            message=message, elapsed_ms=0,
        )
        db.add(cr)
        results.append(cr)

    if matched == 0:
        db.delete(run)
        db.commit()
        raise ValueError("没有匹配到任何用例编号，请确认回填文件来自本项目的交付包")

    # 回填文件里没有出现的用例：补一条 skip，让分母保持为项目全量。
    for tc, fp in all_cases:
        if tc.id in seen_case_ids:
            continue
        tol = parse_tol(tc.tolerance_type, tc.tolerance_value)
        cr = CaseResult(
            run_id=run.id, case_id=tc.id, case_code=tc.case_code, title=tc.title,
            verdict="skip", actual="", expected="",
            diff="", tolerance_desc=tol.describe(),
            assertion_kind=tc.assertion_kind,
            message="回填文件缺少该用例，未执行，不计入通过", elapsed_ms=0,
        )
        db.add(cr)
        results.append(cr)

    # done 是处理终态，不代表验收通过；缺行继续按 skip 计入分母。
    run.status = "done"
    run.finished_at = datetime.now()
    run.total = len(all_cases)
    run.passed = sum(1 for r in results if r.verdict == "pass")
    run.failed = sum(1 for r in results if r.verdict == "fail")
    run.errored = sum(1 for r in results if r.verdict == "error")
    run.skipped = sum(1 for r in results if r.verdict == "skip")

    # 回填也带审计信息：用例本身没依据的话，回填结果同样不可信
    try:
        from .audit import audit_project
        ar = audit_project(project, db=db)
        run.evidence_ratio = ar.evidence_ratio
        run.untraced_notes = "\n".join(
            [f"{label(SCOPE_LABELS, f.scope)}/{f.ref}：{f.message}"
             for f in (ar.errors + ar.warns)][:20]
        )
    except Exception:
        run.evidence_ratio = 0.0
        run.untraced_notes = "审计未完成，本次结论可信度未知"

    log = [f"[离线回填] {original_name or path.name}"]
    log.append(f"回填覆盖 {matched}/{len(all_cases)} 条，"
               f"缺 {len(all_cases) - matched} 条（按未执行计）"
               + (f"；文件中有 {len(unmatched)} 条编号不在本项目：{', '.join(unmatched[:8])}"
                  if unmatched else ""))
    log.append(f"通过 {run.passed}　失败 {run.failed}　异常 {run.errored}　跳过 {run.skipped}")
    if operator:
        log.append(f"执行人：{operator}")
    run.log = "\n".join(log)
    db.flush()

    html_path = xlsx_path = ""
    try:
        from . import report
        html_path, xlsx_path = report.generate(db, project, run, results, report_dir)
        run.report_html = html_path
        run.report_xlsx = xlsx_path
    except Exception as e:
        run.log += f"\n[报告生成失败] {type(e).__name__}: {e}"

    db.commit()
    return {
        "ok": True,
        "run_id": run.id,
        "matched": matched,
        "unmatched": unmatched,
        "total": run.total,
        "passed": run.passed,
        "failed": run.failed,
        "errored": run.errored,
        "skipped": run.skipped,
        "report_html": html_path,
        "report_xlsx": xlsx_path,
        "log": run.log,
    }
