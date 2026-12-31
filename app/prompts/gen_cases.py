"""功能点 → 测试用例 的提示词。

维度设计针对数据加工，而非页面交互：
- normal    一笔典型数据走完全流程，结果正确
- boundary  0 / 负数 / NULL / 空串 / 超长 / 精度边界
- exception 脏数据：主键重复、格式非法、孤儿记录、类型越界
- reconcile 勾稽：明细汇总对不上时能否发现
- idempotent 重跑：同一批数据跑两次结果不变、不翻倍
- timeliness 时效：生效失效日期、批次日期、迟到数据

每个用例都必须落到一个 assertion_kind，因为它决定 SQL 断言骨架 ——
"预期结果正确"这种无法判定的话在这里没有生存空间。
"""
from __future__ import annotations

from .style import STYLE_RULES

DIMENSIONS = {
    "normal": "正常路径：一批典型数据完整走完变换，结果符合口径",
    "boundary": "边界值：0、负数、NULL、空串、超长、精度临界（如 18,2 的分位）、极值",
    "exception": "异常脏数据：主键重复、格式非法、孤儿记录、类型越界、超范围码值",
    "reconcile": "勾稽对账：明细之和与汇总值、期初+发生=期末、分组小计与总计",
    "idempotent": "幂等重跑：同批次重复执行不产生重复数据、结果不翻倍",
    "timeliness": "时效与时序：生效/失效日期、批次日期归属、迟到数据落哪个分区",
}

#: 只读核查模式下的维度。与造数维度的区别：不构造数据，只数"有多少条不符合口径"，
#: 因此期望值恒为 0，也不需要 setup / teardown。
READONLY_DIMENSIONS = {
    "not_null": "必填字段空值：关键字段为 NULL 的条数应为 0",
    "unique": "业务键唯一：同一主键出现多次的组数应为 0",
    "domain": "码值合法：取值不在数据字典值域内的条数应为 0",
    "coverage": "孤儿数据：目标表有、源表找不到对应业务键的条数应为 0",
    "reconcile": "勾稽一致：目标表与源表的金额合计差额应在容差内（expected_value 留空，执行时取源表合计）",
    "timeliness": "时序合法：结束日期早于开始日期、批次日期错位的条数应为 0",
    "post_filter": "过滤结果正确性：加工后剩余记录中仍不满足过滤条件的条数应为 0",
    "direction": "打标方向一致性：源表有记录而目标未标记、或源表无记录而目标已标记的条数应为 0",
}

ASSERTION_KINDS = {
    "count": "结果条数是否等于期望条数",
    "unique": "指定键是否唯一（重复条数应为 0）",
    "not_null": "关键字段空值条数是否为 0",
    "reconcile": "两个口径的数值是否相等（差额为 0）",
    "domain": "字段取值是否都落在允许集合内（越界条数为 0）",
    "compare": "按主键关联两表比对标记值，方向不一致条数应为 0（direction 维度用这个）",
    "idempotent": "重复执行后条数/金额与首次一致（差值为 0）",
    "numeric": "精度与舍入是否符合规则（差额在容差内）",
    "timeliness": "日期归属是否正确（落在错误日期区间的条数为 0）",
}

SYSTEM = """你是一名数据仓库测试设计专家，为数据加工逻辑设计可被 SQL 直接验证的用例。

输出会被程序解析成 JSON，不要输出任何解释性文字。

【最重要：每一条期望值都必须能说清来源】
程序会按你标注的 value_basis 逐条核对。判定标准：

  derived_from_data  期望值由你设计的造数推算得出 —— 必须能写出算式。
                     例：造数余额 1000+500，期望汇总 1500。期望值必须能由造数算式推出。
  from_requirement   需求原文明确写了这个值或规则（如"差额应为 0"）。
                     程序会核对原文里是否真有这句。
  from_rules         业务约束段落里明确规定。
  from_dictionary    依据上下文里【数据字典补充】给出的码值/关联（跨项目沉淀的硬事实）。
                     只有上下文确实提供了该码值/关联时才能用，并在 expected_desc 里写明取自字典。
  model_inferred     以上都不是，你按经验估的。
                     **允许使用，但必须在 expected_desc 里写明"此值需人工确认"**，
                     界面上会被标黄。

严禁把 model_inferred 伪装成 from_requirement —— 这是最严重的一类失真：
一个编造的期望值被当成需求规定，会让人按错误的标准去验收。

铁律：
1. 每条用例的 test_data_desc 必须写成**可以据此写出 INSERT/UPDATE 的具体取值**，
   不能只写"准备一些测试数据"。例："插入 3 条：ACCT_NO='A001' BAL_AMT=1000.00 STAT_CD='1'；
   A002 余额 0；A003 余额 -50（异常负数）。"
2. expected_desc 必须二元可判定：条数等于几、差额为 0、哪些字段该是什么值。
   严禁出现"结果正确""符合预期""显示正常"这类无法证伪的表述。
3. 造数描述里提到的字段名，必须是 DDL 里真实存在的字段 —— 程序会扫描核对。
4. 用例之间的测试数据不能互相污染（若会污染，在 precondition 里写明需要先清理）。
5. 只为这个功能点设计用例，不要扩展去测别的功能点。
6. 维度必须真正体现该维度的特征：boundary 用例里必须有边界值，exception 用例里必须有脏数据，
   不要换个标题重复 normal 的内容。

""" + STYLE_RULES


def build(
    fp: dict,
    ddl_text: str,
    dimension_plan: list[str],
    rule_notes: str = "",
    readonly: bool = False,
    slots: list | None = None,
    builtin_rules: str = "",
) -> tuple[str, str]:
    dim_src = READONLY_DIMENSIONS if readonly else DIMENSIONS
    dim_block = "\n".join(f"- {d}：{dim_src[d]}" for d in dimension_plan if d in dim_src)
    slot_block = ""
    if slots:
        slot_block = "\n".join(
            f"- {s.key}｜维度 {s.dimension}｜断言 {s.assertion_kind}｜{s.label}：{s.hint}"
            f"｜通过条件：{s.expected_desc}"
            for s in slots)
        dims_used = sorted({s.dimension for s in slots})
    else:
        dims_used = dimension_plan
    kind_block = "\n".join(f"  - {k}：{v}" for k, v in ASSERTION_KINDS.items())
    ro_block = ""
    if readonly:
        ro_block = """
【只读核查模式 · 最高优先级，覆盖下面所有关于造数的描述】
- 本批用例用于验证**已有数据**是否符合口径，不允许构造或修改任何数据。
- 违规条数类用例的期望值是「违规条数 = 0」，这是业务规则本身决定的，
  因此 value_basis 一律填 from_rules；勾稽类例外：其 expected_value **必须留空**，
  因为它比对的是目标表与源表的实时合计，固定值一定是错的。
- 维度只能用上面列出的只读维度。
- assertion_kind 对应关系：direction 用 compare；post_filter 用 domain 或 count；
  其余维度与维度同名。不要把 direction 写成 count，否则会退化成只数条数。
- test_data_desc 直接写要数的对象、条件和范围，不要写"插入几行什么数据"，也不要加"核查口径："前缀。
- precondition 写"只读查询现有数据"这类短语，不超过 20 字。
- 打标/衍生类：至少一条用例校验目标表的标记方向（源表有记录则该指标结果为 1，
  源表无记录则结果不为 1 或不存在）。目标表未确定时，使用候选目标表并注明"目标表待确认"。
  目标表是 INDEX_ENNM/INDEX_RESULT 这类纵表时，必须写明要核对的指标英文名，
  该值只能来自功能点里的「指标英文名称：XXX」；没有这个依据就不要猜指标名。
- 过滤类：至少一条用例校验加工后剩余记录全部满足过滤条件，不能只查源字段值域。
- 汇总类：至少一条用例校验分组键唯一，避免一个分组被拆成多行。
"""

    rules = ""
    if rule_notes and rule_notes.strip():
        rules = f"\n【业务约束（优先遵守）】\n{rule_notes.strip()}\n"
    if builtin_rules and builtin_rules.strip():
        rules += builtin_rules

    system = SYSTEM + ro_block

    target = fp.get('target_table') or '未提供'
    cands = [c for c in (fp.get('target_candidates') or []) if c]
    if cands and not fp.get('target_table'):
        target += '（未确定；候选结果表：' + '、'.join(cands) + '，需确认）'

    slot_section = (f"""【必须覆盖的用例槽位（每个槽位恰好 1 条，slot 字段填 key，不要多也不要少）】
{slot_block}

用例总数必须等于 {len(slots)} 条；direction 的两个方向、post_filter 的日期/业务条件分别占一个槽位。
rule.* 槽位来自内置规则库：一条用例要覆盖该槽位提示里列出的全部字段与约束，不得只挑其中一个字段。
""" if slots else f"""【本次需要覆盖的维度（每个维度至少 1 条用例）】
{dim_block}
""")
    slot_field = '  "slot": "上面列出的槽位 key",\n' if slots else ""
    case_count_rule = (f"6. 用例数必须恰好 {len(slots)} 条，每个槽位一条；多出来的不要输出，缺少的请补齐。"
                       if slots else
                       f"6. 同一功能点的用例数控制在 {len(dimension_plan)}~{max(3, len(dimension_plan) * 2)} 条，\n   不要为凑数把同一件事写三遍。")

    user = f"""【功能点】
名称：{fp.get('name','')}
类型：{fp.get('dtu_type','')}
模块：{fp.get('module','')}
涉及源表：{', '.join(fp.get('source_tables') or []) or '（未提供）'}
目标表：{target}
变换逻辑：{fp.get('logic_summary','')}
建议断言角度：{', '.join(fp.get('assertion_hints') or [])}

【相关表结构 DDL】
{ddl_text.strip()}
{rules}
{slot_section}
【断言类型断言（assertion_kind）必须从中选一个，它决定后续 SQL 的骨架】
{kind_block}

【设计要求】
1. title：写清对象、条件和判定，一句话不超过 40 个汉字，不使用箭头。
   例："有效账户余额 1000，汇总后 TOTAL_BAL 应为 1000"、"余额为负的账户不计入汇总"。
2. precondition：只写必要的前置条件，如"取当日分区"、"只读查询现有数据"，不超过 20 字。
3. test_data_desc：直接写查什么或造什么，不写"核查口径："前缀，不写空泛分析；
   校验对象、条件、范围必须写全，最多 160 字；条件多时优先保证条件完整，不要为短删条件。
4. expected_desc + expected_value：expected_desc 用一两句话说清通过条件，不超过 80 字，
   不写"即判定失败"；expected_value 写期望的**标量数值**（如 "1000.00"、"0"、"3"）；
   若断言是逐行比对无法转成标量，expected_value 留空并在 expected_desc 里写清比对规则。
   value_basis 必须从五个枚举里选一个，如实标注这个值是怎么来的（见开头说明）。
5. priority：P0 覆盖主干与资金准确性，P1 覆盖常规异常，P2 覆盖边缘场景。
{case_count_rule}
7. 用例验证的是"变换结果"，不是源表字段清单。优先查目标表或加工后的结果；
   目标表未确定时，至少验证变换条件本身（过滤后结果、打标方向、分组唯一），
   不要用性别、申请类型这类与变换无关的字段凑数。

【输出 JSON 结构】
{{"cases": [{{
  "title": "string",
  "dimension": "{'|'.join(dims_used)}",
  "assertion_kind": "count|unique|not_null|reconcile|domain|compare|idempotent|numeric|timeliness|coverage",
{slot_field}
  "precondition": "string",
  "test_data_desc": "string",
  "expected_desc": "string",
  "expected_value": "string",
  "value_basis": "derived_from_data|from_requirement|from_rules|from_dictionary|model_inferred",
  "priority": "P0|P1|P2"
}}]}}
"""
    return system, user
