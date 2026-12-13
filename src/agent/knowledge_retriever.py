"""
ERP 领域知识库检索（KnowledgeRetriever）。

两条检索路径，按开关切换：
  use_vector=True  → BGE 向量检索（加载 finetune/my_bge_finetuned/）
  use_vector=False → BM25 关键词检索（复用 scoring.tokenize/bm25）

设计约束：
  • 路径用 Path(__file__).resolve() 反推项目根，不依赖启动目录
  • 模型目录不存在时自动降级 BM25 并打 WARN 日志（不崩）
  • corpus 格式要求：每条 {"id": str, "text": str, ...}，finetune/erp_corpus.json 已满足
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import List, Optional, Sequence

from src.agent.memory.scoring import tokenize, bm25, normalize


def _project_root() -> Path:
    """从本文件路径反推项目根：src/agent/knowledge_retriever.py → .. → .. → 项目根。"""
    return Path(__file__).resolve().parent.parent.parent


class KnowledgeRetriever:
    """ERP 领域知识库检索门面（向量 / BM25 两条路径）。"""

    def __init__(
        self,
        corpus_path: str | Path,
        model_path: str | Path | None = None,
        use_vector: bool = False,
    ) -> None:
        root = _project_root()

        # --- Corpus ---
        corpus_file = Path(corpus_path)
        if not corpus_file.is_absolute():
            corpus_file = root / corpus_file
        with open(corpus_file, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        self.corpus: List[dict] = self._normalize_corpus(raw)

        # --- Model ---
        self.model = None
        self.corpus_embeddings = None
        self.use_vector = False  # 先关着，最后统一判断开不开

        if use_vector and model_path:
            model_dir = Path(model_path)
            if not model_dir.is_absolute():
                model_dir = root / model_dir

            if not model_dir.exists():
                print(
                    f"[KnowledgeRetriever] WARN: BGE 模型目录不存在 {model_dir}，"
                    f"自动降级 BM25 关键词检索"
                )
            else:
                try:
                    from sentence_transformers import SentenceTransformer

                    self.model = SentenceTransformer(str(model_dir))
                    texts = [d["text"] for d in self.corpus]
                    self.corpus_embeddings = self.model.encode(
                        texts, convert_to_numpy=True, normalize_embeddings=True
                    )
                    self.use_vector = True
                    print(
                        f"[KnowledgeRetriever] ✅ BGE 向量检索已启用 "
                        f"（模型={model_dir.name}, corpus={len(self.corpus)}条）"
                    )
                except Exception as exc:
                    print(
                        f"[KnowledgeRetriever] WARN: BGE 模型加载失败 {exc}，"
                        f"自动降级 BM25"
                    )
        else:
            print(
                f"[KnowledgeRetriever] BM25 关键词检索（corpus={len(self.corpus)}条）"
            )

    @staticmethod
    def _normalize_corpus(raw: list | dict) -> List[dict]:
        """兼容两种 corpus 格式：list[{id,text,...}] 或 dict{"docs": [...]}。"""
        if isinstance(raw, dict) and "docs" in raw:
            raw = raw["docs"]
        out = []
        for i, doc in enumerate(raw or []):
            if not isinstance(doc, dict):
                continue
            text = doc.get("text") or doc.get("content") or ""
            if not text.strip():
                continue
            doc.setdefault("id", doc.get("_id") or f"doc_{i}")
            out.append(doc)
        return out

    def search(self, query: str, *, k: int = 5) -> List[dict]:
        """检索 top-k 条，返回每条含 id / text / score 字段。"""
        if not query or not self.corpus:
            return []

        if self.use_vector and self.model is not None and self.corpus_embeddings is not None:
            return self._vector_search(query, k)
        return self._bm25_search(query, k)

    # ================================================================
    # BM25 分支（兜底，永远可用）
    # ================================================================

    def _bm25_search(self, query: str, k: int) -> List[dict]:
        query_tokens = tokenize(query)
        if not query_tokens:
            return []
        docs = [tokenize(d["text"]) for d in self.corpus]
        raw = bm25(query_tokens, docs)
        norm = normalize(raw)

        scored = []
        for doc, text_score, raw_score in zip(self.corpus, norm, raw):
            if raw_score <= 0:
                continue
            scored.append((doc, text_score))
        scored.sort(key=lambda x: x[1], reverse=True)
        return [
            {"id": doc["id"], "text": doc["text"][:500], "score": round(score, 4)}
            for doc, score in scored[:k]
        ]

    # ================================================================
    # BGE 向量分支
    # ================================================================

    def _vector_search(self, query: str, k: int) -> List[dict]:
        import numpy as np

        query_emb = self.model.encode(
            [query], convert_to_numpy=True, normalize_embeddings=True
        )
        # cosine similarity（已 normalize，点积即相似度）
        sims = (self.corpus_embeddings @ query_emb.T).flatten()

        top_idx = sims.argsort()[::-1][:k]
        return [
            {
                "id": self.corpus[i]["id"],
                "text": self.corpus[i]["text"][:500],
                "score": round(float(sims[i]), 4),
            }
            for i in top_idx
        ]
