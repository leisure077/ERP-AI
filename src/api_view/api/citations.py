"""
引用详情接口。

前端点击脚注时调用，返回该 citation 对应记录的**当前**状态。
找不到时仍然返回 200 + found=false，理由见 citation_resolver 模块头部注释。
"""
from fastapi import APIRouter, Query

from ..citation_resolver import resolve_citation

router = APIRouter(prefix="/api/citations", tags=["citations"])


@router.get("/resolve")
async def resolve(
    citation_id: str = Query(
        ...,
        alias="id",
        description="citation id，例如 lot:R0103/B202610010001、order:PO0046#line:2",
    )
):
    """按引用 id 取回当前记录。只读，不改动任何数据。"""
    return await resolve_citation(citation_id)
