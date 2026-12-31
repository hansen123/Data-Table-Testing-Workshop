"""自动化执行入口。

场景：调度平台（crontab / Control-M / Airflow）定时调起，跑完出报告，
人第二天上班只看报告。所以这个入口必须满足三件事：
  1. 有确定的**退出码**——调度平台靠它判断这次跑批算不算成功
  2. 报告落到**固定位置**——不能每次都去翻日志找路径
  3. 无人值守也能**安全**——默认回滚，不允许交互式确认

退出码约定（写进调度配置的判断条件）：
  0  全部通过
  1  有用例失败（结果超出容差）—— 数据有问题，要人看
  2  执行异常 / 安全拦截 / 连接失败 —— 环境或脚本问题，要人查
  3  参数或前置条件错误（项目不存在、没生成 SQL）

用法：
  python -m app.cli list
  python -m app.cli run --project 1
  python -m app.cli run --all --dsn "oracle+oracledb://user:pwd@host:1521/?service_name=ORCL"
  python -m app.cli run --project 1 --json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import compare as compare_mod, outcome, service
from .db import SessionLocal, init_db
from .executor import ExecutionBlocked
from .locks import ProjectBusy, project_lock
from .models import Project, Run
from sqlalchemy import select

EXIT_OK = outcome.EXIT_OK
EXIT_FAILED = outcome.EXIT_FAILED
EXIT_ERROR = outcome.EXIT_ERROR
EXIT_USAGE = outcome.EXIT_USAGE
EXIT_INCOMPLETE = outcome.EXIT_INCOMPLETE


def _fmt_pct(a: int, b: int) -> str:
    return f"{a / b * 100:.1f}%" if b else "—"


def _pad(s, width: int) -> str:
    """按**显示宽度**补齐：一个汉字占两列，用 len() 算会让表格错位。"""
    text = str(s)
    used = sum(2 if ord(c) > 127 else 1 for c in text)
    return text + " " * max(0, width - used)


def cmd_list(_args) -> int:
    db = SessionLocal()
    try:
        rows = db.scalars(
            select(Project).where(Project.deleted_at.is_(None))
            .order_by(Project.updated_at.desc())).all()
        if not rows:
            print("还没有项目。先在页面上建一个，或参考 README。")
            return EXIT_OK
        print(_pad("ID", 5) + _pad("项目名称", 40) + _pad("方言", 14)
              + _pad("功能点", 8) + _pad("用例", 8) + "SQL")
        print("-" * 78)
        for p in rows:
            n_cases = sum(len(x.cases) for x in p.points)
            n_sql = sum(1 for x in p.points for c in x.cases if c.script)
            name = p.name if len(p.name) <= 36 else p.name[:35] + "…"
            print(_pad(p.id, 5) + _pad(name, 40) + _pad(p.dialect, 14)
                  + _pad(len(p.points), 8) + _pad(n_cases, 8) + str(n_sql))
        return EXIT_OK
    finally:
        db.close()


def _run_one(db, project: Project, args) -> tuple[int, dict]:
    try:
        # CLI 与 Web 共库：执行同样要拿项目锁，避免撞上正在重建产物的生成
        with project_lock(project.id, "execute"):
            out = service.execute_project(
                db, project,
                dsn=args.dsn or "",
                rollback=not args.commit,
                run_setup=not args.no_setup,
                assert_only=args.assert_only,
                trigger="cli",
                report_dir=Path(args.report_dir) if args.report_dir else None,
            )
    except ProjectBusy as e:
        print(f"[{project.name}] {e}", file=sys.stderr)
        return EXIT_ERROR, {"ok": False, "message": str(e)}
    except ExecutionBlocked as e:
        print(f"[{project.name}] 安全拦截：{e}", file=sys.stderr)
        return EXIT_ERROR, {"ok": False, "blocked": True, "message": str(e)}
    except ValueError as e:
        print(f"[{project.name}] {e}", file=sys.stderr)
        return EXIT_USAGE, {"ok": False, "message": str(e)}
    except Exception as e:
        print(f"[{project.name}] 执行失败：{type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_ERROR, {"ok": False, "message": str(e)}

    # 判定口径与报告共用 outcome：未执行完（skip）不能算通过
    code = outcome.exit_code(
        out["total"], out["passed"], out["failed"], out["errored"], out["skipped"])
    return code, out


def cmd_run(args) -> int:
    init_db()
    db = SessionLocal()
    try:
        if args.project:
            project = db.get(Project, args.project)
            if not project:
                print(f"项目 {args.project} 不存在。用 `list` 查看可用项目。", file=sys.stderr)
                return EXIT_USAGE
            targets = [project]
        else:
            targets = list(db.scalars(
                select(Project).where(Project.deleted_at.is_(None))
                .order_by(Project.id)).all())
            if not targets:
                print("没有可执行的项目。", file=sys.stderr)
                return EXIT_USAGE

        worst = EXIT_OK
        all_out = []
        for p in targets:
            code, out = _run_one(db, p, args)
            all_out.append({"project": p.name, "exit_code": code, **out})
            worst = outcome.worst_code([worst, code])
            if not args.json:
                _print_summary(p, out, code)
        if args.json:
            print(json.dumps(all_out, ensure_ascii=False, indent=2))
        return worst
    finally:
        db.close()


def _print_summary(project: Project, out: dict, code: int) -> None:
    if not out.get("ok"):
        return
    total = out["total"]
    print()
    print(f"  项目：{project.name}")
    print(f"  结果：{out['passed']}/{total} 通过（{_fmt_pct(out['passed'], total)}）"
          f"　失败 {out['failed']}　异常 {out['errored']}　未执行 {out['skipped']}")
    print(f"  数据：{'已回滚，未落库' if out['rolled_back'] else '已提交'}")
    bad = [r for r in out["results"] if r["verdict"] in ("fail", "error")]
    if bad:
        print("  需要处理：")
        for r in bad:
            print(f"    [{r['verdict'].upper()}] {r['case_code']} {r['title'][:40]}")
            print(f"           {r['message']}")
    print(f"  报告：{out.get('report_html') or '（未生成）'}")
    if out.get("report_xlsx"):
        print(f"        {out['report_xlsx']}")
    note = outcome.incomplete_note(
        total, out["passed"], out["failed"], out["errored"], out["skipped"])
    if note:
        print(f"  ⚠ {note}")
    print(f"  退出码：{code}")
    print()


def cmd_compare(args) -> int:
    """比较两次生成的覆盖矩阵（不是标题文字 diff）。"""
    db = SessionLocal()
    try:
        a = db.get(Project, args.a)
        b = db.get(Project, args.b)
        if not a or not b:
            print("项目不存在。用 `list` 查看项目 ID。", file=sys.stderr)
            return EXIT_USAGE
        result = compare_mod.compare(a, b)
    finally:
        db.close()

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(f"A：#{result['a']['id']} {result['a']['name'][:36]}")
        print(f"   {result['a']['points']} 功能点 / {result['a']['cases']} 用例 / "
              f"{result['point_keys']['a']} 个骨架")
        print(f"B：#{result['b']['id']} {result['b']['name'][:36]}")
        print(f"   {result['b']['points']} 功能点 / {result['b']['cases']} 用例 / "
              f"{result['point_keys']['b']} 个骨架")
        print()
        if result["only_a"]:
            print("仅 A 有的功能点骨架：")
            for x in result["only_a"]:
                print(f"  - {x['label']}（{'、'.join(x['names'])[:60]}）")
        if result["only_b"]:
            print("仅 B 有的功能点骨架：")
            for x in result["only_b"]:
                print(f"  - {x['label']}（{'、'.join(x['names'])[:60]}）")
        if result["coverage_diff"]:
            print("覆盖矩阵差异（维度/断言：A 条数 → B 条数）：")
            for d in result["coverage_diff"]:
                print(f"  - {d['label']}")
                for c in d["cells"]:
                    print(f"      {c['dimension']}/{c['assertion_kind']}："
                          f"{c['a']} → {c['b']}")
        if result["same_coverage"]:
            print("结论：骨架与覆盖矩阵一致。")
        elif result["same_skeleton"]:
            print("结论：功能点骨架一致，但覆盖矩阵有差异（需人工确认）。")
        else:
            print("结论：功能点骨架就不一致（先对齐功能点粒度）。")
    return EXIT_OK if result["same_coverage"] else EXIT_FAILED


def cmd_latest(args) -> int:
    """查看最近一次执行，给人快速回看用。"""
    db = SessionLocal()
    try:
        q = select(Run).order_by(Run.id.desc()).limit(1 if not args.project else 20)
        if args.project:
            q = select(Run).where(Run.project_id == args.project).order_by(Run.id.desc()).limit(1)
        r = db.scalars(q).first()
        if not r:
            print("没有执行记录。")
            return EXIT_OK
        p = db.get(Project, r.project_id)
        print(f"项目：{p.name if p else '—'}")
        print(f"执行：R{r.id:06d}　{r.started_at}　触发：{r.trigger}")
        print(f"结果：{r.passed}/{r.total} 通过　失败 {r.failed}　异常 {r.errored}")
        print(f"报告：{r.report_html or '（无）'}")
        return EXIT_OK
    finally:
        db.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="数据表处理测试工坊 · 命令行执行器（供定时任务/调度平台调用）",
        epilog="""示例：
  python -m app.cli list
  python -m app.cli run --project 1
  python -m app.cli run --all --dsn "oracle+oracledb://u:p@10.1.2.3:1521/?service_name=ORCL"
  python -m app.cli latest --project 1
  python -m app.cli compare --a 7 --b 8

crontab（每工作日 07:30 跑，结果邮件附件取报告路径）：
  30 7 * * 1-5 cd /path/to/dg-testbench && .venv/bin/python -m app.cli run --project 1 >> logs/run.log 2>&1
""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("list", help="列出所有项目")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("run", help="执行项目并生成报告")
    sp.add_argument("--project", type=int, help="项目 ID（与 --all 二选一）")
    sp.add_argument("--all", action="store_true", help="执行全部项目")
    sp.add_argument("--dsn", default="", help="目标库连接串；留空使用内置演示库")
    sp.add_argument("--commit", action="store_true",
                    help="执行后提交变更（默认回滚，不留痕迹）")
    sp.add_argument("--no-setup", action="store_true",
                    help="跳过造数；加工(act)与清理(teardown)仍会执行。纯只读核对请用 --assert-only")
    sp.add_argument("--assert-only", action="store_true",
                    help="只执行断言段，不碰造数/加工/清理（对生产快照做只读核对时用）")
    sp.add_argument("--report-dir", default="", help="报告输出目录，默认 ./reports")
    sp.add_argument("--json", action="store_true", help="以 JSON 输出（供程序解析）")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("compare", help="按功能点骨架/覆盖矩阵对比两次生成")
    sp.add_argument("--a", type=int, required=True, help="项目 A 的 ID")
    sp.add_argument("--b", type=int, required=True, help="项目 B 的 ID")
    sp.add_argument("--json", action="store_true", help="以 JSON 输出")
    sp.set_defaults(func=cmd_compare)

    sp = sub.add_parser("latest", help="查看最近一次执行结果")
    sp.add_argument("--project", type=int, default=0, help="限定项目 ID")
    sp.set_defaults(func=cmd_latest)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "run" and not args.project and not args.all:
        parser.error("请指定 --project <ID> 或 --all")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
