"""
ERP 领域知识库检索 MCP 工具。

注册 knowledge_search(query, k) 工具到 MCP Server。
底层用 KnowledgeRetriever（向量 / BM25 按开关切换）。

调用时机：Agent 在精确查询（item_get / supplier_check / stock_query）
搞不定时调用——比如模糊描述、跨实体关联查询、领域概念理解。

返回格式：
    [{"id": "c0", "text": "物料编码 EVAL-R101，名称「测试试剂0」...", "score": 0.72}, ...]

和 item_get / supplier_check 等工具的差异：
    - knowledge_search 返回的是**知识库文档片段**（text + score），
      是语义检索结果，字段不固定（物料/供应商/批次都在一个 corpus 里）。
    - item_get 等返回的是**结构化实体对象**（sku / name / price ...），
      是精确查询结果，字段固定、可直接用于写操作。
    - Agent 应先用精确查询，拿不到或结果不完整再用 knowledge_search 补充。
"""
from __future__ import annotations

import json
from typing import Optional

from fastmcp import FastMCP

from src.agent.config import USE_VECTOR_RETRIEVAL, VECTOR_CORPUS_RELPATH, VECTOR_MODEL_RELPATH
from src.agent.knowledge_retriever import KnowledgeRetriever


# 模块级懒加载：KnowledgeRetriever 含 BGE 模型加载（~400MB），
# 只在第一次调用 knowledge_search 时才初始化，避免 MCP server 启动阻塞。
_retriever: Optional[KnowledgeRetriever] = None


def _get_retriever() -> KnowledgeRetriever:
    global _retriever
    if _retriever is None:
        _retriever = KnowledgeRetriever(
            corpus_path=VECTOR_CORPUS_RELPATH,
            model_path=VECTOR_MODEL_RELPATH,
            use_vector=USE_VECTOR_RETRIEVAL,
        )
    return _retriever


def register_knowledge_tools(mcp: FastMCP) -> None:
    """注册 ERP 领域知识库检索工具到 MCP Server。"""

    @mcp.tool()
    async def knowledge_search(query: str, k: int = 5) -> str:
        """ERP 领域知识库语义检索（向量 / BM25 自动切换）。

        当精确查询（item_get / supplier_check / stock_query）搞不定时用。
        典型场景：模糊描述、跨实体关联查询、领域概念理解、同义词查询。
        精确查询拿不到结果时再调，不要替代精确查询。

        Args:
            query: 自然语言查询（如 "危化品资质怎么查"、"效期 30 天内的批次"）
            k: 返回条数上限，默认 5

        Returns:
            JSON 数组，每条含三个字段：
              - id (str): 知识库文档 ID（如 "c0" = 物料、"s1" = 供应商、"l2" = 批次）
              - text (str): 文档文本片段（截断到 500 字）
              - score (float): 相关度分数（0~1，越大越相关）

            和 item_get / supplier_check 等工具的差异：
              精确查询返回**结构化实体对象**（sku / name / price / status ...），
              knowledge_search 返回**语义检索的文档片段**（text + score），
              是"可能相关"的候选，需要 LLM 自己判断用哪条。
        """
        retriever = _get_retriever()
        results = retriever.search(query, k=k)
        mode = "vector" if retriever.use_vector else "bm25"
        payload = {
            "query": query,
            "mode": mode,
            "total": len(results),
            "results": results,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)
