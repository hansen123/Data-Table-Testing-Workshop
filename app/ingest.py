"""文档解析：把 Word / PDF / Excel / 文本里的需求和表结构提取出来。

要解决的真实问题：
数据治理的需求文档不会给你 CREATE TABLE。表结构通常是一张 Word 表格 ——
「字段名 / 中文名 / 类型 / 长度 / 主键 / 可空」，或者干脆是一个 Excel 的表清单。
让人把这些手抄成 DDL，既费时又容易抄错字段名，而字段名错一个字，后面生成的 SQL 全废。

所以这个模块的核心不是"读文件"，是**从表格反推 DDL**：
  表头识别 → 逐行取字段 → 类型归一化 → 合成 CREATE TABLE

设计原则：解析结果必须可见、可改。
文档格式千奇百怪，指望 100% 全自动是不现实的。宁可解析出八成、把结果摊开让人补，
也不要闷头猜完直接塞进流程 —— 猜错的字段名比没解析更危险。
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------- 统一结构
@dataclass
class Block:
    """文档里的一个块：段落 / 表格 / sheet。"""
    kind: str                      # para / table
    text: str = ""
    rows: list[list[str]] = field(default_factory=list)
    source: str = ""               # 出处（"第 3 页" / "Sheet1"）


def _col_comment(c: dict) -> str:
    """拼出列的注释行，把值域和关联压成约定标记。

    DDL 语法本身表达不了"这个字段只能取 0/1/2"和"这个字段指向哪张表"，
    但这两条恰恰是造数的全部依据。用注释里的 [值域:...] [关联:...] 传递，
    ddl.parse_ddl 会再解析回来 —— 一次生成、一次读回，中间不丢信息。
    """
    cmt = re.sub(r"\s+", " ", str(c.get("comment") or "")).strip()
    marks: list[str] = []
    # 值域在 Excel 里常写成多行（"1 综合额度授信\n2 低风险额度授信"）。
    # 原样写进 DDL 注释会把一行拆成多行，后面所有列定义就都跑到注释外面去了 ——
    # 生成出来的 DDL 语法直接崩。所以先压成单行。
    dom = re.sub(r"\s*[\r\n]+\s*", "；", str(c.get("domain") or "")).strip()
    dom = re.sub(r"\s{2,}", " ", dom)
    if dom:
        # 币种这类值域有 2000 多字符、200 多行，全塞进注释会让 DDL 暴涨十倍，
        # 而造数只用得到前几个合法值
        if len(dom) > 160:
            head = dom[:150]
            cut = max(head.rfind("；"), head.rfind("，"), head.rfind(","))
            if cut > 80:
                head = head[:cut]
            total = dom.count("；") + 1
            dom = f"{head}…共{total}项"
        # 方括号会打断标记本身，换成圆括号
        marks.append(f"[值域:{dom.replace('[', '（').replace(']', '）')}]")
    fk = re.sub(r"\s+", " ", str(c.get("fk") or "")).strip()
    if fk:
        marks.append(f"[关联:{fk.replace('[', '（').replace(']', '）')}]")
    if not marks:
        return cmt
    return (cmt + "　" if cmt else "") + " ".join(marks)


@dataclass
class TableDef:
    name: str
    comment: str = ""
    columns: list[dict] = field(default_factory=list)   # {name, type, comment, pk, nullable, domain, fk}
    source: str = ""

    def to_ddl(self) -> str:
        if not self.columns:
            return ""
        # 字段名按最长对齐，读起来才像正经 DDL
        width = max(len(c["name"]) for c in self.columns) + 2
        segs: list[tuple[str, str]] = []
        for c in self.columns:
            seg = f"  {c['name']:<{width}}{c['type']}"
            if not c.get("nullable", True):
                seg += " NOT NULL"
            segs.append((seg, _col_comment(c)))

        pks = [c["name"] for c in self.columns if c.get("pk")]
        body: list[str] = []
        for i, (seg, cmt) in enumerate(segs):
            is_last = (i == len(segs) - 1) and not pks
            line = seg + ("" if is_last else ",")
            # 逗号必须在注释之前 —— 写成 "-- 账号," 会把逗号注释掉，
            # 列定义之间就没有分隔符了，整段 DDL 直接语法错误
            if cmt:
                line += f"    -- {cmt}"
            body.append(line)
        if pks:
            body.append(f"  PRIMARY KEY ({', '.join(pks)})")

        head = f"-- {self.name}" + (f"　{self.comment}" if self.comment else "")
        return "\n".join([head, f"CREATE TABLE {self.name} (", *body, ");"])


@dataclass
class IngestResult:
    ok: bool = True
    filename: str = ""
    req_text: str = ""
    ddl_text: str = ""
    tables: list[TableDef] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # 给前端展示的概览：[{kind, label, preview}]
    outline: list[dict] = field(default_factory=list)
    has_existing_ddl: bool = False

    def summary(self) -> str:
        parts = []
        if self.tables:
            cols = sum(len(t.columns) for t in self.tables)
            parts.append(f"识别 {len(self.tables)} 张表 / {cols} 个字段")
        if self.req_text.strip():
            parts.append(f"需求正文 {len(self.req_text.strip())} 字")
        if self.has_existing_ddl:
            parts.append("含现成建表语句")
        return "，".join(parts) or "未识别到有效内容"


# ---------------------------------------------------------------- 表头识别
# 需求文档里的表头写法五花八门，这里按语义归类后再取列
_HEADER_KEYS: dict[str, list[str]] = {
    # 表名/模型名列：一个 sheet 里塞多张表时靠它区分
    "table": ["模型英文名称", "模型英文名", "表英文名称", "表英文名", "表名",
              "模型名称", "table_name", "tablename", "table"],
    "name": ["字段名", "字段名称", "字段", "列名", "英文名", "英文字段", "字段英文名",
             "列", "field", "column", "field name", "name"],
    "type": ["数据类型", "字段类型", "类型", "type", "data type"],
    "comment": ["中文名", "中文名称", "字段中文名", "字段含义", "含义", "业务含义",
                "描述", "说明", "备注", "comment", "description"],
    "len": ["字段长度", "数据长度", "长度", "字节长度", "字段精度", "精度", "length", "len", "size"],
    "pk": ["主键", "是否主键", "主键标识", "pk", "primary key"],
    "nullable": ["可空", "是否可空", "允许空", "是否允许空", "非空", "null", "nullable"],
    "seq": ["序号", "编号", "no", "seq", "序"],
    # 数据字典的核心两列：值域决定造数能不能造出合法数据，关联决定多表能不能 join 上。
    # 缺了值域，造数只能靠猜码值，一跑就违反约束；缺了关联，各表主键各造各的，join 全空。
    "domain": ["值域", "取值范围", "码值", "代码", "枚举名称", "枚举名", "枚举值", "枚举", "取值", "字典值", "码表",
               "代码分类", "取值范围及含义", "值域说明", "domain", "enum"],
    "fk": ["关联", "外键", "参照", "引用", "关联表.字段", "外键关联", "fk", "reference"],
}

_TYPE_SYNONYMS: list[tuple[str, str]] = [
    (r"^(字符|字符串|文本|string|char|varchar|varchar2|nvarchar)", "VARCHAR2"),
    (r"^(数值|数字|金额|小数|decimal|numeric|number)", "NUMBER"),
    (r"^(整数|整型|int|integer|bigint|long)", "NUMBER"),
    (r"^(日期|时间|date|datetime|timestamp|time)", "DATE"),
    (r"^(布尔|bool|boolean)", "VARCHAR2"),
]


def _norm(v) -> str:
    return re.sub(r"\s+", " ", str(v or "").strip())


def _norm_lines(v) -> str:
    """归一但保留换行结构。

    值域列专用：`1 综合额度授信\n2 低风险额度授信` 里的换行就是分隔符，
    用 _norm 压成空格后，"1 综合额度授信 2 低风险额度授信" 就无法区分
    码值和含义的边界，整列值域只剩第一个码值能用。
    """
    s = str(v or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in s.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _match_header(cell: str) -> str | None:
    """判断单元格属于哪一类表头。

    匹配优先级：完全相等 > 最长前缀 > 后缀。

    为什么不能按别名的固定顺序返回第一个命中的：
    "字段" 是 name 的别名，"字段类型标准" 也以 "字段" 开头，
    如果 name 先被检查，类型列就会被误判成字段名列，整张表识别失败。
    （真实案例：股金_标准化的隐藏 Sheet1 就因为这一条，61 行表结构一个字段都没识别出来）
    改成"最长别名优先"后，"字段类型" 比 "字段" 长，类型列能正确归位。
    """
    t = _norm(cell).strip("*＊").lower().replace(" ", "")
    if not t:
        return None
    prefix_hits: list[tuple[int, str]] = []
    suffix_hits: list[tuple[int, str]] = []
    # 遍历 _HEADER_KEYS 自身而不是另写一份元组 —— 之前这份硬编码列表漏了
    # domain/fk，导致「值域」「关联」两列认不出来，要回来的数据字典里
    # 最关键的约束信息全丢（表结构能建，造数照样是瞎造）
    for key in _HEADER_KEYS:
        for alias in _HEADER_KEYS[key]:
            a = alias.lower().replace(" ", "")
            if t == a:
                return key
            # 两个字符以内的别名（no、id、序）只做完全匹配：
            # CUST_NO / ID_NO / NOTE 都会以 "no" 结尾或开头，放进来满盘误判
            if len(a) <= 2:
                continue
            if t.startswith(a):
                prefix_hits.append((len(a), key))
            # 后缀匹配只对中文别名开放。英文别名做后缀等于把所有 *NAME/*TYPE
            # 结尾的字段名都当成表头，而这类字段名在数据字典里极其常见
            elif t.endswith(a) and re.search(r"[\u4e00-\u9fa5]", a):
                suffix_hits.append((len(a), key))
    if prefix_hits:
        prefix_hits.sort(reverse=True)
        return prefix_hits[0][1]
    if suffix_hits:
        suffix_hits.sort(reverse=True)
        return suffix_hits[0][1]
    return None


def _looks_like_header_row(row: list[str]) -> bool:
    """整行是不是一个表头行（用于跳过每页重复的表头）。

    为什么要判整行而不是判单个格子：'CUST_NAME'、'CUST_TYPE'、'PRODUCT_NAME'
    这类**正常字段名**，其结尾恰好是 'name'/'type'，按单格判断会把它们当成
    重复表头直接跳过。后果是字段凭空消失、还不报错 —— 生成的 DDL 少了列，
    后面所有 SQL 和断言都建在残缺的结构上。

    整行判断的判据：至少三个格子都能认出表头类别，才算表头。
    """
    hits = 0
    for cell in row:
        if _match_header(_norm(cell)):
            hits += 1
            if hits >= 3:
                return True
    return False


def _find_header_row(rows: list[list[str]]) -> tuple[int, dict[int, str]] | None:
    """在前几行里找表头。判据：必须同时出现"字段名"和"类型"两类列。"""
    for i, row in enumerate(rows[:5]):
        mapping: dict[int, str] = {}
        for j, cell in enumerate(row):
            key = _match_header(cell)
            if key:
                # 不去重：一张表里可能同时有"模型中文名称"（表注释）
                # 和"字段中文名称"（字段注释），都属于 comment 类
                mapping[j] = key
        kinds = set(mapping.values())
        if "name" in kinds and "type" in kinds:
            return i, mapping
    return None


def _norm_type(raw: str, length: str = "", pk: bool = False) -> str:
    """把"字符型 32""VARCHAR(32)""number 18,2"统一成可执行的类型。"""
    t = _norm(raw)
    ln = _norm(length)
    if not t:
        return "VARCHAR2(200)"
    low = t.lower()

    base = "VARCHAR2"
    for pat, std in _TYPE_SYNONYMS:
        if re.match(pat, low):
            base = std
            break
    else:
        # 原文已经像类型（含数字或括号）就直接用
        if re.match(r"^[a-z]+\s*[\(\d]", low):
            return t.upper().replace(" ", "")

    # 精度：优先从 type 单元格里抠，其次看长度列
    m = re.search(r"\(([\d,\s]+)\)", t) or re.search(r"(\d+)\s*[,，]\s*(\d+)", t)
    if m:
        inner = _norm(m.group(0)).strip("()")
        return f"{base}({inner})"
    if base == "NUMBER":
        # 长度列写成 "18,2" 时必须照用，否则金额字段会退化成 NUMBER(10)，
        # 小数位被截断 —— 生成的断言差额永远对不上
        m3 = re.match(r"^(\d+)\s*[,，]\s*(\d+)$", ln)
        if m3:
            return f"NUMBER({m3.group(1)},{m3.group(2)})"
        if ln.isdigit() and len(ln) <= 3:
            return f"NUMBER({ln})"
        if re.search(r"(金额|额|价|率|余额|利息)", t):
            return "NUMBER(18,2)"
        return "NUMBER(10)"
    if base == "DATE":
        return "DATE"
    if ln.isdigit():
        n = int(ln)
        if n <= 0:
            return "VARCHAR2(200)"
        return f"VARCHAR2({min(n, 4000)})"
    m2 = re.search(r"(\d+)", t)
    if m2 and base == "VARCHAR2":
        return f"VARCHAR2({m2.group(1)})"
    return "VARCHAR2(200)" if base == "VARCHAR2" else base


def _yes(v: str) -> bool:
    t = _norm(v).lower()
    return t in ("y", "yes", "是", "✓", "√", "true", "1", "pk") or "是" in t or "主键" in t


def _cell(row: list[str], mapping: dict[int, str], key: str) -> str:
    for j, k in mapping.items():
        if k == key and j < len(row):
            return _norm(row[j])
    return ""


def _split_cols(rows: list[list[str]], head_idx: int,
                mapping: dict[int, str]) -> tuple[int | None, int | None]:
    """区分表注释列和字段注释列。

    "模型中文名称" 是表的注释，"字段中文名称" 是字段的注释，两者都归 comment 类。
    判据看表头原文里有没有"字段"二字 —— 不做这个区分，字段注释会被表注释顶掉
    （真实案例：股金 Sheet1 的 60 个字段中文名全丢）。
    """
    comment_cols = [j for j, k in mapping.items() if k == "comment"]
    field_col = next((j for j in comment_cols if "字段" in _norm(rows[head_idx][j])), None)
    table_col = next((j for j in comment_cols if j != field_col), None)
    return table_col, field_col


def tables_from_rows(rows: list[list[str]], name: str,
                     comment: str = "") -> list[TableDef]:
    """把一张表格反推成表定义，返回列表。

    为什么是列表：真实需求文档常把一个 sheet 当"字段清单"用，
    每行带一列"模型英文名称"，几十个字段横跨两三张表。
    按 sheet 名生成一张表是错的，必须按那一列分组。
    """
    found = _find_header_row(rows)
    if not found:
        return []
    head_idx, mapping = found
    table_col, field_col = _split_cols(rows, head_idx, mapping)
    group_col = next((j for j, k in mapping.items() if k == "table"), None)

    def build(sub_rows: list[list[str]], tname: str, tcomment: str) -> TableDef | None:
        cols: list[dict] = []
        seen: set[str] = set()
        for row in sub_rows:
            if not row or not any(_norm(c) for c in row):
                continue
            # 分页重复的表头行整行跳过（按整行判断，不按单格）
            if _looks_like_header_row(row):
                continue
            col_name = _cell(row, mapping, "name")
            col_type = _cell(row, mapping, "type")
            if not col_name or not col_type:
                continue
            if re.match(r"^(合计|小计|总计|说明|注)", col_name):
                continue
            # 字段名清洗：单元格里若中英文混排，取英文部分
            if re.search(r"[\u4e00-\u9fa5]", col_name) and re.search(r"[A-Za-z]", col_name):
                m_en = re.search(r"[A-Za-z][A-Za-z0-9_]*", col_name)
                if m_en:
                    col_name = m_en.group(0)
            col_name = re.sub(r"[^\w$#]", "", col_name)
            if not col_name or col_name.upper() in seen:
                continue
            seen.add(col_name.upper())

            pk = _yes(_cell(row, mapping, "pk"))
            null_raw = _cell(row, mapping, "nullable").lower()
            nullable = True
            if null_raw:
                if "非空" in null_raw or null_raw in ("n", "no", "否", "不允许"):
                    nullable = False
                elif null_raw in ("y", "yes", "是", "允许"):
                    nullable = True

            note = _cell(row, mapping, "comment") if field_col is None \
                else _norm(row[field_col]) if field_col < len(row) else ""
            dom_idx = next((j for j, k in mapping.items() if k == "domain"), None)
            dom_raw = _norm_lines(row[dom_idx]) if dom_idx is not None and dom_idx < len(row) else ""
            cols.append({
                "name": col_name.upper(),
                "type": _norm_type(col_type, _cell(row, mapping, "len"), pk),
                "comment": note or "",
                "pk": pk,
                "nullable": False if pk else nullable,
                "domain": dom_raw,
                "fk": _cell(row, mapping, "fk"),
            })
        if len(cols) < 2:
            return None
        return TableDef(name=tname, comment=tcomment, columns=cols)

    if group_col is not None:
        # 按表名列分组，组内顺序保持表格原有顺序
        order: list[str] = []
        buckets: dict[str, list[list[str]]] = {}
        for row in rows[head_idx + 1:]:
            if not row or group_col >= len(row):
                continue
            gname = _norm(row[group_col])
            if not gname:
                continue
            gname = re.sub(r"[^A-Za-z0-9_$#]", "", gname.split("（")[0])
            if not gname:
                continue
            if gname not in buckets:
                buckets[gname] = []
                order.append(gname)
            buckets[gname].append(row)
        out: list[TableDef] = []
        for gname in order:
            gcomment = ""
            if table_col is not None:
                sample = buckets[gname][0]
                if table_col < len(sample):
                    gcomment = _norm(sample[table_col])
            td = build(buckets[gname], gname, gcomment or comment)
            if td:
                out.append(td)
        return out

    tcomment = comment
    if table_col is not None and rows[head_idx + 1:]:
        sample = rows[head_idx + 1]
        if table_col < len(sample):
            tcomment = _norm(sample[table_col]) or comment
    td = build(rows[head_idx + 1:], name, tcomment)
    return [td] if td else []


# ---------------------------------------------------------------- 表名推断
_TABLE_NAME_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,}(?:_[A-Z0-9]+)+)\b")
_CN_TABLE_RE = re.compile(r"(?:表名|表名称为|表\s*名)\s*[:：]\s*([A-Za-z][\w$#]*)")


def guess_table_name(context: str, fallback: str) -> tuple[str, str]:
    """从表格上方的文字里找表名，返回 (name, comment)。"""
    m = _CN_TABLE_RE.search(context)
    if m:
        name = m.group(1).upper()
        return name, context[:60]
    # 优先含下划线的大写标识符（ODS_ACCT / DWD_CUST_ACCT_SUM）
    cands = _TABLE_NAME_RE.findall(context)
    cands = [c for c in cands if len(c) >= 4 and not re.match(r"^(CREATE|TABLE|SELECT|FROM)$", c)]

    def _cn_note(ctx: str) -> str:
        m2 = re.search(r"[（(]([^）)]{2,30})[）)]", ctx)
        return m2.group(1) if m2 else ""

    if cands:
        return cands[-1], _cn_note(context)
    return fallback, _cn_note(context)


# ---------------------------------------------------------------- 各格式读取
def _read_docx(path: Path) -> list[Block]:
    import docx
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table as DocxTable
    from docx.text.paragraph import Paragraph

    doc = docx.Document(str(path))
    blocks: list[Block] = []
    # 按 body 顺序遍历，保证段落与表格的先后关系不丢 ——
    # 表名往往写在表格正上方的段落里，顺序一乱就推断不出来
    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            text = Paragraph(child, doc).text
            if text.strip():
                blocks.append(Block(kind="para", text=text.strip()))
        elif isinstance(child, CT_Tbl):
            tbl = DocxTable(child, doc)
            rows = []
            for row in tbl.rows:
                rows.append([_norm(c.text) for c in row.cells])
            if rows:
                blocks.append(Block(kind="table", rows=rows))
    return blocks


def _in_bbox(word: dict, bbox: tuple) -> bool:
    x0, top, x1, bottom = bbox
    return (word["x0"] >= x0 - 1 and word["x1"] <= x1 + 1
            and word["top"] >= top - 1 and word["bottom"] <= bottom + 1)


def _join_words(ws: list[dict]) -> str:
    """把同一行的词拼回句子。中文之间不能插空格，英文单词之间要插。"""
    out = ""
    prev = None
    for w in ws:
        if prev is not None:
            gap = w["x0"] - prev["x1"]
            if gap > 1.5 and out and out[-1].isascii() and w["text"][:1].isascii():
                out += " "
        out += w["text"]
        prev = w
    return out


def _read_pdf(path: Path) -> list[Block]:
    """PDF 读取：表格区域和正文必须分开取。

    早期版本直接把 page.extract_text() 的每行当段落，又把表格单独加一遍 ——
    结果是表格内容既出现在需求正文里，又被当成一次表格；而且段落全排在表格前面，
    表名推断拿到的是文末的句子，表名直接错。现在按坐标统一排序。
    """
    import pdfplumber

    blocks: list[Block] = []
    with pdfplumber.open(str(path)) as pdf:
        for pno, page in enumerate(pdf.pages, start=1):
            items: list[tuple[float, str, object]] = []

            tbl_objs = page.find_tables()
            bboxes = [t.bbox for t in tbl_objs]

            # 正文：排除落在表格框内的词，再按 y 坐标聚成行
            lines: dict[int, list[dict]] = {}
            for w in page.extract_words():
                if any(_in_bbox(w, b) for b in bboxes):
                    continue
                lines.setdefault(round(w["top"] / 4), []).append(w)
            for key in sorted(lines):
                ws = sorted(lines[key], key=lambda x: x["x0"])
                text = _join_words(ws).strip()
                if text:
                    items.append((ws[0]["top"], "para", text))

            for t in tbl_objs:
                rows = [[_norm(c) for c in row] for row in (t.extract() or []) if row]
                if rows:
                    items.append((t.bbox[1], "table", rows))

            # 按纵向位置排序，保证"表标题在表格之前"这个关系成立
            items.sort(key=lambda x: x[0])
            for _, kind, payload in items:
                blocks.append(Block(kind=kind, text=payload if kind == "para" else "",
                                    rows=payload if kind == "table" else [],
                                    source=f"第 {pno} 页"))
    return blocks


# 这些 sheet 是"怎么填表"的说明，不是需求本身。把它们喂进拆点，
# 会拆出「类型 | 描述指标是业务需求还是衍生新增」这种模板条文（实测发生过）
_EXCLUDE_SHEET = re.compile(
    # 注意「字典」不能作为排除词：叫「数据字典」的 sheet 恰恰是表结构定义本身，
    # 排除它等于把要回来的数据字典又扔掉。真遇到码值字典表，多读一张表也无害
    # （后面的表结构识别会把它当普通表格，要么拍平成正文，要么因为字段不齐被跳过）。
    r"(填写说明|填写规则|填报说明|修订记录|变更记录|版本记录|分类表|码值表|模板|封面|目录|使用说明|readme)",
    re.I,
)


def _read_xlsx(path: Path) -> list[Block]:
    from openpyxl import load_workbook
    wb = load_workbook(str(path), read_only=True, data_only=True)
    blocks: list[Block] = []
    for ws in wb.worksheets:
        if _EXCLUDE_SHEET.search(ws.title):
            blocks.append(Block(kind="skip", text=ws.title, source=ws.title))
            continue
        ws.reset_dimensions()
        rows: list[list[str]] = []
        for row in ws.iter_rows(values_only=True):
            # 只做首尾去空白，**不压平换行** —— 值域列靠换行分隔
            # （"1 综合额度授信\n2 低风险额度授信"），在这里压平就等于把
            # 值域结构毁掉，后面再怎么解析都只剩第一个码值。
            # 各处在需要时各自 _norm，成本很低。
            vals = [_norm_lines(v) for v in row]
            if any(vals):
                rows.append(vals)
        if len(rows) >= 2:
            # 先放表名段落，再放表格：解析时靠"上一段"推断表名，顺序反了就推错
            blocks.append(Block(kind="para", text=f"表名：{ws.title}", source=ws.title))
            blocks.append(Block(kind="table", rows=rows, source=ws.title))
    wb.close()
    return blocks


def _read_text(path: Path) -> list[Block]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    return [Block(kind="para", text=ln.strip()) for ln in text.splitlines() if ln.strip()]


def _read_csv(path: Path, filename: str = "") -> list[Block]:
    """CSV 当单 sheet Excel 读：字段清单走表格反推 DDL，业务需求表拍平成正文。

    Excel 另存的 CSV 常见 UTF-8 带 BOM 或 GBK，按顺序兜底解码；
    单列/单行 CSV 不是表格，按文本段落喂给拆点。
    filename 传上传时的原始文件名（路由落盘用 uuid 临时名，表名仍取自原名）。
    """
    raw = path.read_bytes()
    text = None
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("CSV 文件编码无法识别，请用 UTF-8 或 GBK 保存")
    rows: list[list[str]] = []
    for row in csv.reader(io.StringIO(text)):
        vals = [_norm_lines(v) for v in row]
        if any(vals):
            rows.append(vals)
    if not rows:
        return []
    stem = Path(filename).stem if filename else path.stem
    if len(rows) >= 2 and max(len(r) for r in rows) >= 2:
        return [
            Block(kind="para", text=f"表名：{stem}", source=stem),
            Block(kind="table", rows=rows, source=stem),
        ]
    return [Block(kind="para", text=" | ".join(v for v in r if v), source=stem)
            for r in rows]


def _read_legacy_doc(path: Path):
    """旧版 .doc 是二进制复合文档，python-docx 读不了。

    直接映射到 _read_docx 会报一句看不懂的 "Package not found"，
    不如明确告诉用户"另存为 .docx"。
    """
    raise ValueError("旧版 .doc 不支持直接解析，请在 Word 里另存为 .docx 后重新上传")


_READERS = {
    ".docx": _read_docx, ".doc": _read_legacy_doc,
    ".pdf": _read_pdf,
    ".xlsx": _read_xlsx, ".xlsm": _read_xlsx,
    ".csv": _read_csv,
    ".txt": _read_text, ".md": _read_text, ".sql": _read_text,
}

#: 对外暴露的可读格式（接口校验与前端 accept 都从这里取，避免两处不一致）
READABLE_SUFFIXES = set(_READERS)


# ---------------------------------------------------------------- 组装
_CREATE_RE = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW)", re.I)

#: 单份文档拍平成需求正文的表格行上限。真实数据字典/码值映射动辄数万行，
#: 全部塞进需求正文会挤占拆点提示上下文（32MB 需求截断 2 万字后只剩字典头几行）。
_MAX_FLAT_ROWS_FOR_REQ = 5000

# 章节标题：「一、」「1.2 」「第三章」这类
_SECTION_RE = re.compile(r"^\s*(?:第[一二三四五六七八九十百]+[章节]|[一二三四五六七八九十]+[、．.]|\d+(?:\.\d+)*[、.\s])")
# 这些章节是叙述性的，不是可执行的加工规则。把它们喂给拆点逻辑，只会拆出
# 「为支撑客户视图」「本批每日跑批」这种无法验证的"功能点"，白白消耗执行时间。
_EXCLUDE_SECTION = re.compile(r"(背景|概述|简介|引言|目的|范围|总述|表结构|数据字典|字段说明|术语|参考|附录)")


def _filter_sections(paras: list[str]) -> tuple[list[str], int, bool]:
    """剔除背景/表结构说明类章节。返回 (保留段落, 跳过数, 是否触发保护)。"""
    out: list[str] = []
    skipped = 0
    skip = False
    for line in paras:
        if _SECTION_RE.match(line):
            skip = bool(_EXCLUDE_SECTION.search(line))
        if skip:
            skipped += 1
            continue
        out.append(line)
    # 保护：万一把整篇都过滤没了，说明规则判错了，宁可不过滤
    if paras and len(out) < max(3, len(paras) * 0.25):
        return paras, 0, True
    return out, skipped, False


def _extract_ddl_blocks(paras: list[str]) -> tuple[str, list[int]]:
    """把文本里现成的 CREATE TABLE 语句整段捞出来，返回 (ddl, 被消费的行号)。"""
    ddl, used, buf, depth = [], [], [], 0
    for i, line in enumerate(paras):
        if not buf and not _CREATE_RE.search(line):
            continue
        buf.append(line)
        used.append(i)
        depth += line.count("(") - line.count(")")
        if ";" in line and depth <= 0:
            ddl.append("\n".join(buf))
            buf = []
            depth = 0
    if buf and depth <= 0:
        ddl.append("\n".join(buf))
    return "\n\n".join(ddl), used


def _check_zip_bomb(path: Path) -> str:
    """docx/xlsx 本质是 zip：解压后体积超上限直接拒绝（防压缩炸弹吃满内存）。"""
    import zipfile

    from .config import settings
    limit = settings.max_unzip_mb * 1024 * 1024
    try:
        with zipfile.ZipFile(path) as z:
            total = sum(i.file_size for i in z.infolist())
    except (zipfile.BadZipFile, OSError):
        return ""       # 不是合法 zip：交给具体读取器报可读错误
    if total > limit:
        return (f"文档解压后体积约 {total // (1024 * 1024)}MB，超过上限 "
                f"{settings.max_unzip_mb}MB，已拒绝解析（疑似压缩炸弹或异常大文件）")
    return ""


def ingest(path: Path, filename: str = "") -> IngestResult:
    suffix = path.suffix.lower()
    reader = _READERS.get(suffix)
    res = IngestResult(filename=Path(filename).name if filename else path.name)
    if not reader:
        res.ok = False
        res.warnings.append(f"暂不支持 {suffix} 格式，可用 Word(.docx) / PDF / Excel / CSV / 文本")
        return res
    if suffix in (".docx", ".xlsx", ".xlsm"):
        bomb = _check_zip_bomb(path)
        if bomb:
            res.ok = False
            res.warnings.append(bomb)
            return res

    try:
        if suffix == ".csv":
            blocks = reader(path, res.filename)
        else:
            blocks = reader(path)
    except Exception as e:
        res.ok = False
        res.warnings.append(f"读取失败：{type(e).__name__}: {e}")
        return res

    if not blocks:
        res.ok = False
        res.warnings.append("文件里没读到可用内容（可能是扫描件或纯图片 PDF）")
        return res

    skipped_sheets = [b.text for b in blocks if b.kind == "skip"]
    if skipped_sheets:
        res.warnings.append(
            "已跳过模板说明类 sheet：" + "、".join(skipped_sheets[:6])
        )
    blocks = [b for b in blocks if b.kind != "skip"]

    # 1) 表格 → 表定义
    last_context = ""
    ctx_seen: list[str] = []      # 被当作表名的段落，后面要从需求正文里剔除
    consumed: set[int] = set()    # 已识别为表结构的表格，其余表格要拍平成正文
    for idx, b in enumerate(blocks):
        if b.kind == "para":
            last_context = b.text
            continue
        if b.kind != "table":
            continue
        # 表名提示优先看表格紧邻的上一段，其次看表格自身
        ctx = last_context or ""
        fallback = f"T{len(res.tables) + 1}"
        if b.source and b.source.startswith("Sheet"):
            fallback = b.source
        name, comment = guess_table_name(ctx, fallback)
        tds = tables_from_rows(b.rows, name, comment)
        if tds:
            consumed.add(idx)
        for td in tds:
            if last_context:
                ctx_seen.append(last_context)
            td.source = b.source
            # 同名表合并（文档里常把同一张表拆成两页、或多个 sheet 描述同一张表）
            exist = next((t for t in res.tables if t.name == td.name), None)
            if exist:
                have = {c["name"] for c in exist.columns}
                exist.columns.extend(c for c in td.columns if c["name"] not in have)
            else:
                res.tables.append(td)
            res.outline.append({
                "kind": "table",
                "label": f"{td.name}（{len(td.columns)} 字段）",
                "source": b.source,
            })

    # 1.5) 跨 sheet 补齐表中文名与码值枚举展开（银行标准接口模板常见 表/字段/码值 三 sheet 分离）
    if res.tables:
        tbl_comments: dict[str, str] = {}
        enum_map: dict[str, list[tuple[str, str]]] = {}
        for idx, b in enumerate(blocks):
            if b.kind != "table" or idx in consumed or len(b.rows) < 2:
                continue
            hdr = [_norm(c).strip("*＊").lower().replace(" ", "") for c in b.rows[0]]
            # 表清单 sheet（表英文名 + 表中文名/表备注）
            ti = next((i for i, h in enumerate(hdr) if h in ("表英文名", "表英文名称", "模型英文名", "模型英文名称", "table_name")), None)
            ci = next((i for i, h in enumerate(hdr) if h in ("表中文名", "表中文名称", "模型中文名", "表备注", "表说明")), None)
            if ti is not None and ci is not None:
                for row in b.rows[1:]:
                    tn = re.sub(r"[^A-Za-z0-9_$#]", "", _norm(row[ti]) if ti < len(row) else "").upper()
                    tc = _norm(row[ci]) if ci < len(row) else ""
                    if tn and tc and tn not in tbl_comments:
                        tbl_comments[tn] = tc
            # 码值/枚举 sheet（枚举名称 + 枚举Code/码值 + 枚举描述）
            ei = next((i for i, h in enumerate(hdr) if h in ("枚举名称", "枚举名", "代码分类", "码表名称", "enum_name", "enum")), None)
            vi = next((i for i, h in enumerate(hdr) if h in ("枚举code", "枚举值", "代码取值", "代码值", "码值", "code", "code_value")), None)
            di = next((i for i, h in enumerate(hdr) if h in ("枚举描述", "代码名称", "码值描述", "码值含义", "含义", "描述", "说明", "code_name")), None)
            if ei is not None and vi is not None:
                for row in b.rows[1:]:
                    en = _norm(row[ei]).upper() if ei < len(row) else ""
                    ev = _norm(row[vi]) if vi < len(row) else ""
                    ed = _norm(row[di]) if di is not None and di < len(row) else ""
                    if en and ev:
                        enum_map.setdefault(en, []).append((ev, ed))
        for td in res.tables:
            if not td.comment and td.name.upper() in tbl_comments:
                td.comment = tbl_comments[td.name.upper()]
            if enum_map:
                for col in td.columns:
                    key = _norm(col.get("domain") or "").upper()
                    if key and key in enum_map:
                        col["domain"] = "；".join(
                            f"{v}-{d}" if d else v for v, d in enum_map[key]
                        )

    # 2) 没被识别成表结构的表格 → 拍平成文本
    # 真实材料里大量表格是"指标分析表""报表需求书"，不是字段元数据。
    # 直接丢弃等于把需求本身扔了（实测：指标需求表 10 个指标全丢，正文只剩 46 字）
    flat_rows: list[tuple[int, str]] = []
    for idx, b in enumerate(blocks):
        if b.kind != "table" or idx in consumed:
            continue
        header: list[str] | None = None
        for row in b.rows:
            raw = [_norm(c) for c in row]
            if not any(raw):
                continue
            # 表头行：多个单元格带 * 必填标记（前导或尾随）。记下来给后续行当列名，本身不进正文
            star = sum(1 for c in raw if c.startswith("*") or c.endswith("*"))
            if star >= 2 and header is None:
                header = [c.strip("*＊").strip() for c in raw]
                continue
            # 用表头给每个值加标签，生成"指标名称：普惠型企业；业务口径描述：单户授信…"
            # 直接拼 "a | b | c" 的话，模型看到的是无结构的长串，
            # 既分不清哪列是指标名，也读不出业务口径（实测拆点全是整行拼接的垃圾）
            if header:
                pairs = []
                for i, v in enumerate(raw):
                    if not v:
                        continue
                    h = header[i] if i < len(header) else ""
                    pairs.append(f"{h}：{v}" if h and h != v else v)
                text = "；".join(pairs)
            else:
                text = " | ".join(v for v in raw if v)
            if len(text) >= 4:
                flat_rows.append((idx, text))

    if len(flat_rows) > _MAX_FLAT_ROWS_FOR_REQ:
        res.warnings.append(
            f"疑似数据字典/码值清单类附件（{len(flat_rows)} 行表格），未并入需求正文；"
            "如表内确有业务规则请摘录关键段落后重试")
        flat_rows = []

    # 3) 段落 → 现成 DDL 或需求正文
    paras = [b.text for b in blocks if b.kind == "para"]
    ddl_part, used = _extract_ddl_blocks(paras)
    if ddl_part.strip():
        res.has_existing_ddl = True
        res.ddl_text = ddl_part.strip()

    req_lines = [p for i, p in enumerate(paras) if i not in set(used)]
    if suffix == ".sql":
        # .sql 里 `-- 表名` 只是 DDL 注释头，不是需求正文
        req_lines = [p for p in req_lines if not p.lstrip().startswith("--")]
    # 去掉目录点线与纯页码
    req_lines = [p for p in req_lines if not re.fullmatch(r"[\.\s·…\-—]*\d+[\.\s·…\-—]*", p)]
    req_lines = [p for p in req_lines if len(p) > 1]

    # 表标题段落（"表 3-1 ODS_ACCT（对公账户表）"）只是给表格起名用的，
    # 留在需求正文里会被拆成一个"汇总某表"的假功能点
    ctx_texts = {b for b in ctx_seen if b}
    before = len(req_lines)
    req_lines = [p for p in req_lines if p not in ctx_texts]
    ctx_skipped = before - len(req_lines)

    # 拍平的表格行按原始位置插回去，保证"表标题 → 表格内容 → 后续说明"的顺序不乱
    if flat_rows:
        para_pos = [i for i, b in enumerate(blocks) if b.kind == "para"]
        merged: list[str] = []
        fi = 0
        for pi, line in enumerate(req_lines):
            blk = para_pos[pi] if pi < len(para_pos) else 10 ** 9
            while fi < len(flat_rows) and flat_rows[fi][0] <= blk:
                merged.append(flat_rows[fi][1])
                fi += 1
            merged.append(line)
        while fi < len(flat_rows):
            merged.append(flat_rows[fi][1])
            fi += 1
        req_lines = merged
        res.warnings.append(
            f"有 {len(flat_rows)} 行表格内容不是字段元数据，已按文本并入需求正文"
        )

    # 模板残留：Excel 里的"表名：xxx"（我们为推断表名而加的）、裸 sheet 名、
    # 以及"没有码值的填无"这类填写提示。这些不是业务规则，
    # 留着会被拆成「业务需求分析」这种假功能点，把真正的口径挤出前几张卡位
    sheet_names = {b.source for b in blocks if b.source}
    before2 = len(req_lines)
    req_lines = [
        p for p in req_lines
        if not re.match(r"^表\s*名\s*[：:]", p)
        and p not in sheet_names
        and not re.search(r"(没有码值的填无|无码值填无|请勿删除|本列必填)", p)
        # 纯分栏表头（"数据口径分析 | 数据质量 | 评审"）：每段都很短且没有数字
        and not (
            " | " in p
            and all(len(seg.strip()) <= 8 for seg in p.split(" | "))
            and not re.search(r"\d", p)
        )
    ]
    tpl_skipped = before2 - len(req_lines)
    if tpl_skipped:
        res.warnings.append(f"已跳过 {tpl_skipped} 段模板残留（表名行/分栏表头/填写提示）")

    # 剔除背景、表结构说明这类叙述性章节
    req_lines, sec_skipped, guard = _filter_sections(req_lines)
    if guard:
        res.warnings.append("章节识别结果异常（可能把正文全过滤了），已按原文保留，请自行删减无关段落")
    if sec_skipped:
        res.warnings.append(f"已跳过 {sec_skipped} 段背景/表结构说明类内容，它们不是加工规则")
    if ctx_skipped:
        res.warnings.append(f"已跳过 {ctx_skipped} 段表标题")

    res.req_text = "\n".join(req_lines).strip()

    # 3) DDL 合并：现成语句优先，表格反推的补在后面
    from_tables = "\n\n".join(t.to_ddl() for t in res.tables if t.columns)
    if from_tables and res.ddl_text:
        res.ddl_text = res.ddl_text + "\n\n" + from_tables
        res.warnings.append("文档里既有建表语句又有表结构表格，已合并；请检查是否有重复表")
    elif from_tables:
        res.ddl_text = from_tables

    for t in res.tables:
        if re.fullmatch(r"T\d+", t.name):
            res.warnings.append(f"有一张表没推断出表名，暂命名为 {t.name}，请手工改正")

    if not res.tables and not res.ddl_text:
        res.warnings.append("没识别到表结构。如果文档里是截图或合并单元格很深的表格，建议手动粘 DDL")
    if not res.req_text.strip():
        res.warnings.append("没识别到需求正文，可能整篇都是表格")

    res.outline.insert(0, {
        "kind": "para",
        "label": f"需求正文（{len(res.req_text.splitlines())} 段）",
        "source": "",
    })
    return res


# ---------------------------------------------------------------- 多文档合并
def merge_parsed(parsed: list[tuple[str, "IngestResult"]]) -> dict:
    """把多份文档的解析结果合并成一份需求 + 一套 DDL。

    纯函数，不碰 UploadFile / HTTP，路由层只负责读文件与转发。
    合并规则：
      · 需求正文按文件拼接，每段带来源标注；
      · 表结构按表名去重，同名表取字段更全的那份；
      · 纯字段清单类文档的"正文"不并入需求（冒号密度判定）。
    """
    def _is_structured_req(text: str) -> bool:
        """结构化需求表的冒号密度明显高于字段清单（阈值 1.5）。"""
        lines = [ln for ln in (text or "").splitlines() if ln.strip()]
        if not lines:
            return False
        colons = sum(ln.count("：") + ln.count(":") for ln in lines)
        return colons / len(lines) >= 1.5

    req_parts, warnings = [], []
    skipped_req_parts: list[tuple[str, str]] = []
    raw_ddl_parts: list[str] = []
    for name, r in parsed:
        # 文档里现成的 CREATE TABLE（.sql / Word 里的代码块）没有走表格识别，
        # 但它是合法输入，必须并进最终 DDL，否则"上传 .sql 当表结构"会得到空 DDL。
        if (r.ddl_text or "").strip() and not r.tables:
            raw_ddl_parts.append(r.ddl_text.strip())
        body = (r.req_text or "").strip()
        if body:
            if r.tables and not _is_structured_req(body):
                skipped_req_parts.append((name, body))
            else:
                req_parts.append(f"# 来源：{name}\n{body}")
        for w in r.warnings:
            warnings.append(f"{name}：{w}")

    if req_parts:
        for name, body in skipped_req_parts:
            warnings.append(
                f"{name}：以表结构为主，正文未并入需求（"
                f"{len(body)} 字，判定为字段清单而非业务规则）")
    elif skipped_req_parts:
        # 仅上传了表结构/接口文档、未附带独立需求说明时，保留其表元信息与码值正文，
        # 避免 req_text 被清空导致后续无法拆功能点。
        for name, body in skipped_req_parts:
            req_parts.append(f"# 来源：{name}\n{body}")
            warnings.append(
                f"{name}：未附带独立需求文档，已保留接口元信息/码值正文（{len(body)} 字）供拆点参考")

    seen: dict[str, tuple[str, object]] = {}
    order: list[str] = []
    conflicts: list[str] = []
    for name, r in parsed:
        for t in r.tables:
            key = t.name.upper()
            if key in seen:
                prev_name, prev = seen[key]
                if len(prev.columns) != len(t.columns):
                    keep_new = len(t.columns) > len(prev.columns)
                    taken = f"《{name}》" if keep_new else f"《{prev_name}》"
                    conflicts.append(
                        f"{t.name}：《{prev_name}》{len(prev.columns)} 字段 / "
                        f"《{name}》{len(t.columns)} 字段，已采用{taken}（字段更全的那份），请核对")
                    if keep_new:
                        seen[key] = (name, t)
                continue
            seen[key] = (name, t)
            order.append(key)

    ddl_text = "\n\n".join(raw_ddl_parts + [seen[k][1].to_ddl() for k in order])
    tables = [
        {"name": seen[k][1].name, "comment": seen[k][1].comment,
         "source": seen[k][0], "columns": seen[k][1].columns}
        for k in order
    ]
    req_text = "\n\n".join(req_parts)
    if not (req_text.strip() or ddl_text.strip() or tables):
        raise ValueError("这几份文件里都没读到需求正文或表结构，请检查格式")

    return {
        "files": [
            {"filename": n, "summary": r.summary(),
             "req_len": len(r.req_text or ""), "table_count": len(r.tables),
             "warnings": r.warnings}
            for n, r in parsed
        ],
        "req_text": req_text,
        "ddl_text": ddl_text,
        "tables": tables,
        "conflicts": conflicts,
        "warnings": warnings,
        "summary": f"合并 {len(parsed)} 份文档：需求 {len(req_text)} 字、{len(tables)} 张表",
        "first_filename": parsed[0][0] if parsed else "",
    }
