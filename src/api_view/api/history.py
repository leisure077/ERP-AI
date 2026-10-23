"""
历史会话管理
会话列表 / 消息查询 / 会话删除

身份一律来自服务端签发的 session cookie，不再接受 `?user_id=`：
那条查询参数以前是"谁都能声明自己是任何人"的入口，现在保留只为让旧前端
继续返回 200，值本身不参与任何判定。
"""
from fastapi import APIRouter, Depends, Query

from ..agent_loader import agent_loader
from ..auth import require_identity, require_thread_member

router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("")
async def list_conversations(
    user_id: str = Query(default=None, deprecated=True),
    current_user: str = Depends(require_identity),
):
    """获取当前身份的会话列表。

    旧版前端仍会带 `?user_id=user-001`，这里显式标注该参数已废弃并忽略其值。
    """
    del user_id  # 已废弃：客户端声明的身份不参与判定，见模块头
    conversations = await agent_loader.get_conversations(current_user)
    return {"conversations": conversations}


@router.get("/{thread_id}/messages")
async def get_messages(
    thread_id: str,
    current_user: str = Depends(require_thread_member),
):
    """获取指定会话的消息列表（仅限该会话的拥有者）。"""
    messages = await agent_loader.get_display_messages(thread_id)
    return {"thread_id": thread_id, "messages": messages}


@router.delete("/{thread_id}")
async def delete_conversation(
    thread_id: str,
    current_user: str = Depends(require_thread_member),
):
    """删除会话，并级联清掉检查点、Store 归档与墓碑。"""
    removed = await agent_loader.delete_conversation(thread_id, current_user)
    return {"success": True, "message": f"会话 {thread_id} 已删除", "removed": removed}
