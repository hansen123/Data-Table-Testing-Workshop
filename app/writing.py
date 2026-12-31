"""生成文案的收尾清理：把模型常见的机器腔清掉。

提示词里已经要求"像测试人员写的"，但模型仍会漏出箭头、字段名式前缀、
句尾的自我说明。这些不改含义，却让交付物像聊天记录。这里做确定性兜底：
只动格式和固定短语，不改写业务内容，也不碰 source_quote（它必须与原文逐字一致）。
"""
from __future__ import annotations

import re

_PREFIX = re.compile(
    r"^\s*(?:核查口径|核查思路|核查方式|核查说明|验证口径|验证目标|测试目的|用例目的)"
    r"\s*[：:]\s*"
)
_ARROW = re.compile(r"\s*(?:→|⇒|->|—>)\s*")
_EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]")
_META_TAILS = (
    re.compile(r"[；;，,]\s*任一(?:不为|不等于)\s*0\s*即判定失败\s*$"),
    re.compile(r"[；;，,]\s*(?:否则|即|均)判定失败\s*$"),
    re.compile(r"[；;，,]\s*任一(?:字段)?越界即计入\s*$"),
    re.compile(r"[；;]\s*以覆盖所有切片\s*$"),
)
# 零的写法统一「为 0」：模型会混用 为零/等于0/为0，读起来像三份文档拼的
_ZERO = re.compile(r"(条数|组数|个数|行数|差额|差值)\s*(?:等于|为)\s*(?:零|0)(?![0-9.])")


def tidy(text: str) -> str:
    """清理一段生成文案，返回可直接进交付物的写法。"""
    s = (text or "").strip()
    if not s:
        return s
    s = _EMOJI.sub("", s)
    s = s.replace("**", "").replace("`", "")
    s = _ARROW.sub("，", s)
    s = _PREFIX.sub("", s)
    s = _ZERO.sub(r"\1为 0", s)
    for pat in _META_TAILS:
        s = pat.sub("", s)
    s = re.sub(r"[ \t\u3000]+", " ", s)
    s = re.sub(r"([，,；;：:])\1+", r"\1", s)
    s = re.sub(r"^[，,；;：:\s]+", "", s)
    return s.rstrip("，,；; ").strip()
