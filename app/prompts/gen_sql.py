"""测试用例 → SQL 的提示词。

最重要的一件事是**断言契约**：所有断言 SQL 必须返回一行，
包含 actual / expected / verdict 三列。

为什么非要这么死板：
如果不约定契约，模型会产出五花八门的结果集（有时返回 3 行、有时返回一个布尔、
有时返回一段文字说明），执行器就得为每种情况写特判，自动比对根本做不下去。
统一成 actual 与 expected 两个标量后，执行器只需比较这两个值，
无论用例是"验证条数"还是"验证勾稽"，判定逻辑都是同一条 —— 这是整套工具能闭环的地基。
"""
from __future__ import annotations

from .style import STYLE_RULES

SYSTEM = """你是资深数据仓库 SQL 工程师，为数据测试用例编写可直接执行的 SQL 脚本。

输出会被程序解析成 JSON 并直接在目标库上执行，因此必须严格符合下面的硬性约定。

【硬性约定】
1. 表名、字段名只能取自给定 DDL。DDL 里没有的对象一律不得出现，包括你"觉得应该有"的字段。
2. assert_sql 必须且只能返回**一行三列**，列名严格为 actual、expected、verdict：
   - actual：从数据库里算出来的实际值，必须是标量
   - expected：期望值，可以是常量也可以由子查询算出，必须是标量
   - verdict：CASE WHEN 判定，取值只能是字符串 'PASS' 或 'FAIL'
3. assert_sql 只允许一条 SELECT 语句。不要写多条，不要写存储过程，不要输出 PL/SQL 块。
4. 数值比较的容差已按用例给定，**必须原样套用骨架里的 CASE WHEN 条件**，
   不要自己改成 `= `、`< 0.01` 或 `Math.abs` 之类。
   当前容差：{tol_desc}。
   条数类断言容差为「精确匹配」，说明少一条或重复一条都算失败，不要擅自放宽。
5. setup_sql / teardown_sql 允许多条语句，用分号分隔。
6. 造数必须**可重复执行**：先清理再插入，或使用方言的 UPSERT；不能靠"库是干净的"这种假设。
7. 不要写 DROP TABLE / TRUNCATE 整表 / 无 WHERE 的 DELETE 或 UPDATE。
   清理只能针对本次造数插入的那些行（按主键或批次标记精确删除）。
8. SQL 必须符合目标数据库方言，不要混用其他数据库的函数与语法。
9. 不要给 SQL 加多余的注释块；确需说明的写在 notes 字段里。
10. 必须填写 basis 字段：说明断言关键取值的依据 —— 主键/关联键取自哪
    （DDL 的主键约束或需求明确的主键列）、码值范围/合法取值依据哪张字典表或哪条规则、
    日期/阈值口径出自哪条规则或需求；引用的表名/列名必须真实存在，不得编造；只写依据，不复述用例。

""" + STYLE_RULES

#: 只读模式的覆盖规则。单独成块而不是改写上面那套，是为了让"造数"与"只读核查"
#: 两套契约界线分明：混在一起写，模型会把两套要求各取一半。
READONLY_RULES = """
【只读模式 · 最高优先级，覆盖上面所有关于造数与清理的要求】
本批用例的目的是在**已有数据**上核查口径，不允许以任何方式修改数据。

1. setup_sql、act_sql、teardown_sql **必须为空字符串 ""**。
2. 任何位置都不得出现 INSERT / UPDATE / DELETE / MERGE / TRUNCATE / CREATE / DROP / ALTER / COMMIT。
3. assert_sql 只统计**违规条数**或**差额**：符合口径的写法是"数出有多少条不符合"。
   违规条数类断言 expected 恒为 0，actual 为 0 才算通过；
   勾稽类例外：actual = 目标侧金额合计，expected = 源侧金额合计（执行时实时取值，不是 0）。
4. 不要构造测试数据、不要假设数据是干净的、不要写"先插入再验证"的思路。
5. 打标方向类（assertion_kind=compare）：actual = 「源表有该业务键而目标未标记为 1」
   与「源表无该业务键而目标已标记为 1」两个方向的条数之和，expected = 0。
   必须把源表去重后与目标表按业务键关联，两个方向都要查；
   只数目标表行数或只查源表都会漏掉反方向错误。
   目标表是 INDEX_ENNM/INDEX_RESULT 纵表时，WHERE 里的指标名只能取功能点中
   「指标英文名称：XXX」给出的值；没有这个依据就改用宽表标记列，不要猜指标名。
6. 必须填写 basis 字段：主键/业务键取自 DDL 主键约束或需求明确的主键列；
   码值范围核对依据哪张码值字典表（如 STD_CODEVL 所在表）或哪条规则；
   阈值/日期口径出自哪条规则；只写依据，不复述用例；不确定的写"待确认"，不得编造。
"""


def build(
    case: dict,
    fp: dict,
    ddl_text: str,
    rule_card: str,
    dialect_code: str,
    supports_dml: bool = True,
    table_hint: str = "",
    tol=None,
    readonly: bool = False,
    rule_ref: str = "",
) -> tuple[str, str]:
    dual = "FROM DUAL" if dialect_code in ("oracle", "dm") else ""

    # 容差判定条件由 tolerance 模块统一生成，提示词里只负责套用，
    # 避免模型自由发挥出 Math.abs 之类不存在的写法
    from ..tolerance import Tolerance
    tol = tol or Tolerance("exact", 0.0)
    cond = tol.sql_condition("t.actual", "t.expected")

    # 骨架按方言与是否有 DUAL 生成，让模型照着改，而不是自由发挥
    skeleton = f"""SELECT t.actual, t.expected,
       CASE WHEN {cond} THEN 'PASS' ELSE 'FAIL' END AS verdict
FROM (
  SELECT
    (SELECT <实际值的聚合查询>) AS actual,
    (<期望值，常量或子查询>)     AS expected
  {dual}
) t;"""

    target = fp.get('target_table') or '未提供'
    cands = [c for c in (fp.get('target_candidates') or []) if c]
    if cands and not fp.get('target_table'):
        target += ('（未确定；候选结果表：' + '、'.join(cands)
                   + '。断言优先落在候选表上，并在 notes 注明"目标表待确认"）')

    dml_note = ""
    if readonly:
        dml_note = """
【只读模式】
- setup_sql / act_sql / teardown_sql 一律输出空字符串。
- assert_sql 一条 SELECT：违规条数类 actual=违规数、expected=0；
  勾稽类 actual=目标侧合计、expected=源侧合计（实时查询，不是常量 0）。
- 不要输出任何 INSERT / UPDATE / DELETE / MERGE / DDL。
"""
    elif not supports_dml:
        dml_note = """
【本库限制：不支持 UPDATE / DELETE / MERGE】
- setup_sql 只能用 INSERT INTO ... VALUES 或 INSERT OVERWRITE / CREATE TABLE AS SELECT 造数；
- 造数前若需清理，用 DROP TABLE IF EXISTS 重建，或 INSERT OVERWRITE 覆盖整个分区；
- teardown_sql 用 DROP TABLE IF EXISTS，或留空（分区覆盖本身就是幂等的）。
"""

    # SYSTEM 是模块级常量，容差占位符在这里按本用例的实际容差插值，
    # 否则模型看到的是字面 "{tol_desc}"，容差要求等于没写。
    tol_desc = f"{tol.describe()}（{tol.type} {tol.value}）"
    system = SYSTEM.replace("{tol_desc}", tol_desc) + (READONLY_RULES if readonly else "")

    user = f"""【待验证的测试用例】
标题：{case.get('title','')}
维度：{case.get('dimension','')}
断言类型：{case.get('assertion_kind','')}
前置条件：{case.get('precondition','')}
{"核查方式" if readonly else "造数要求"}：{case.get('test_data_desc','')}
预期说明：{case.get('expected_desc','')}
预期值：{case.get('expected_value','') or '（无标量期望值，按预期说明判断）'}

【所属功能点】
名称：{fp.get('name','')}
变换逻辑：{fp.get('logic_summary','')}
源表：{', '.join(fp.get('source_tables') or []) or '未提供'}
目标表：{target}

【相关表结构 DDL】
{ddl_text.strip()}
{table_hint}{rule_ref}
{rule_card}
{dml_note}
【断言骨架（请严格套用这个结构，替换尖括号部分）】
{skeleton}

【各断言类型的 actual / expected 取法】
- count：actual = COUNT(*)，expected = 期望条数
- unique：actual = 重复键的条数（COUNT(*) - COUNT(DISTINCT key) 或分组后 HAVING>1 的计数），expected = 0
- not_null：actual = 关键字段为空的条数，expected = 0
- reconcile：actual = 明细侧求和，expected = 汇总侧的值
- domain：actual = 取值越界的条数，expected = 0
- compare：actual = 两表按主键关联后值不一致的条数，expected = 0
- idempotent：actual = 重跑后的条数或金额，expected = 首次执行的条数或金额（常量）
- numeric：actual = 实际金额，expected = 按规则舍入后的金额
- timeliness：actual = 日期归属错误的条数，expected = 0

【输出 JSON 结构】
{{"setup_sql": "{"只读模式下必须为空字符串" if readonly else "造数语句，可多条用分号分隔；不需要则空串"}",
  "act_sql": "{"只读模式下必须为空字符串" if readonly else "触发加工的语句（如执行加工逻辑/刷新），不需要则空串"}",
  "assert_sql": "断言查询，必须返回 actual/expected/verdict 一行",
  "expected_value": "从断言里能推出的期望标量值，如 '3'、'0'、'1000.00'",
  "teardown_sql": "{"只读模式下必须为空字符串" if readonly else "清理语句，可空"}",
  "notes": "只写执行注意（批次日期、依赖作业、分区选择），不超过 60 字，不复述用例；无则空串",
  "basis": "断言关键取值的依据：主键列/码值字典表/阈值出自哪条规则或需求，不复述用例"}}
"""
    return system, user
