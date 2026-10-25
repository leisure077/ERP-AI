"""
FastAPI 应用入口
路由注册、CORS 来源白名单、startup/shutdown 事件
"""
import sys
import os
import asyncio
from contextlib import asynccontextmanager, suppress

# 确保项目根目录在 path 中
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from .api.chat import router as chat_router
from .api.citations import router as citations_router
from .api.history import router as history_router
from .auth import require_identity
from .web_config import close_mongo_client
from .openapi_contract import install_contract
from ..agent.download_paths import DOWNLOAD_DIR, safe_child, user_download_root
from ..agent.log_utils import web_logger
from ..agent.backends.sandbox_manager import sandbox_manager
from ..agent.config import SANDBOX_MAINTENANCE_INTERVAL_SECONDS


async def _sandbox_maintenance(stop_event: asyncio.Event) -> None:
    """后台补齐预热池、回收空闲容器。

    主请求中的 HealthMiddleware 才负责“重建 + Proxy 热替换 + 文件回填”；此处
    绝不直接调用 ``health_check_all``，否则 Agent 仍会持有旧后端引用。
    """
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(sandbox_manager.cleanup_idle_sandboxes)
            await asyncio.to_thread(sandbox_manager.ensure_warm_pool)
        except Exception as exc:
            web_logger.warning(f"Sandbox maintenance iteration failed: {exc}")

        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=SANDBOX_MAINTENANCE_INTERVAL_SECONDS
            )
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    web_logger.info("Starting Lab Consumable Agent Web Server...")
    stop_event = asyncio.Event()
    maintenance_task = None
    try:
        # 预热失败不阻止 Web 服务启动；首个请求仍会按需创建并回退到 LocalShell。
        await asyncio.to_thread(sandbox_manager.ensure_warm_pool)
        maintenance_task = asyncio.create_task(
            _sandbox_maintenance(stop_event), name="sandbox-maintenance"
        )
        yield
    finally:
        web_logger.info("Shutting down Lab Consumable Agent Web Server...")
        stop_event.set()
        if maintenance_task is not None:
            maintenance_task.cancel()
            with suppress(asyncio.CancelledError):
                await maintenance_task
        # 不销毁已认领容器：Manager 会把 user → container 映射持久化，重启后可恢复。
        await close_mongo_client()


app = FastAPI(
    title="实验室耗材采购助手",
    description="基于 Harness Engineering 架构的实验室耗材采购智能助手 API",
    version="2.0.0",
    lifespan=lifespan,
)

# CORS：只允许本机前端来源。
#
# 之前这里是 allow_origins=["*"] + allow_credentials=True，实测（2026-10-23）
# Starlette 在这种组合下会把请求的 Origin **原样回声**：
#   Origin: http://evil.example.com -> access-control-allow-origin: http://evil.example.com
#                                          access-control-credentials: true
# 也就是说任意网站都能在用户浏览器里带着凭据打本机 API。规范明确禁止这个组合，
# 而它今天还没咬到人只因为当前没有 cookie —— 一旦引入 session，这一行就是现成的洞。
#
# 正常访问本来是全同源的（前端走 /api，由 next.config.ts rewrite 到 127.0.0.1:8000），
# 所以精确列表不影响任何现有功能；localhost 与 127.0.0.1 两种打开方式都要列上，
# 它们在不同浏览器里是两个不同的 Origin。
ALLOWED_ORIGINS = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 注册路由
app.include_router(chat_router)
app.include_router(citations_router)
app.include_router(history_router)


def install_contract_on_openapi(target: FastAPI) -> None:
    """把 P4 契约清单接到 `target.openapi()` 的出口上（实现见 `install_contract`）。

    单独包一层函数的原因和 P3 的 `safe_get` 一样：反向对照要能在**真 app** 上把这一处
    断掉（`patch.object(web_main, "install_contract_on_openapi", lambda a: None)`），
    而不是只改测试里的假对象。上一版按"注册路由时改写 `route.openapi_extra`"实现，
    实测踩了两个真坑：`app.include_router()` 在本版本不摊平路由（`app.routes` 里是
    `_IncludedRouter` 占位对象），而 `/`、`/health`、`/api/download/{filename}` 三条
    是在 include 之后才定义的 —— 逐路由改写要么一条都匹配不上，要么按调用时点漏路由。
    改到 spec 出口后没有顺序问题，守卫核对的最终产物也就是浏览器实际看到的那份。
    """
    install_contract(target)


# 文件下载目录（图表等生成文件）。根目录与文件名净化规则都在 download_paths 里，
# 因为三个写入点（document_generator / download_sandbox_file 两条分支）必须和这个
# 读取点用同一套规则 —— 少一处就等于给那一处留洞。
# 这里 mkdir 的是**总根** `data/downloads`：它本身不属于任何人，读写用的
# 都是 `user_download_root()` 算出来的 `{user_id}` 子目录（P5）。
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


@app.get("/api/download/{filename}")
async def download_file(filename: str, user_id: str = Depends(require_identity)):
    """提供生成文件（图表PNG等）的HTTP下载。

    **归属（P5 / B 档）**：根由服务端身份算出来 —— `data/downloads/{user_id}/`，
    文件名只在那一个目录里找。A 即使知道 B 的真实文件名也拿不到，因为那个名字
    在 A 的根下不存在。"目录即归属"的代价是这个判断不需要新错误码：
    跨身份命中不了文件，于是与"文件不存在"、"文件名形态非法"共用同一个 404，
    延续 P1 定下的口径（用 403 区分等于替枚举者确认"B 的文件确实存在"）。

    两条与身份有关的实测事实，留在这里免得下次有人以为是 bug：

    1. 返回 `FileResponse` 的路由**拿不到依赖注入里 Set-Cookie 的响应头**
       （fastapi 0.143.0 实测：`isinstance(raw_response, Response)` 那一支不会合并
       `sub_response.headers`；同一份代码返回 dict 时 cookie 正常带上）。
       所以**全新访客**打这条路由时，服务端为本次请求签的身份不会被浏览器记住。
       实际不影响归属判定 —— 根仍然按本次解析出的身份来拼 —— 也不影响真实用户：
       页面加载时 `/api/history` 已经把 cookie 带回来了，下载链接永远在之后点击。
    2. 正因为第 1 条，本函数**不**再自己调 `resolve_identity` 去补 cookie：
       那样会对同一个请求签两次身份，两次结果还不是同一个用户。
    """
    root = user_download_root(user_id)
    file_path = safe_child(filename, root) if root is not None else None
    if file_path is None or not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="application/octet-stream",
    )


@app.get("/")
async def root():
    return {"message": "实验室耗材采购助手 API", "version": "2.0.0"}


@app.get("/health")
async def health():
    return {"status": "ok"}


# 契约挂在 app.openapi() 的出口上，因此与路由定义顺序无关（见 install_contract_on_openapi）。
install_contract_on_openapi(app)


if __name__ == "__main__":
    import uvicorn
    # 只绑 IPv4 回环。历史注：P1 之前这条注释写的是"/api/history 与 /api/download 尚无鉴权"，
    # 前半句现在不成立了（/api/history 与 /api/chat 走服务端签发的 session cookie），
    # 后半句从 P5 起也不成立了（/api/download 按身份限根，见上面的 download_file）。
    # 但**绑回环仍然不是鉴权**：零登录 UX 下"谁能连上 8000 谁就能领一个身份"这件事
    # 本身就靠回环兜着，而绕过 agent 直连 MCP(9000) 的调用至今不经审批。
    # 前端 next.config.ts 的 rewrite 目标本来就是 127.0.0.1:8000。
    # 本机交付不需要公网/局域网访问；跨机联调请临时改回并自行补鉴权，不要直接暴露。
    uvicorn.run(app, host="127.0.0.1", port=8000)
