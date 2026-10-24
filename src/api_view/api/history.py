"""
历史会话管理
会话列表 / 消息查询 / 会话删除 / 本机旧会话归档认领

身份一律来自服务端签发的 session cookie，不再接受 `?user_id=`：
那条查询参数以前是"谁都能声明自己是任何人"的入口，现在保留只为让旧前端
继续返回 200，值本身不参与任何判定。

`/archive*` 两个路由是 P2.5 加的：占位 owner（default_user / user-001）的旧会话
已经归档到 `local_archive` 名下，任何身份都不会自动看到它们，只能由用户在这里
**显式点一次**才转移。自动采纳那套逻辑已删除，成因与实测复现见 docs/AUTH_DESIGN.md。
"""
from fastapi import APIRouter, Depends, Query

from ..agent_loader import agent_loader
from ..auth import require_identity, require_thread_member

router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("/archive")
async def archive_status(current_user: str = Depends(require_identity)):
    """本机还有多少条未归属的旧会话 —— 只报数量，不报标题。

    先确保归档迁移已经跑过：本路由可能是进程起来后第一个碰到旧数据的地方
    （共享资源初始化也在跑它，但那一步要等第一条聊天请求），迁移是幂等的。
    """
    await agent_loader.archive_legacy_conversations()
    return {"available": await agent_loader.count_archive_conversations()}


@router.post("/archive/claim")
async def claim_archive(current_user: str = Depends(require_identity)):
    """把本机归档整体认领会给当前身份。只在用户点了按钮之后才会被调用。

    需要 POST 而不是 GET：转移是一次写操作，GET 会被浏览器预取、被 `<img>`、
    被各种"顺带访问一下"触发 —— 而"顺带访问一下就继承整台机器的历史"
    正是这次要收掉的洞。
    """
    await agent_loader.archive_legacy_conversations()
    result = await agent_loader.claim_archive_conversations(current_user)
    return {"success": True, "claimed": result["claimed"]}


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
