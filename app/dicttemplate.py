"""数据字典模板导出。

场景决定形态：这份 Excel 是**发给别人填**的，不是自己看的。
所以三件事必须做到：
1. 一页纸讲清楚"为什么需要这些列"，不然对方只会把表结构导出发过来，缺值域和关联；
2. 有可直接照抄的填写范例，用真实表名，不用 ABC 占位；
3. 表头与 ingest 的识别别名严格对齐 —— 对方填完传回来，解析器要能直接读。
"""
from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

# 与 ingest._HEADER_KEYS 的别名保持一致。改这里必须同步改那边，
# 否则模板填回来解析不出表（表头认不出来 = 整份数据字典白填）
COLUMNS: list[tuple[str, int, str]] = [
    ("表名", 34, "英文表名，必填"),
    ("表中文名", 22, "这张表是干什么的"),
    ("字段名", 24, "英文，一律大写"),
    ("字段中文名", 18, "字段的业务含义"),
    ("数据类型", 14, "VARCHAR2 / NUMBER / DATE 等"),
    ("长度", 12, "如 32、18,2；无限制可空"),
    ("主键", 8, "是 / 否"),
    ("可空", 8, "是 / 否"),
    ("值域", 34, "枚举取值，写法 0=销户,1=正常,2=冻结"),
    ("关联", 30, "指向 ODS_CUST.CUST_NO 这种"),
    ("说明", 30, "补充说明，可空"),
]

# 用真实表做范例。占位的 ABC 表对方看不懂要填到什么细度，
# 拿他自己系统的表举例才有说服力
SAMPLE_ROWS: list[list[str]] = [
    ["FDM_DEMO_SHARE_ACCT_INF", "示例账户信息", "SRCPT_ACCT_NO", "示例账号",
     "VARCHAR2", "32", "是", "否", "", "", "主键"],
    ["FDM_DEMO_SHARE_ACCT_INF", "示例账户信息", "SHRH_NM", "股东名称",
     "VARCHAR2", "300", "否", "是", "", "", "含空格，需清洗"],
    ["FDM_DEMO_SHARE_ACCT_INF", "示例账户信息", "SHRH_STK_PCT", "股东占股比例",
     "NUMBER", "18,6", "否", "是", "0~100，可大于 1", "", "授信取 >1% 的股东"],
    ["FDM_DEMO_SHARE_ACCT_INF", "示例账户信息", "ACCT_STAT_CD", "账户状态",
     "VARCHAR2", "4", "否", "是", "0=销户,1=正常,2=冻结", "", "只取正常状态"],
    ["IDM_DEMO_CUST_RES", "对公客户指标结果表", "CUST_NO", "客户号",
     "VARCHAR2", "32", "是", "否", "", "FDM_CUST.CUST_NO", "关联客户主表"],
    ["IDM_DEMO_CUST_RES", "对公客户指标结果表", "INCL_TYPE_FLG", "普惠型企业标志",
     "VARCHAR2", "2", "否", "是", "1=是,0=否", "", "指标输出字段"],
]

TITLE = "数据字典填写模板"

INSTRUCTIONS: list[tuple[str, str]] = [
    ("一、这份表用来做什么",
     "测试工具要根据字段的真实约束来自动造测试数据，再验证加工逻辑是否正确。"
     "如果只有表名和字段名，没有「值域」和「关联」，造出来的数据会违反码值约束、"
     "或者跨表关联不上，测试结果就不可信。"),
    ("二、必填的列",
     "表名、字段名、数据类型 —— 这三列缺一行，这个字段就用不了。\n"
     "主键、可空 —— 决定造数时能不能给空值。\n"
     "值域 —— 有枚举约束的必须填，没有的（金额、日期、名称）留空即可。\n"
     "关联 —— 外键字段填上它指向哪张表的哪个字段。"),
    ("三、值域怎么写",
     "格式：码值=含义，多个用逗号隔开。例如：\n"
     "　　0=销户,1=正常,2=冻结\n"
     "　　1=对公,2=同业,3=个人\n"
     "如果码值很多（超过 20 个），只写测试会用到的几个，并在「说明」里注明还有哪些。"),
    ("四、关联怎么写",
     "格式：表名.字段名。例如：\n"
     "　　ODS_CUST.CUST_NO\n"
     "只填父表的字段，不用写 JOIN 条件 —— 工具会按同名字段自动关联。"),
    ("五、常见的填错方式",
     "× 一行写多个字段 —— 一行只能一个字段，同一张表多行靠表名列区分\n"
     "× 值域写「见码表」「详见附件」 —— 工具读不到码表，请把码值展开写\n"
     "× 表名带 schema 前缀（如 FDM.ODS_ACCT） —— 除非确实需要，一般不带\n"
     "× 数据类型写中文（如「字符型」） —— 也支持，但优先填数据库里的真实类型"),
    ("六、怎么交回",
     "填完直接把这个 Excel 发回来即可，不用改格式、不用转 PDF。"
     "Sheet2「数据字典」里原有的示例行可以删掉。"),
]

HEAD_FILL = PatternFill("solid", fgColor="2F3B52")
NOTE_FILL = PatternFill("solid", fgColor="F4F6F9")
SAMPLE_FILL = PatternFill("solid", fgColor="FFFDF5")
THIN = Side(style="thin", color="D8DCE3")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def _sheet_guide(wb: Workbook) -> None:
    ws = wb.active
    ws.title = "填写说明"
    ws.sheet_view.showGridLines = False
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 96

    ws["A1"] = TITLE
    ws["A1"].font = Font(size=16, bold=True, color="1F2937")
    ws.merge_cells("A1:B1")
    ws.row_dimensions[1].height = 30

    ws["A2"] = "填完回传 Excel 即可，不要转成 PDF，也不要改 Sheet 名。"
    ws["A2"].font = Font(size=10, color="6B7280")
    ws.merge_cells("A2:B2")

    r = 4
    for head, body in INSTRUCTIONS:
        ws.cell(r, 1, head).font = Font(size=11, bold=True, color="2F3B52")
        ws.cell(r, 1).alignment = Alignment(vertical="top")
        ws.cell(r, 2, body).alignment = Alignment(wrap_text=True, vertical="top")
        ws.cell(r, 2).font = Font(size=10.5, color="374151")
        lines = body.count("\n") + 1 + len(body) // 52
        ws.row_dimensions[r].height = max(20, lines * 16)
        r += 2


def _sheet_data(wb: Workbook, extra_tables: list[str] | None = None) -> None:
    ws = wb.create_sheet("数据字典")
    ws.sheet_view.showGridLines = False

    ws.append([c[0] for c in COLUMNS])
    for i, (_, width, note) in enumerate(COLUMNS, start=1):
        cell = ws.cell(1, i)
        cell.font = Font(bold=True, color="FFFFFF", size=10.5)
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        cell.comment = None
        ws.column_dimensions[get_column_letter(i)].width = width
        # 表头批注写填写要求，比只在说明页讲更就近
        if note:
            from openpyxl.comments import Comment
            cell.comment = Comment(note, "模板")
    ws.row_dimensions[1].height = 26

    row = 2
    for data in SAMPLE_ROWS:
        for i, v in enumerate(data, start=1):
            cell = ws.cell(row, i, v)
            cell.fill = SAMPLE_FILL
            cell.font = Font(size=10, color="4B5563")
            cell.border = BORDER
            cell.alignment = Alignment(vertical="center", wrap_text=False)
        row += 1

    # 待补充的表：只给表名，字段留空，对方照着示例往下填
    for tname in (extra_tables or []):
        for i in range(len(COLUMNS)):
            cell = ws.cell(row, i + 1, tname if i == 0 else "")
            cell.fill = NOTE_FILL
            cell.border = BORDER
            cell.font = Font(size=10, color="9CA3AF", italic=True)
        row += 1

    # 空行撑到 200 行，把格式预先铺好，对方直接填不用调格式
    for rr in range(row, row + 200):
        for i in range(len(COLUMNS)):
            ws.cell(rr, i + 1).border = BORDER
            ws.cell(rr, i + 1).font = Font(size=10)

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}1"


def build(path: Path, extra_tables: list[str] | None = None) -> Path:
    wb = Workbook()
    _sheet_guide(wb)
    _sheet_data(wb, extra_tables)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def build_from_project(path: Path, ddl_text: str) -> Path:
    """按项目已有的表结构预填字段，值域/关联留空待补。

    比给一张白纸有用：对方只需要在已列出的字段后面补两列，
    不用重新敲一遍字段名（敲错一个字母，后面生成的 SQL 就全错）。
    """
    from . import ddl as ddlmod

    wb = Workbook()
    _sheet_guide(wb)
    _sheet_data(wb, None)

    ws = wb["数据字典"]
    # 清掉示例行，改成真实字段
    for rr in range(ws.max_row, 1, -1):
        ws.delete_rows(rr)

    tables = ddlmod.parse_ddl(ddl_text)
    if not tables:
        _sheet_data(wb, None)
        path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(path)
        return path

    row = 2
    for t in tables:
        for c in t.columns:
            vals = [t.full_name, t.comment, c.name, c.comment, c.type_raw,
                    "", "是" if c.is_pk else "否", "是" if c.nullable else "否",
                    c.domain, c.fk, ""]
            for i, v in enumerate(vals, start=1):
                cell = ws.cell(row, i, v)
                cell.border = BORDER
                cell.font = Font(size=10, color="374151" if i not in (9, 10) else "9CA3AF")
                if i in (9, 10) and not v:
                    # 值域和关联是待补的重点，用浅黄底标出来
                    cell.fill = SAMPLE_FILL
            row += 1

    for rr in range(row, row + 100):
        for i in range(len(COLUMNS)):
            ws.cell(rr, i + 1).border = BORDER
            ws.cell(rr, i + 1).font = Font(size=10)

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}1"
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path
