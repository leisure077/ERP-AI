"""
引用详情接口。

前端点击脚注时调用，返回该 citation 对应记录的**当前**状态。
找不到时仍然返回 200 + found=false，理由见 citation_resolver 模块头部注释。

按 B 档处理（docs/AUTH_DESIGN.md §1.5）：业务记录在本项目里按公共数据对待，
所以这里只要求"调用方有身份"，**不加 ownership 过滤** —— 供应商/批次/订单并不
属于某一个会话，硬按 thread_id 过滤只会让历史会话的脚注解析不出来，
却挡不住任何真实威胁。
"""
from fastapi import APIRouter, Depends, Query

from ..citation_resolver import resolve_citation
from ..auth import require_identity

router = APIRouter(prefix="/api/citations", tags=["citations"])


@router.get("/resolve")
async def resolve(
    citation_id: str = Query(
        ...,
        alias="id",
        description="citation id，例如 lot:R0103/B202610010001、order:PO0046#line:2",
    ),
    current_user: str = Depends(require_identity),
):
    """按引用 id 取回当前记录。只读，不改动任何数据。"""
    del current_user  # B 档：只认证，不按归属过滤，见模块头
    return await resolve_citation(citation_id)

