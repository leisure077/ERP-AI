"""OpenAPI 契约的单一真相（鉴权 P4）。

**为什么需要这个模块**：P1/P2/P2.5 把身份与归属做对了，但"对"只存在于代码里 ——
`app.openapi()` 实测 13 条路由**顶层 security 无、components.securitySchemes 无**，
声明的响应码只有 200/422。也就是说契约层面这些接口和公开接口长得一模一样。
今天靠人肉 review 拦住"顺手加个不要身份的接口"，一年后一定拦不住。
这里把每条路由的**认证档位**和**真实拒绝码**写成一份清单，由
`src/test/test_openapi_contract.py` 拿它去核对 OpenAPI 与代码依赖图两侧。

**为什么不用 401/403 当卡点**（口径见 docs/AUTH_DESIGN.md 第 8 节）：
零登录 UX 下 `resolve_identity` 没有任何"拒绝"分支 —— 无 cookie 就签一个新身份，
所以 401 今天不是真实可达的响应；403 是 P1 有意回避的（承认"这个 thread 存在但不是你的"
等于给枚举者免费信息，理由写在 auth.py 模块头）。所以契约声明的是**真实存在的那条拒绝路径
404**，而不是一个好看的假码。要 401 变成真的，得先加"无有效 cookie 就拒"的开关，
那是 UX 变更，不是契约变更，本轮明确不做。

**档位**（一个路由只能属于一档）：
- `OWNER`：私有 + 校验 **thread 归属**。拒绝 = 404。身份可由 `Depends(require_thread_member)`
  提供，也可以是流式路由的手动 `resolve_identity`（见下）。
- `OWNER_PATH`：私有 + 校验**资源归属，但资源不是会话**（P5 的下载文件：归属由所在目录
  `data/downloads/{user_id}/` 决定，URL 里不带身份 id）。拒绝 = 404。
  这一档单独存在而不是把 `OWNER` 的要求放松成 `require_identity`：放松会让
  "归属校验被降级成只认证"那条交叉校验规则（依赖图侧最有牙的一条）失去判据 ——
  按会话归属的路由降级成"只要是个身份就放行"是真实的越权，必须仍然能报出来。
- `AUTH_ONLY`：私有 + 只认证不做归属（业务主数据、归档计数、会话列表）。无拒绝码。
- `PUBLIC`：故意不认证，必须在 `reason` 里写清为什么可以这样。

**手动认证这个特例必须单独记**：`POST /api/chat/stream` 与
`POST /api/chat/{thread_id}/resume` 返回 StreamingResponse，而实测依赖注入里的
`Response` 参数对这种路由会被丢掉（auth.py:92-118），所以它们改成在函数体里
`resolve_identity` + `attach_identity_cookie`。代价是**OpenAPI 和 FastAPI 的依赖图
都看不见它们的认证** —— 任何"从依赖图自动识别私有路由"的做法会把这两条静默判成公开。
这就是清单必须是真相、依赖图只能当交叉校验的原因。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..agent.env_utils import get_env

#: OpenAPI 里那个 cookie 安全方案的标识名。**只是文档标识**，不是真实 cookie 名。
#: 真实名字由 `src/api_view/auth.py` 的 `COOKIE_NAME` 决定（当前 `erp_sid`），
#: 而它按 P1 的口径是**实现细节** —— 换实现时不该连带改契约，所以这里不硬编码它，
#: 只在 `erp_sid` 之外提示"值以 auth.py 为准"。标识名可以被任何客户端看到，
#: 把真实 cookie 名写进公开的 `/openapi.json` 没有收益。
SECURITY_SCHEME_NAME = "erp_session_cookie"

OWNER = "owner"
OWNER_PATH = "owner_path"
AUTH_ONLY = "auth_only"
PUBLIC = "public"

#: 私有档位（守卫用它判断"这一档必须挂 security"）
PRIVATE_STATES = (OWNER, OWNER_PATH, AUTH_ONLY)

#: 归属校验的唯一拒绝码。403/401 都不在这里：见模块头。
OWNER_REJECTION = "404"

#: 各私有档位在**代码依赖图**里应当出现的身份函数名。
#: OWNER 与 OWNER_PATH 的区分就是这一行：按会话归属必须校验 thread，
#: 按路径归属只校验身份、根由身份算出来。把 OWNER 的要求泛化成 `require_identity`
#: 会让"归属被悄悄降级成只认证"那条规则失去判据，所以两个档位各自点名。
EXPECTED_DEPENDENCY = {
    OWNER: "require_thread_member",
    OWNER_PATH: "require_identity",
    AUTH_ONLY: "require_identity",
}


@dataclass(frozen=True)
class RouteContract:
    """一条路由的契约真相。`method`/`path` 用 OpenAPI 的写法（path 含 `{thread_id}` 等占位）。"""

    method: str
    path: str
    state: str
    #: 该路由**真实会返回**的非 200 业务码（不含 FastAPI 自动声明的 422 校验失败）。
    rejections: tuple[str, ...] = ()
    #: 认证在代码里的形状：`depends`（Depends 注入）/ `manual`（函数体里 resolve_identity）
    #: / `none`（PUBLIC 专用）。
    auth_via: str = "depends"
    #: PUBLIC 档位必须填：为什么可以不认证。OWNER/AUTH_ONLY 填期望的档位说明。
    reason: str = ""


def _c(method: str, path: str, state: str, *, rejections: tuple[str, ...] = (),
       auth_via: str = "depends", reason: str = "") -> RouteContract:
    return RouteContract(method=method, path=path, state=state, rejections=rejections,
                         auth_via=auth_via, reason=reason)


_CONTRACT_ENTRIES = [
    # ---- B 档：按 thread_id 取数据，必须有归属 ----
    _c("POST", "/api/chat/stream", OWNER,
       rejections=(OWNER_REJECTION,), auth_via="manual",
       reason="流式路由，身份在函数体内 resolve_identity；归属在流开始前 claim，"
              "不属于当前身份一律 404"),
    _c("POST", "/api/chat/{thread_id}/resume", OWNER,
       rejections=(OWNER_REJECTION,), auth_via="manual",
       reason="resume 会把审批结果灌进中断点，是归属校验最需要钉住的一条"),
    _c("GET", "/api/chat/{thread_id}/state", OWNER,
       rejections=(OWNER_REJECTION,),
       reason="Depends(require_thread_member)"),
    _c("GET", "/api/chat/{thread_id}/history", OWNER,
       rejections=(OWNER_REJECTION,),
       reason="Depends(require_thread_member)"),
    _c("GET", "/api/history/{thread_id}/messages", OWNER,
       rejections=(OWNER_REJECTION,),
       reason="Depends(require_thread_member)"),
    _c("DELETE", "/api/history/{thread_id}", OWNER,
       rejections=(OWNER_REJECTION,),
       reason="Depends(require_thread_member)；删除会跨库级联，误删代价最高"),

    # ---- A 档：只要认证，不做归属 ----
    _c("GET", "/api/history", AUTH_ONLY,
       reason="列表本身按当前身份过滤（数据是私有内容），但请求可匿名：无 cookie 即签新身份"
              "→ 空列表。所以没有拒绝码。"),
    _c("GET", "/api/citations/resolve", AUTH_ONLY,
       reason="B 档口径：供应商/批次/订单是共享主数据，硬按 thread 过滤只会让历史脚注解析不出来"),
    _c("GET", "/api/history/archive", AUTH_ONLY,
       reason="只报未归属旧会话的数量，不报标题；认领前必须先看到数量"),
    _c("POST", "/api/history/archive/claim", AUTH_ONLY,
       reason="转移是写操作，所以是 POST；但转移目标就是当前身份，没有越权面"),

    # ---- 故意公开 ----
    _c("GET", "/", PUBLIC, auth_via="none", reason="服务名与版本的探活页，无数据"),
    _c("GET", "/health", PUBLIC, auth_via="none", reason="部署探针，只回 {status: ok}"),

    # ---- 按路径归属（资源不是会话）----
    _c("GET", "/api/download/{filename}", OWNER_PATH,
       rejections=(OWNER_REJECTION,), auth_via="depends",
       reason="归属由目录决定：Depends(require_identity) 拿服务端身份，根是 "
              "data/downloads/{user_id}/，文件名只在该根内解析。别人的文件名在本人的根里"
              "不存在 → 与「文件不存在」共用 404，不用 403 去确认它存在。"
              "URL 里不含身份 id（见 docs/AUTH_DESIGN.md 9.2 决策一）"),
]

#: 单一清单。新增路由必须在这里登记，否则 `test_openapi_contract.py` 直接红 ——
#: 这是整条防线的"硬性"所在：漏登记的代价是失败的测试，不是一个能过的绿灯。
ROUTE_CONTRACT: dict[tuple[str, str], RouteContract] = {
    (c.method, c.path): c for c in _CONTRACT_ENTRIES
}


def contract_entries() -> list[RouteContract]:
    """清单的**原始列表**形态。

    单独留着是为了让测试能抓到"两条路由写成同一个 (method, path)"：dict 会让后一条
    静默覆盖前一条，`len(ROUTE_CONTRACT)` 照样是 13，谁都看不出少了一条接口。
    """
    return list(_CONTRACT_ENTRIES)



def security_scheme() -> dict:
    """`components.securitySchemes` 的唯一声明处。

    `in: cookie` 是这套身份**形状**的契约声明：身份走 HttpOnly cookie，不走
    `Authorization`、不进 localStorage、前端代码读不到。XSS 一旦被注入，
    `Authorization` + localStorage 的方案等于直接交出身份，cookie + HttpOnly 不是。
    """
    return {
        SECURITY_SCHEME_NAME: {
            "type": "apiKey",
            "in": "cookie",
            "name": "本进程签发的 session cookie（实现细节，名以 auth.py 的 COOKIE_NAME 为准）",
            "description": (
                "零登录 UX：请求不带 cookie 时服务端会新签一个身份并在响应里 Set-Cookie，"
                "因此**不会返回 401**。归属校验的拒绝码是 404（与「会话不存在」不可区分）。"
            ),
        }
    }


def security_requirement() -> list[dict]:
    """私有路由挂的 `security` 数组。空列表的写法是 `[{name: []}]`，不是 `[]`。"""
    return [{SECURITY_SCHEME_NAME: []}]


def auth_states_enabled() -> bool:
    """开关：`ERP_CONTRACT_AUTH_STATES=0` 时不再往 OpenAPI 文档里写 security/responses。

    存在的唯一目的是让反向对照能**在真 app 上**跑而不必改动磁盘上的源码：设上这个变量，
    `/openapi.json` 就回到 P4 之前的形状，守卫必须红。默认开；守卫只核对契约与 OpenAPI
    是否一致，不核对这个开关的值 —— 开关关掉而契约仍写私有，本来就该红。
    """
    return (get_env("ERP_CONTRACT_AUTH_STATES") or "1").strip() != "0"


#: FastAPI 自带的文档/探活路由。它们**必须不出现在清单里** —— 这是一条双向核对：
#: 清单写了它们，守卫就报"契约包含内置路由"。
BUILTIN_EXCLUDED_PATHS = frozenset({"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"})


def inject_auth_states(spec: dict) -> dict:
    """把清单里的 `security` 与真实拒绝码写进**已生成的** OpenAPI 文档，原样返回。

    为什么改 spec 而不是改装饰器或路由对象：
    - 装饰器上的 `responses=` / 手工 `security` 是可以自由漏掉的参数，漏一处就是
      "这条接口看起来不需要身份"；契约收在本文件，写出口只有这一处。
    - 实测（fastapi 0.143.0 / starlette 1.7.0）`app.include_router()` **不摊平路由**，
      `app.routes` 里躺着一个 `_IncludedRouter` 占位对象；而 `/docs` 这类内置路由
      虽然是 `APIRoute`、有 `openapi_extra`，却根本不该进契约。逐路由改写会同时踩这两件事
      （第一版就是这么写的，启动即失败）。对 spec 做双向精确集合相等，"清单漏一条"
      和"清单多一条幽灵"都能抓到。

    守卫核对的是 `app.openapi()` 的最终产物，所以把本函数的注入关掉（环境变量
    `ERP_CONTRACT_AUTH_STATES=0`，或在 `web_main` 里断掉这次覆盖）时守卫必须红 ——
    反向对照要的就是这个效果。
    """
    if not auth_states_enabled():
        return spec

    paths = spec.setdefault("paths", {})
    components = spec.setdefault("components", {})
    components.setdefault("securitySchemes", {}).update(security_scheme())

    for contract in ROUTE_CONTRACT.values():
        item = paths.get(contract.path)
        if item is None:
            raise KeyError(
                f"契约清单里的 {contract.method} {contract.path} 在 OpenAPI 文档中不存在。"
                "路由被改名/删除而清单没跟上，或清单写错了 path。宁可 /openapi.json 当场 500，"
                "也不要带着半份契约上线。"
            )
        operation = item.get(contract.method.lower())
        if operation is None:
            raise KeyError(
                f"{contract.path} 存在但没有 {contract.method} 操作，清单与代码不一致。"
            )
        if contract.state in PRIVATE_STATES:
            operation["security"] = security_requirement()
            if contract.rejections:
                responses = operation.setdefault("responses", {})
                for code in contract.rejections:
                    responses[code] = {"description": contract.reason}
    return spec


def install_contract(target) -> bool:
    """把本清单接到 `target.openapi()` 上；已接则原样返回 False（幂等）。

    为什么要"已接就跳过"：测试里会 import 多次同一个 app 对象，重复包装会让
    `inject_auth_states` 跑两遍。当前实现是幂等的，但**不该依赖这一点** ——
    以后往这里加一条"重命名 scheme"之类的改写，双重包装就会让它执行两次，
    而那种失败是静默的（结果看起来仍然合理）。
    """
    if getattr(target, "_erp_contract_installed", False):
        return False
    original = target.openapi

    def openapi() -> dict:
        return inject_auth_states(original())

    target.openapi = openapi
    target._erp_contract_installed = True
    return True

