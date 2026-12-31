"""交付包导出：给「外网生成、内网执行」这条链路用的。

为什么需要它：
工具在外网开发，连不到内网数据库，所以"点一下跑出 PASS/FAIL"这条路走不通。
但只导出几个 .sql 散文件也不够 —— 拿到内网的人会问：
按什么顺序跑？跑完怎么判断通过？结果怎么回传？

交付包要能独立回答这些问题：谁拿到都能照着执行、照着判定、照着回填。

包结构（文件名用英文，避免 Windows 解压中文乱码）：
  00_README.md            执行说明（怎么跑、怎么判、怎么回填）
  01_cases.csv            用例与预期结果清单
  02_assertions.sql       按用例组织的断言脚本
  03_result_template.csv  结果回填模板（内网填完传回来）
"""
from __future__ import annotations

import csv
import io
import zipfile
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from .labels import ASSERTION_LABELS, DIMENSION_LABELS, DTU_LABELS, label
from .models import Project
from .tolerance import parse as parse_tol

DELIVER_DIR = Path(__file__).resolve().parent.parent / "deliverables"


def _pct(a: int, b: int) -> str:
    return f"{a / b * 100:.0f}%" if b else "—"


def _csv_safe(v) -> str:
    """以 = + - @ 开头的单元格加单引号前缀。

    用例标题、期望值来自模型或用户输入，Excel 打开 CSV 时会把
    "=HYPERLINK(...)" 这类开头当公式执行，与报告 Excel 的防护同理。
    """
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


def _readme_readonly(project: Project, stats: dict) -> str:
    """只读版的执行说明。

    与造数版的核心差异：不需要写权限、不需要事务、不用担心留脏数据。
    这几点必须写清楚，否则内网同事会按老习惯去找"回滚语句"，
    或者误以为要开写权限才能跑。
    """
    return f"""# 数据核查脚本 · 执行说明

**本包内所有 SQL 均为只读查询（SELECT），不含任何 INSERT / UPDATE / DELETE / DDL。**
可以直接在只读账号下执行，不会修改任何数据。

## 一、这个包是干什么的

口径文档/加工逻辑变更后，验证加工结果是否仍然符合口径。

核查思路是「在现有数据上查违规」：多数断言在数**违规了多少条**，
期望值恒为 0，所以不需要先准备测试数据，直接对现有数据跑查询即可。
勾稽类例外：它比对目标表与源表的金额合计，断言里的 expected 是源表实时合计，
需要把执行结果里的 actual 和 expected 都填进回填表。

## 二、包里有什么

| 文件 | 用途 |
| --- | --- |
| `00_README.md` | 本文件 |
| `01_cases.csv` | 核查清单（编号、标题、核查项、容差、期望值） |
| `02_assertions.sql` | 全部核查 SQL，按用例分组，全是 SELECT |
| `03_result_template.csv` | 结果回填模板，执行完填"实际值" |

## 三、执行前检查

1. **确认表已存在**：脚本涉及 {stats['tables']} 张表，见 `01_cases.csv` 的"涉及表"列。
2. **只需只读权限**：脚本不写数据，`SELECT` 权限足够。
3. **大表注意扫描量**：部分核查是全表扫描（如空值核查、唯一性核查）。
   表很大时，建议在 SQL 的 WHERE 里补上日期范围，例如 `AND DT = '20241121'`。
   注意补条件会改变核查范围，这一点要在回填备注里说明。

## 四、怎么执行

```sql
-- 直接执行 02_assertions.sql 里的每个用例块即可，无需事务包裹
-- 每条断言返回一行：actual（违规条数）/ expected（0）/ verdict（PASS/FAIL）
```

### 逐条挑着跑

只关心某几条时，从 `02_assertions.sql` 里复制对应块单独执行，各用例之间互不依赖。

## 五、怎么判断通过

断言的最后一条 SELECT 会返回这样一行：

| actual | expected | verdict |
| --- | --- | --- |
| 0 | 0 | PASS |

`actual` 表示**违规条数**：

- `actual = 0`：PASS，数据符合口径
- `actual > 0`：FAIL，有 N 条数据不符合口径，需要排查

判定规则（与生成端一致）：

- 空值、唯一性、码值、孤儿数据、时序类：`actual` 必须**完全等于** `expected`（通常为 0）
- 勾稽类：`actual` = 目标表金额合计，`expected` = 源表金额合计，允许相对误差 0.1%

## 六、怎么回填结果

打开 `03_result_template.csv`，按断言返回的行填写：

- **实际值**：填 `actual`
- **期望值**：条数/空值/唯一性等核查填 0（模板已预填）；
  **勾稽类模板故意留空**，请把断言返回的 `expected` 填进来
- **备注**：异常现象，或你调整过扫描范围（如加了日期条件）

结论列可以不填 —— 只要有实际值和期望值，导入后工具会按容差自己判定。

## 七、注意事项

1. **FAIL 不等于工具出错**。`actual > 0` 说明确实有数据不符合口径，
   这正是要发现的问题。`01_cases.csv` 里每条都写了排查方向。
2. **ERROR 是环境问题**：表名不对、字段不存在、权限不足。先看报错，别判成 FAIL。
3. **全表扫描的结论有时效性**。今天是 0 条违规，不代表明天也是 0。
   建议固定在批次跑完后执行，并把执行时间记在回填备注里。

---

生成时间：{datetime.now():%Y-%m-%d %H:%M}
项目：{project.name}
方言：{project.dialect}
"""


def _readme(project: Project, stats: dict) -> str:
    if getattr(project, "readonly_mode", True) is not False:
        return _readme_readonly(project, stats)
    d = project
    return f"""# {d.name} · 数据加工测试交付包

生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}
目标数据库：**{d.dialect}**
功能点 {stats['points']} 个 · 用例 {stats['cases']} 条 · SQL {stats['sql']} 份

---

## 一、这个包是什么

本包是数据加工测试脚本。每个用例对应一组 SQL：造数、断言、清理。
断言脚本会返回一行 `actual / expected / verdict` 三列，跑完直接看 `verdict` 就知道这条过没过。

## 二、包内文件

| 文件 | 用途 |
| --- | --- |
| `00_README.md` | 本文件 |
| `01_cases.csv` | 用例清单（编号、标题、断言类型、容差、期望值） |
| `02_assertions.sql` | 全部 SQL，按用例分组，可直接在客户端执行 |
| `03_result_template.csv` | 结果回填模板，执行完填"实际值"和"结论" |

## 三、执行前检查

1. **确认表已存在**：脚本涉及 {stats['tables']} 张表，见 `01_cases.csv` 的"涉及表"列。
2. **确认有写权限**：造数脚本会 INSERT/DELETE 测试数据。**只允许在测试库执行**。
3. **确认事务可用**：脚本默认设计为"整包在一个事务里跑完后回滚"，
   这样不会在库里留下测试数据。Oracle 的 DDL 会隐式提交，若脚本含 DDL 需另行确认。
4. **批次日期**：部分脚本使用固定日期（如 `20241121`），按实际情况替换后再跑。

## 四、怎么执行

### 方式一：整包执行（推荐，能回滚）

```sql
-- 在 SQL 客户端里，先关掉自动提交
SET AUTOCOMMIT OFF;

-- 依次执行 02_assertions.sql 里的每个用例块
-- 每个用例的断言脚本会返回一行结果，记下 actual / expected / verdict

-- 全部跑完后回滚，不留痕迹
ROLLBACK;
```

### 方式二：逐条挑着跑

如果只关心某几条用例，从 `02_assertions.sql` 里复制对应的块单独执行。
注意：造数脚本（setup）必须和断言脚本一起跑，否则断言查不到数据。

## 五、怎么判断通过

断言脚本的最后一条 SELECT 会返回这样一行：

| actual | expected | verdict |
| --- | --- | --- |
| 3 | 3 | PASS |

**判定规则**（与生成端一致）：

- 条数、唯一性、非空、值域、时序类：`actual` 必须**完全等于** `expected`
- 勾稽类：允许相对误差 0.1%（`|actual-expected| <= |expected| × 0.001`）
- 精度类：允许绝对误差 0.01

如果 `verdict` 为 `FAIL`，说明数据不符合预期。
`01_cases.csv` 里每条用例都写了**预期说明**和**排查方向**，可以据此定位问题。

## 六、怎么回填结果

打开 `03_result_template.csv`，为每条用例填两列：

- **实际值**：断言脚本返回的 `actual`
- **结论**：`PASS` / `FAIL` / `ERROR`（执行报错） / `SKIP`（跳过）

可选的"备注"列写下异常现象。填完把文件发回，导入后会自动生成执行报告。

## 七、注意事项

1. **不要在生产库跑**。造数脚本会 INSERT/DELETE 数据，虽然有清理和回滚设计，
   但一次误操作就是事故。
2. **断言结果异常（ERROR）通常是环境问题**：表名不对、字段不存在、权限不足。
   先看报错信息，不要直接判 FAIL。
3. **期望值需要业务确认**。自动生成的期望值来自两类依据：由造数推算（可验算）、
   由业务规则要求（如"违规条数应为 0"）。`01_cases.csv` 的"依据"列标了来源，
   标"模型推断"的需要人工核实后再当验收标准。

---

生成工具：数据表处理测试工坊
"""


def _cases_csv(project: Project) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["用例编号", "所属功能点", "用例标题", "维度", "断言类型",
                "容差", "期望值", "预期说明", "依据", "优先级", "涉及表"])
    basis_label = {
        "derived_from_data": "造数推算", "from_requirement": "需求原文",
        "from_rules": "业务规则", "from_dictionary": "数据字典",
        "model_inferred": "模型推断（需确认）",
    }
    for fp in project.points:
        tables = ", ".join((fp.source_tables or []) + ([fp.target_table] if fp.target_table else []))
        for c in fp.cases:
            tol = parse_tol(c.tolerance_type, c.tolerance_value)
            w.writerow([
                c.case_code, _csv_safe(fp.name), _csv_safe(c.title),
                label(DIMENSION_LABELS, c.dimension),
                label(ASSERTION_LABELS, c.assertion_kind),
                tol.describe(), _csv_safe(c.expected_value) or (
                    "执行时取源表合计" if c.assertion_kind == "reconcile" else ""),
                _csv_safe((c.expected_desc or "").replace("\n", " ")),
                basis_label.get(c.value_basis or "", "未标注"),
                c.priority, tables,
            ])
    return buf.getvalue()


def _assertions_sql(project: Project) -> str:
    lines = [
        "-- " + "=" * 74,
        f"-- {project.name} · 断言脚本",
        f"-- 目标数据库：{project.dialect}",
        f"-- 生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
        "--",
        ("-- 每个用例一条 SELECT：actual=违规条数，expected=0。"
         if getattr(project, "readonly_mode", True) is not False else
         "-- 每个用例包含：造数、断言、清理。断言返回 actual/expected/verdict 三列。"),
        ("-- 只读核查：本文件只有 SELECT 语句，不会修改任何数据。"
         if getattr(project, "readonly_mode", True) is not False else
         "-- 仅限测试库执行；建议整包在一个事务里跑完后 ROLLBACK。"),
        "-- " + "=" * 74,
        "",
    ]
    for fp in project.points:
        lines += [
            "-- " + "-" * 74,
            f"-- 功能点 {fp.seq}：{fp.name}　[{label(DTU_LABELS, fp.dtu_type)}]",
            f"-- 逻辑：{fp.logic_summary}",
            "-- " + "-" * 74,
            "",
        ]
        for c in fp.cases:
            tol = parse_tol(c.tolerance_type, c.tolerance_value)
            exp_shown = c.expected_value or (
                "执行后取源表合计" if c.assertion_kind == "reconcile" else "—")
            lines += [
                f"/* ===== {c.case_code}　{c.title}",
                f"   维度：{label(DIMENSION_LABELS, c.dimension)}　"
                f"断言：{label(ASSERTION_LABELS, c.assertion_kind)}　容差：{tol.describe()}",
                f"   预期：{c.expected_desc}",
                f"   预期值：{exp_shown}　优先级：{c.priority}",
                "*/",
            ]
            sc = c.script
            if not sc:
                lines += ["-- （该用例尚未生成 SQL）", ""]
                continue
            if sc.setup_sql:
                lines += ["-- [1] 造数", sc.setup_sql.strip().rstrip(";") + ";", ""]
            if sc.act_sql:
                lines += ["-- [2] 触发加工", sc.act_sql.strip().rstrip(";") + ";", ""]
            lines += ["-- [3] 断言（返回 actual / expected / verdict）",
                      sc.assert_sql.strip().rstrip(";") + ";", ""]
            if sc.teardown_sql:
                lines += ["-- [4] 清理", sc.teardown_sql.strip().rstrip(";") + ";", ""]
            if sc.notes:
                lines += ["-- 备注：" + sc.notes.replace("\n", " "), ""]
            if getattr(sc, "basis", ""):
                lines += ["-- 依据：" + sc.basis.replace("\n", " "), ""]
        lines.append("")
    return "\n".join(lines)


def _result_template(project: Project) -> str:
    buf = io.StringIO()
    # 带 BOM，否则 Excel 打开中文会乱码
    buf.write("\ufeff")
    w = csv.writer(buf)
    w.writerow(["用例编号", "用例标题", "期望值", "容差", "实际值", "结论", "备注"])
    for fp in project.points:
        for c in fp.cases:
            tol = parse_tol(c.tolerance_type, c.tolerance_value)
            # 勾稽类的期望值是执行时的源表合计，不能预填 0 ——
            # 填了 0，回填时就会拿目标表合计和 0 比，整类条目必然误判。
            expected = "" if c.assertion_kind == "reconcile" else (c.expected_value or "")
            w.writerow([c.case_code, _csv_safe(c.title), _csv_safe(expected),
                        tol.describe(), "", "", ""])
    return buf.getvalue()


def build_markdown(project: Project) -> str:
    """用例文档（Markdown）：需求原文、约束、功能点、用例、SQL 五章。"""
    n_cases = sum(len(x.cases) for x in project.points)
    out = [
        f"# {project.name} — 数据加工测试用例",
        "",
        f"- 目标数据库：{project.dialect}",
        f"- 功能点：{len(project.points)} 个；用例：{n_cases} 条",
        "",
        "## 一、需求原文",
        "",
        "```",
        (project.req_text or "").strip(),
        "```",
        "",
    ]
    if (project.rule_notes or "").strip():
        out += ["## 二、业务约束与口径", "", project.rule_notes.strip(), ""]
    out += ["## 三、功能点清单", "",
            "| 序号 | 功能点 | 类型 | 模块 | 涉及表 | 优先级 |",
            "| --- | --- | --- | --- | --- | --- |"]
    for fp in project.points:
        out.append(
            f"| {fp.seq} | {fp.name} | {label(DTU_LABELS, fp.dtu_type)} | "
            f"{fp.module} | {', '.join(fp.source_tables or []) or '—'} | {fp.priority} |")
    out += ["", "## 四、测试用例明细", ""]
    for fp in project.points:
        out += [f"### {fp.seq}. {fp.name}", ""]
        if fp.logic_summary:
            out += [f"> {fp.logic_summary}", ""]
        out += ["| 编号 | 用例标题 | 维度 | 断言 | 预期结果 | 优先级 |",
                "| --- | --- | --- | --- | --- | --- |"]
        for c in fp.cases:
            exp = (c.expected_desc or "").replace("|", "／").replace("\n", " ")
            out.append(
                f"| {c.case_code} | {c.title} | {label(DIMENSION_LABELS, c.dimension)} | "
                f"{label(ASSERTION_LABELS, c.assertion_kind)} | {exp} | {c.priority} |")
        out.append("")
    out += ["## 五、SQL 脚本", ""]
    for fp in project.points:
        out += [f"### {fp.seq}. {fp.name}", ""]
        for c in fp.cases:
            out += [f"**{c.case_code}** {c.title}", "", "```sql"]
            sc = c.script
            if not sc:
                out.append("-- 未生成")
            else:
                out.append(f"-- 造数\n{sc.setup_sql}".strip())
                out.append(f"\n-- 断言\n{sc.assert_sql}".strip())
                if sc.teardown_sql:
                    out.append(f"\n-- 清理\n{sc.teardown_sql}".strip())
            out += ["```", ""]
    return "\n".join(out)


def build_package(db: Session, project: Project) -> tuple[Path, dict]:
    """生成 zip 交付包，返回 (路径, 统计)。"""
    # 证据门：审计有硬错误（编造引文/幻影表/断言无契约）时，整包拒绝导出。
    # API 层也查一次，这里是防"直接调用 build_package"的旁路。
    from .audit import audit_project
    ar = audit_project(project, db=db)
    if ar.errors:
        sample = "；".join(f"{f.ref}：{f.message}" for f in ar.errors[:3])
        raise ValueError(
            f"可追溯性审计发现 {len(ar.errors)} 处硬错误，已拒绝导出：{sample}")

    # 交付包头部写的是"本文件只有 SELECT"。这句话不能只是文案：
    # 手改过的脚本若混进了增删改，整包拒绝导出，否则就是把假承诺发给内网。
    if getattr(project, "readonly_mode", True) is not False:
        from . import readonly_sql
        bad = readonly_sql.project_violations(project)
        if bad:
            sample = "；".join(bad[:5]) + ("…" if len(bad) > 5 else "")
            raise ValueError(f"只读模式下发现非查询语句，已拒绝导出：{sample}")

    DELIVER_DIR.mkdir(parents=True, exist_ok=True)
    stats = {
        "points": len(project.points),
        "cases": sum(len(p.cases) for p in project.points),
        "sql": sum(1 for p in project.points for c in p.cases if c.script),
        "tables": len({t for p in project.points
                       for t in (list(p.source_tables or []) + ([p.target_table] if p.target_table else []))}),
    }
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = "".join(ch for ch in project.name if ch not in r'\/:*?"<>|')[:40] or "package"
    path = DELIVER_DIR / f"{stamp}_{safe}.zip"

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("00_README.md", _readme(project, stats))
        z.writestr("01_cases.csv", "\ufeff" + _cases_csv(project))
        z.writestr("02_assertions.sql", _assertions_sql(project))
        z.writestr("03_result_template.csv", _result_template(project))
    return path, stats
