"""请求身份与会话归属判定（鉴权 P1）。

设计口径来自 docs/AUTH_DESIGN.md，这里只落"及格线"那一档：

- **零登录 UX 保留**：请求没有 cookie 时后端直接签一个身份，不回 401、不弹登录页。
  这个便利性明确建立在"只有本机能连 8000"这个前提上 —— 哪天 8000 改回 0.0.0.0，
  或者上了公网，这里就自动变成一个"谁来都发一个身份"的开放注册口。
  P2.5 收口后，新签的身份**只带一个空历史**：签发动作不再附带任何既有会话，
  旧数据必须先由用户点"认领本机旧会话"才会换 owner。
- **身份由服务端说了算**：cookie 里只有一个随机 session token，user_id 存在 Mongo 的
  `auth_sessions` 里，由服务端查出来。body/query 里的 `user_id` 一律不再参与判定，
  客户端声明身份这件事到此为止。
- **session 而不是 API Key / JWT**：API Key 要么写进前端（等于公开），要么写进 .env
  后全机共用一个身份，两者都解决不了"哪个浏览器拥有哪个会话"；JWT 需要一个长期密钥，
  密钥本身又得存进 .env 并处理轮换 —— 本机单用户场景下，一张 HttpOnly cookie +
  库里一行 session 是更小、且可撤销（删那一行就失效）的方案。
- **越权返回 404 而不是 403**：403 等于确认"这个 thread_id 存在，只是不是你的"，
  对枚举者免费。这里统一 404，与"会话不存在"不可区分。
"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass

from fastapi import HTTPException, Request, Response

from .agent_loader import AUTH_SESSION_TTL_SECONDS, CLAIM_OK, agent_loader
from ..agent.log_utils import web_logger

# cookie 名。故意不含项目语义，方便以后换实现时不误导排障。
COOKIE_NAME = "erp_sid"

# 零登录场景下 cookie 就是"你之前那些会话"的唯一凭据：太短会莫名其妙丢历史，
# 太长（浏览器上限级别）在单机交付里没有实际收益。400 天是 Chrome 的实际上限。
# 值与库里的 session TTL 同源（agent_loader）：两边不是同一个数的话，
# 要么库里还留着能用但浏览器不再发送的行，要么 cookie 还活着但后端已经查不到身份。
COOKIE_MAX_AGE_SECONDS = AUTH_SESSION_TTL_SECONDS


@dataclass
class Identity:
    """当前请求的身份。

    `issued_token` 只有在**本次真的新签了 session** 时才非 None：调用方必须把它
    写进响应的 Set-Cookie，否则下一次请求又会签一个新身份，历史会话当场消失。
    """

    user_id: str
    issued_token: str | None = None


def _token_hash(token: str) -> str:
    """库里只存 token 摘要：备份或误 dump `auth_sessions` 不应该等于交出可用登录态。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_user_id() -> str:
    """带 u_ 前缀，方便一眼区分"服务端签发的身份"和遗留占位值。"""
    return f"u_{uuid.uuid4().hex[:12]}"


async def resolve_identity(request: Request) -> Identity:
    """从 cookie 解析身份；没有或查不到就新签一个。

    "cookie 有但库里查不到"也当新访客处理（不 401）：session 集合被清、
    换库、或者用户手动删了 cookie 文件都会走到这里，而这套 UX 里没有"重新登录"
    这个动作可给。代价是老 cookie 持有者看不到自己旧会话 —— 与零登录本身同一取舍。

    新签之前顺手删一次过期 session（`purge_expired_auth_sessions`）：这条路径是
    唯一一个会往 `auth_sessions` 里加行的地方，把清理挂在"加行"旁边，
    表就不会跟着访客数单调增长。

    签新身份**不会**带来任何旧会话：P2.5 起占位 owner 的历史已经归档，
    认领只能由用户显式点击（见 `/api/history/archive/claim`）。
    """
    token = request.cookies.get(COOKIE_NAME)
    if token:
        user_id = await agent_loader.lookup_auth_session(_token_hash(token))
        if user_id:
            return Identity(user_id)

    await agent_loader.purge_expired_auth_sessions()
    new_token = secrets.token_urlsafe(32)
    user_id = _new_user_id()
    await agent_loader.create_auth_session(_token_hash(new_token), user_id)
    web_logger.info(f"Issued identity {user_id} for {request.url.path}")
    return Identity(user_id, new_token)


def attach_identity_cookie(response: Response, identity: Identity) -> Response:
    """把新签的 session token 写到响应上。已持有有效身份时是空操作。

    为什么必须调用方显式传 Response：实测（fastapi 0.143.0）依赖里注入的
    `Response` 参数对**返回 dict 的路由**会生效，对**直接返回 StreamingResponse
    的路由会被丢掉** —— 而 SSE 正是本项目的主路径。两个流式路由因此不走依赖，
    改成拿 `resolve_identity` 的返回值手动贴 cookie。
    """
    if identity.issued_token is None:
        return response
    response.set_cookie(
        key=COOKIE_NAME,
        value=identity.issued_token,
        max_age=COOKIE_MAX_AGE_SECONDS,
        path="/",
        # HttpOnly：身份不该被前端脚本读到（本轮之前根本没有 cookie，
        # XSS 拿不到任何东西；引入 session 后这一行就是必须项而不是可选项）。
        httponly=True,
        # 前端经 next.config.ts 的 rewrite 打到 127.0.0.1:8000，浏览器看到的是
        # 同源请求，Lax 足够；Lax 而不是 None，是为了挡住第三方站点 iframe/POST
        # 带 cookie 进来。
        samesite="lax",
        # 本机交付只有 http://localhost:3000，Secure 会让 cookie 当场存不下。
        # 上 HTTPS 之前必须把它改回 True —— 那时"回环绑定"这个前提也已经不成立了。
        secure=False,
    )
    return response


async def require_identity(
    request: Request, response: Response
) -> str:
    """FastAPI 依赖：只要"有身份"，不校验具体归属。

    citations 这类接口按 B 档处理（业务记录当公共数据），只需要认证过的调用方。
    """
    identity = await resolve_identity(request)
    attach_identity_cookie(response, identity)
    return identity.user_id


async def require_thread_member(
    request: Request, response: Response, thread_id: str
) -> str:
    """FastAPI 依赖：当前身份必须拥有 `thread_id`，否则 404。

    只放行两种情形（见 `AgentLoader.claim_conversation`）：会话是本次由当前身份
    新建并认领的，或者本来就是当前身份的。
    拒绝的三种（别人的会话 / 已删除 / 还挂在本机归档名下）都返回 404，不区分 ——
    归档态尤其不能区分：那等于告诉访问者"这台机器上有 N 条旧会话，再来几次试试"。
    """
    identity = await resolve_identity(request)
    attach_identity_cookie(response, identity)
    claim = await agent_loader.claim_conversation(thread_id, identity.user_id)
    if claim not in CLAIM_OK:
        raise HTTPException(status_code=404, detail="会话不存在")
    return identity.user_id
