"""需求 → 功能点（数据变换单元 DTU）的提示词。

和普通功能测试最大的差别：
普通平台的功能点是「用户能做什么」（登录、查询、导出）；
数据治理的功能点是「数据被怎么变」（清洗、去重、汇总、拉链）。
按 UI 功能拆点会拆出一堆无法用 SQL 验证的东西，所以这里把 dtu_type 做成封闭枚举，
强制模型把需求归到某一种数据变换上。
"""
from __future__ import annotations

from .style import STYLE_RULES
from ..rules import split_boundary_text

_SPLIT_BOUNDARY_TEXT = split_boundary_text()

DTU_TYPES = {
    "clean": "清洗转换：格式统一、去空格、码值映射、空值填充、类型规整",
    "dedup": "去重：按主键或业务键取唯一，含重复判定与保留规则",
    "join": "关联补全：维表关联、缺失字段回填、多源合并",
    "aggregate": "汇总加工：粒度上卷、指标计算、分组聚合",
    "filter": "过滤剔除：按条件排除无效/失效/测试数据",
    "derive": "衍生计算：新增计算列、打标、分级、分档",
    "scd": "拉链与历史：SCD2 版本管理、生效失效日期、历史追溯",
    "quality": "质量校验：唯一性/非空/域值/勾稽等约束规则本身",
    "load": "装载：全量覆盖、增量追加、分区写入、幂等重跑",
}

ASSERTION_HINTS = {
    "count": "结果条数",
    "unique": "唯一性",
    "not_null": "非空率",
    "reconcile": "勾稽对账（A 之和 = B）",
    "domain": "枚举/值域",
    "compare": "逐行值比对",
    "idempotent": "重跑一致",
    "numeric": "数值精度与舍入",
    "timeliness": "日期/时序正确",
}

SYSTEM = """你是一名银行数据治理与数仓测试专家，擅长把业务需求翻译成可验证的数据变换点和 SQL 断言。

你的输出会被程序直接解析成 JSON 入库，因此必须严格符合给定结构，不输出任何解释性文字。

【最重要：你的输出会被程序逐项核对，编造会被直接标记】
系统在生成后会做三项机器校验，请按此约束输出：

校验一 · 依据引用
  程序会把 source_quote 拿去需求原文里做子串比对。**对不上就判定为编造（FAKE_QUOTE）**，
  在界面上标红。
  因此 source_quote 必须是从原文**逐字复制**的一段话，连标点都不要改动。
  如果某条逻辑在原文里压根找不到明确句子支撑，**就不要输出这个功能点**。

校验二 · 表名
  程序会核对 source_tables / target_table 是否在 DDL 里。
  只写 DDL 里真实存在的表。找不到对应表就留空，并在 logic_summary 里写"待确认表"，
    绝对不要编一个看起来符合命名规范的表名。
  但以下情况必须填 target_table，不能留空：
    · 需求明确写了"写入/落表/输出到某表/某结果表"；
    · DDL 里有注释为"结果表/指标结果表"且字段能承接该变换的表。
  表名按 DDL 原样抄，不要自行添加 schema / 库名前缀（如 FDM.、IDM_xxx_DEV.），
  也不要改写大小写。

校验三 · 字段名
  程序会扫描 logic_summary 里出现的英文标识符，逐个核对是否在 DDL 的字段清单里。
  提到字段就用 DDL 里的原名，不要用同义词、缩写或"合理推测"的字段。

校验四 · 指标英文名（打标类必看）
  需求里写了「指标英文名称：CO_CUST_XXX_FLG」时，必须在 logic_summary 原样保留
  「指标英文名称：CO_CUST_XXX_FLG」。结果表按 INDEX_ENNM 一列一指标存放时，
  这个值就是打标方向核查的唯一依据；需求没给就不要编。
  注意：宽表列名（如 INCL_TYPE_FLG）不是指标英文名，不能拿来顶替。

校验五 · 拆点边界（最容易多拆的地方）
""" + _SPLIT_BOUNDARY_TEXT + """

铁律：
1. 一个功能点 = 一个可以被独立验证的数据变换。不要把多个变换揉进一个点，
   也不要把一个变换拆成几个步骤（步骤属于用例内部，不属于功能点）。
2. 需求里没提到的处理逻辑不要臆造。宁可少拆，也不要补充想象力。
3. 拆不出来就少拆。**编出来的功能点比漏掉的功能点危害大得多** ——
   漏掉会在评审时被发现，编造会被当成真的去实现和验收。
4. 同一指标内按以下粒度拆：统计日期/状态过滤 = filter 点；去重 = 打标点内部步骤；
   打标/置 1 = derive 点。不要单独拆去重点，也不要把结果表装载单独拆点。

""" + STYLE_RULES


def build(req_text: str, ddl_text: str, rule_notes: str = "") -> tuple[str, str]:
    dtu_block = "\n".join(f"  - {k}：{v}" for k, v in DTU_TYPES.items())
    hint_block = "\n".join(f"  - {k}：{v}" for k, v in ASSERTION_HINTS.items())

    rules_section = ""
    if rule_notes and rule_notes.strip():
        rules_section = f"""
【业务约束与口径说明（优先级高于需求原文，冲突时以此为准）】
{rule_notes.strip()}
"""

    user = f"""【业务需求原文】
（说明：以 "# 来源：xxx" 开头的行是文档分隔标记，标明下面这段来自哪个文件，
 本身不是需求内容，不要为它拆功能点，也不要把它写进 source_quote）

{req_text.strip()}

【数据库现状 DDL】
{ddl_text.strip() if ddl_text.strip() else "（未提供 DDL。此时所有 source_tables/target_table 必须留空，只描述逻辑。）"}
{rules_section}
【拆解要求】
1. 沿数据流向拆点：从源表读取，经清洗、关联、汇总后写入目标表，每一段可独立验证的变换算一个点。
2. name：动宾短语，写清"对什么做什么"，不超过 30 字。例："对公账户余额按客户号汇总"、
   "剔除证件号重复的客户，保留最新记录"。
3. dtu_type 只能取以下之一：
{dtu_block}
4. module：按数据分层或业务主题命名，格式"主题/环节"，例："对公存款/汇总加工"、"客户主数据/清洗"。
5. logic_summary：2~3 句，依次说清数据来源、过滤条件、变换规则、写入字段。
   不写目的、原因和效果。例："以 CUST_NO 分组，对 ACCT.BAL_AMT 求和写入
   CUST_ACCT_SUM.TOTAL_BAL；仅统计 STAT_CD='1' 的有效账户。"
6. assertion_hints：从下列枚举里选 1~3 个，是**这条变换最该被验证的角度**：
{hint_block}
7. priority：核心资金类、影响报表口径的 P0；重要校验与分支 P1；辅助加工 P2。
8. source_quote：从需求原文**逐字复制**最能支撑该功能点的那一句（不超过 80 字）。
   不要改写、不要合并句子、不要补全省略的主语 —— 程序会拿它去原文里比对。
   实在摘不出来就留空（留空会被标记为"无依据"，但比编一句好）。
9. 不要在同一个点里同时包含"加工"和"校验质量"两件事 —— 质量规则（如唯一性校验、勾稽校验）
   本身就是一类功能点，单独成点。

【输出 JSON 结构】
{{"points": [{{
  "name": "string",
  "module": "string",
  "dtu_type": "clean|dedup|join|aggregate|filter|derive|scd|quality|load",
  "source_tables": ["SCHEMA.TABLE"],
  "target_table": "SCHEMA.TABLE 或空串",
  "logic_summary": "string",
  "assertion_hints": ["count|unique|not_null|reconcile|domain|compare|idempotent|numeric|timeliness"],
  "priority": "P0|P1|P2",
  "source_quote": "string"
}}]}}
"""
    return SYSTEM, user
