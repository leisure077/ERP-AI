"""
回答内引用标记的解析、校验与编号。

职责边界
--------
本模块只做**纯函数**：把一段回答文本 + 本次会话实际发出过的 citation 集合，
变成"带序号的脚注列表 + 无效引用清单"。它不碰数据库、不碰 SSE、不改写正文。

为什么不在后端把正文里的 [cite: id] 替换成 [1]
---------------------------------------------
正文是 Markdown，可能含代码块、链接、表格。用正则在服务端改写富文本，一旦
漏掉转义就会破坏内容，而且出错后无法回滚（消息已入库）。因此后端只提供
"id → 序号"的映射与脚注数据，正文替换交给渲染层（前端），并在渲染失败时
仍保留原始 id 可读。

编号规则（定稿）
----------------
**每条消息独立编号，从 1 开始；同一 id 在一次回答内复用序号。**
不做会话级连续编号：脚注属于这条回答，不跨消息；会话连续编号在消息被删改后
必然断号，读者会误以为丢了引用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

# 支持一行多个 id：[cite: item:R0123, item:R0103]、[cite: a，b]（中文逗号）
CITE_PATTERN = re.compile(r"\[cite:\s*([^\]]*?)\s*\]")
_ID_SPLIT = re.compile(r"[,，]\s*")

# 本轮只区分"注册表里有 / 没有"。
# "来自更早的会话"这一措辞需要持久化的引用索引才能断言，本轮不做，
# 因此不写一个查不到数据的分支（见 docs/CITATION.md ④）。
REASON_UNKNOWN = "unknown"
MESSAGE_UNKNOWN = "该引用未在本次会话的工具结果中出现"


@dataclass
class RenderedAnswer:
    """一条回答的渲染结果。"""

    citations: List[Dict[str, Any]] = field(default_factory=list)
    invalid: List[Dict[str, Any]] = field(default_factory=list)
    # 注册表为空（例如进程重启后恢复会话）时无法校验，此时不把 id 判为"编造"。
    verified: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "citations": self.citations,
            "invalid_citations": self.invalid,
            "citation_verified": self.verified,
        }


def extract_ids(text: str) -> List[str]:
    """按首次出现顺序抽取 id，重复的只保留一次。"""
    seen: Set[str] = set()
    ordered: List[str] = []
    for match in CITE_PATTERN.finditer(text or ""):
        for chunk in _ID_SPLIT.split(match.group(1)):
            cid = chunk.strip().strip("`").strip()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            ordered.append(cid)
    return ordered


def render_answer(
    text: str,
    thread_id: str,
    registry=None,
) -> RenderedAnswer:
    """解析正文中的 [cite:]，对照会话注册表编号。

    registry 留出参数是为了测试可注入；生产调用走进程内共享注册表。
    """
    if registry is None:
        from .middlewares.citations import SHARED_REGISTRY as registry

    ids = extract_ids(text)
    if not ids:
        return RenderedAnswer()

    known: Set[str] = registry.session_ids(thread_id)
    if not known:
        # 无法校验 ≠ 编造。宁可标记为"未校验"，也不给出一个假的肯定/否定。
        return RenderedAnswer(verified=False)

    citations: List[Dict[str, Any]] = []
    invalid: List[Dict[str, Any]] = []
    for cid in ids:
        if cid not in known:
            invalid.append(
                {"id": cid, "reason": REASON_UNKNOWN, "message": MESSAGE_UNKNOWN}
            )
            continue
        record = dict(registry.lookup(thread_id, cid) or {})
        record["id"] = cid
        # 序号按"有效引用"的首次出现顺序递增，从 1 开始
        record["index"] = len(citations) + 1
        citations.append(record)

    return RenderedAnswer(citations=citations, invalid=invalid)


def citations_of(message: Any) -> List[Dict[str, Any]]:
    """读取一条消息的 citation 列表，兼容没有该字段的老消息。"""
    if not isinstance(message, dict):
        return []
    value = message.get("citations")
    return value if isinstance(value, list) else []


def normalize_history_message(message: Any) -> Any:
    """把历史消息归一化为前端可直接消费的形状。

    Commit B 是 citations 第一次进入持久化，库里必然存在没有该字段的老消息。
    这里补一个空列表，让前端只需判断长度，不必区分"字段缺失"与"空引用"。
    老消息因此不会渲染脚注（长度为 0），符合设计稿 ④ 第 4 层。
    """
    if not isinstance(message, dict):
        return message
    if "citations" in message and isinstance(message["citations"], list):
        return message
    normalized = dict(message)
    normalized["citations"] = []
    return normalized
