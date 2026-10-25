"""鉴权 P4：OpenAPI 契约守卫。

**这里守的是什么**：P1/P2/P2.5 把身份与归属做对了，但那些"对"只存在于代码里。
P4 之前的实测基线（`docs/AUTH_DESIGN.md` 第 8 节）：13 条路由**顶层 security 无、
`components.securitySchemes` 无**，声明的响应码只有 200/422 —— 契约层面私有接口和
公开接口长得一模一样。这份测试把"私有路由必须在契约里说自己是私有"变成硬卡点。

**三方核对**（少了任何一方都留洞）：
1. `ROUTE_CONTRACT`（`src/api_view/openapi_contract.py`）—— 人工维护的真相；
2. `app.openapi()` 的最终产物 —— 浏览器和客户端实际看到的东西；
3. 路由的 `dependant` 依赖图 + 源码 AST —— 代码实际做了什么。

**为什么三方都要**：只看 1 和 2 的话，"清单和契约都写着私有、但路由上的身份依赖被人摘掉"
这类漂移完全看不见；只看 3 的话，那两条**手动 `resolve_identity`** 的流式路由会被静默判成公开
（依赖不经过 `Depends`，依赖图里是空的 —— 原因见 auth.py:92-118，注入依赖的 cookie
对 StreamingResponse 会被丢掉）。所以流式路由的身份形状单独用 AST 钉。

**档位与拒绝码口径**（用户 2026-10-25 确认）：不声明 401/403 —— 零登录 UX 下
`resolve_identity` 没有任何拒绝分支，401 今天不是真实可达响应；403 是 P1 有意回避的
（承认"这个 thread 存在但不是你的"等于给枚举者免费信息）。声明的是**真实存在的那条 404**，
并且反过来用 AST 证明"声明了 404 的代码确实会抛 404"。
"""
from __future__ import annotations

import ast
import inspect
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.openapi.utils import get_openapi as fastapi_get_openapi

from src.api_view import openapi_contract as contract
from src.api_view import web_main
from src.api_view.api import chat as chat_module
from src.api_view.web_main import app

#: OpenAPI 文档里 method 的写法（小写）。
OPENAPI_METHODS = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
#: `route.methods` 里的写法（**大写**）。这两个集合曾经共用一个 `("get", "post", …)` 的小写
#: 元组，于是 `if method in HTTP_METHODS` 对 APIRoute 永远为假 —— flatten 出 17 条、
#: by_key 却是 0 条，交叉校验全部空过。分开命名是为了让这种大小写错位没法再犯一次。
ROUTE_METHODS = tuple(m.upper() for m in OPENAPI_METHODS)


# ---------------------------------------------------------------- 原始 / 注入后的 spec


#: 从 `app` 上原样透传给 `get_openapi` 的参数。逐个在 fastapi 0.143.0 上实测过取值：
#: title='实验室耗材采购助手' / version='2.0.0' / openapi_version='3.1.0' / summary=None /
#: description=实际文案 / servers=[] / terms_of_service=None / contact=None /
#: license_info=None / separate_input_output_schemas=True。
#: **`tags` 不在** —— `FastAPI.__init__` 把入参存成 `app.openapi_tags`（实测存在，本项目
#: 为 None），实例上**没有** `.tags`（实测 hasattr 为 False），照抄签名就会 AttributeError。
#:
#: **`webhooks` 不在这里** —— 签名里它是"路由列表"，而 `app.webhooks` 是个
#: `APIRouter` 对象，直接透传会在 fastapi 内部炸成
#: `TypeError: 'APIRouter' object is not iterable`（实测踩过）。本项目没用 webhook，
#: 留默认值 None 才是正确形状。
#: **`external_docs` 也不在** —— 签名里有这个参数，但 `FastAPI.__init__` 没往实例上存，
#: `getattr(app, 'external_docs')` 是 AttributeError。
#:
#: 之所以一度改成"按签名 + hasattr 自动派生"：手抄参数表漏一个就会产出一份"形状差一点"
#: 的假基线，而假基线比没有基线更坏。自动派生同样会产出假基线 —— 它把上面两个坑都
#: 当成"app 上有的就传"。现在用显式清单 + 下面的必填校验：漏传**有默认值**的参数由这份
#: 清单承担，漏传**必填**参数会当场 AssertionError，绝不可能静默生成错误基线。
_SPEC_FROM_APP = ("title", "version", "openapi_version", "summary", "description",
                  "servers", "terms_of_service", "contact", "license_info",
                  "separate_input_output_schemas")


def raw_spec():
    """未经注入的 OpenAPI 文档，即 P4 之前实测到的那份形状。

    注意 `get_openapi` 是 `fastapi.openapi.utils` 的**模块级关键字参数函数**，
    不是 `FastAPI` 的方法（`type(app).get_openapi` 实测 AttributeError）。
    """
    params = inspect.signature(fastapi_get_openapi).parameters
    for name in _SPEC_FROM_APP:
        if not hasattr(app, name):
            raise AssertionError(
                f"app 上已经没有 {name} 了 —— 透传清单和当前 fastapi 版本对不上，"
                "基线会失真，先实测再改这里，别靠猜补一个值")
    required = {name for name, p in params.items() if p.default is inspect.Parameter.empty}
    not_passed = sorted(required - set(_SPEC_FROM_APP) - {"routes"})
    if not_passed:
        raise AssertionError(
            f"fastapi 的 get_openapi 新增了必填参数 {not_passed}，本清单还没传 —— "
            "继续跑只会产出一份缺字段的假基线")
    kwargs = {name: getattr(app, name) for name in _SPEC_FROM_APP}
    return fastapi_get_openapi(routes=app.routes, **kwargs)


# ---------------------------------------------------------------- 展开 app.routes


def flatten_routes(target) -> list:
    """把 `app.routes` 里的 `_IncludedRouter` 占位对象摊平成 (path, route)。

    实测（fastapi 0.143.0 / starlette 1.7.0）：`app.include_router(router)` **不会**
    把子路由写进 `app.routes`，那里留下的是一个不带 `path` 的 `_IncludedRouter` 包装对象。
    第一版守卫按 `route.openapi_extra` 逐条改写，结果一条 API 路由都没匹配上（只剩 `/`、
    `/health`、`/api/download/{filename}` 这三条直接注册的），启动即失败；第二版以为占位
    对象上有 `routes`，实测**也没有** —— 真正的入口是 `original_router`（一个 `APIRouter`）。
    FastAPI 内部另外缓存了一份摊平结果（`effective_candidates()`），那是私有实现，
    拿它做守卫的话它哪天改形状我们就一起瞎，所以只走公开面。

    路径直接用 `route.path`，不再叠加 prefix：实测 include 时 prefix 已经并进子路由的
    `path`（`/api/chat/stream`），叠了反而变成 `/api/chat/api/chat/stream` 这种双倍前缀。
    """
    out: list[tuple[str, object]] = []

    def walk(routes) -> None:
        for route in routes:
            original = getattr(route, "original_router", None)
            if original is not None:  # _IncludedRouter
                walk(original.routes)
                continue
            if getattr(route, "routes", None) is not None:  # 嵌套 APIRouter
                walk(route.routes)
                continue
            path = getattr(route, "path", None)
            if path is not None:
                out.append((path, route))

    walk(target.routes)
    return out


def spec_operations(spec: dict) -> dict[tuple[str, str], dict]:
    """OpenAPI 文档里的 (METHOD, path) → operation 对象。"""
    ops: dict[tuple[str, str], dict] = {}
    for path, item in spec.get("paths", {}).items():
        for method, operation in item.items():
            if method in OPENAPI_METHODS:
                ops[(method.upper(), path)] = operation
    return ops


def auth_calls_of(route) -> set[str]:
    """路由依赖图里出现的认证函数名。"""
    names: set[str] = set()

    def walk(dependant) -> None:
        call = getattr(dependant, "call", None)
        if call is not None:
            names.add(getattr(call, "__name__", "?"))
        for sub in getattr(dependant, "dependencies", []) or []:
            walk(sub)

    walk(route.dependant)
    return names


def _function_node(source: str, func_name: str) -> ast.FunctionDef:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef) and node.name == func_name:
            return node
    raise AssertionError(f"源码里找不到函数 {func_name}")


def raises_status_code(source: str, func_name: str, code: int) -> bool:
    """该函数体内是否出现 `raise HTTPException(status_code=404, ...)`。

    只认 `status_code=` 关键字，不认位置参数（`HTTPException(404, ...)` 是合法写法，
    但项目里全部用关键字；真要换写法时这条守卫会红，那是可以接受的假红 ——
    假红的代价是一次解释，漏判的代价是一条谎话契约）。
    """
    for node in ast.walk(_function_node(source, func_name)):
        if not isinstance(node, ast.Raise) or node.exc is None:
            continue
        call = node.exc
        if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "HTTPException":
            for kw in call.keywords:
                if kw.arg == "status_code" and isinstance(kw.value, ast.Constant) \
                        and kw.value.value == code:
                    return True
    return False


def calls_in_function(source: str, func_name: str) -> set[str]:
    """函数体内出现过的调用名，用于钉"手动 resolve_identity"。"""
    return {
        getattr(node.func, "id", getattr(node.func, "attr", ""))
        for node in ast.walk(_function_node(source, func_name))
        if isinstance(node, ast.Call)
    }


def chat_module_source() -> str:
    """`src/api_view/api/chat.py` 的源码。

    单独提一个函数而不是在两个测试类里各 `setUpClass` 一份：反向对照要在源码上做
    "把 404 换成 403"的字符串替换，替换的**锚点文案**必须和被测源码逐字一致，
    两处各自读源码就容易出现"一处替换成功、一处替换了个空字符串"。
    """
    return inspect.getsource(chat_module)


def guarded_spec():
    """清单侧对照用的 spec：**显式**过一遍 `inject_auth_states`。

    为什么不直接 `app.openapi()`：对照要在清单上做"只拆某一条"的改动（把某个 OWNER 换成
    AUTH_ONLY、加一个幽灵条目……），这些改动必须经过注入函数才能反映到产物上；用真实
    `app.openapi()` 的话，产物由**装在当前进程里的那份清单**决定，patch 不 patch 得看
    import 时序，对照就不可控。

    **但它的代价是实测出来的**：落盘对照 C1 把 `web_main` 的接线断掉后，只用本函数的
    核对全绿 —— 合成 spec 把"接线在不在"这个前提吞掉了。所以真实出口另有一条
    `test_installed_openapi_output_matches_contract` 钉着，两份产物各自有归属。
    """
    with patch.object(contract, "auth_states_enabled", lambda: True):
        return contract.inject_auth_states(raw_spec())


def contract_inconsistencies(entries=None) -> list[str]:
    """清单自身的一致性规则，返回**人话描述的违例列表**（空 = 通过）。

    为什么提成函数而不是写成断言：反向对照要证明"拆掉某条防线时守卫会红"，
    那只有在"绿灯用例和对照调用同一份规则"时才是真证据。断言写在各个 test 方法里，
    对照就只能自己复制一份逻辑，那份逻辑不是守卫，是镜像。
    """
    entries = contract.contract_entries() if entries is None else entries
    bad: list[str] = []
    seen: set[tuple[str, str]] = set()
    for c in entries:
        key = (c.method, c.path)
        if key in seen:
            bad.append(f"{key} 在清单里写重了，dict 会静默覆盖")
        seen.add(key)
        if c.state not in (contract.OWNER, contract.OWNER_PATH, contract.AUTH_ONLY,
                           contract.PUBLIC):
            bad.append(f"{key} 档位非法：{c.state}")
        elif c.state in (contract.OWNER, contract.OWNER_PATH) \
                and c.rejections != (contract.OWNER_REJECTION,):
            bad.append(f"{key} 是归属路由却没恰好声明 404：{c.rejections}")
        elif c.state == contract.AUTH_ONLY and c.rejections:
            bad.append(f"{key} 只认证却声明了拒绝码（零登录下不存在这条分支）：{c.rejections}")
        if c.state == contract.OWNER_PATH:
            # OWNER_PATH 是"按路径归属"：资源不是会话，所以它**不该**带 thread_id。
            # 带了就说明这一条其实是按会话归属的，应当改用 OWNER —— 而那意味着
            # 依赖里少了一个真实的 thread 校验，是往松的方向漂，必须报。
            if "{thread_id}" in c.path:
                bad.append(f"{key} 带 thread_id 却标 owner_path：按会话归属应当用 owner")
            if c.auth_via != "depends":
                bad.append(f"{key} 是 owner_path 却声称认证形状 {c.auth_via}")
        if any(code in ("401", "403") for code in c.rejections):
            bad.append(f"{key} 声明了 401/403：本轮口径是不写真实不存在的码")
        if c.state == contract.PUBLIC:
            if not c.reason.strip():
                bad.append(f"{key} 公开却没写 reason")
            if c.auth_via != "none":
                bad.append(f"{key} 标 PUBLIC 却声称认证形状 {c.auth_via}")
        elif not c.reason.strip():
            bad.append(f"{key} 私有却没写 reason")
        if key[1] in contract.BUILTIN_EXCLUDED_PATHS:
            bad.append(f"{key} 把内置文档路由写进了契约")
    return bad


def spec_inconsistencies(spec: dict, entries=None) -> list[str]:
    """清单 ↔ OpenAPI 产物：security、响应码、securityScheme、双向操作集合。"""
    entries = contract.contract_entries() if entries is None else entries
    by_key = {(c.method, c.path): c for c in entries}
    ops = spec_operations(spec)
    bad: list[str] = []

    schemes = spec.get("components", {}).get("securitySchemes", {})
    if contract.SECURITY_SCHEME_NAME not in schemes:
        bad.append("components.securitySchemes 里没有契约声明的那个方案")
    else:
        scheme = schemes[contract.SECURITY_SCHEME_NAME]
        if scheme.get("in") != "cookie":
            bad.append(f"安全方案不是 cookie（现在是 {scheme.get('in')!r}）——"
                       "身份形状是 HttpOnly cookie，换成 Authorization 等于让前端脚本能读到它")
    if "security" in spec:
        bad.append("顶层 security 会覆盖 PUBLIC 那几条，必须逐路由声明")

    for key in set(ops) - set(by_key):
        bad.append(f"{key} 出现在 OpenAPI 却没登记清单（新路由默认公开？）")
    for key in set(by_key) - set(ops):
        bad.append(f"{key} 登记在清单却不在 OpenAPI 里（幽灵条目）")

    for key, c in by_key.items():
        operation = ops.get(key)
        if operation is None:
            continue
        security = operation.get("security")
        if c.state in contract.PRIVATE_STATES and security is None:
            bad.append(f"{key} 契约说私有，OpenAPI 里没有 security")
        if c.state == contract.PUBLIC and security is not None:
            bad.append(f"{key} 契约说公开，OpenAPI 里却挂了 security")
        declared = set(operation.get("responses", {}))
        missing = set(c.rejections) - declared
        if missing:
            bad.append(f"{key} 缺拒绝码声明 {sorted(missing)}")
        extra = declared - {"200", "422"} - set(c.rejections)
        if extra:
            bad.append(f"{key} 出现契约之外的响应码 {sorted(extra)}")
    return bad


def dependency_inconsistencies(by_key: dict, entries=None) -> list[str]:
    """清单 ↔ 代码依赖图。`by_key` 来自 `flatten_routes(app)`。"""
    entries = contract.contract_entries() if entries is None else entries
    bad: list[str] = []
    for c in entries:
        key = (c.method, c.path)
        route = by_key.get(key)
        if route is None:
            continue  # 展开失败由 test_expansion_actually_found_the_routes 单独钉死
        names = auth_calls_of(route)
        if c.state in contract.PRIVATE_STATES and c.auth_via == "depends":
            needed = contract.EXPECTED_DEPENDENCY[c.state]
            if needed not in names:
                bad.append(f"{key} 契约说 {c.state}，依赖图里没有 {needed}（只有 {sorted(names)}）")
            if c.state == contract.OWNER and "require_thread_member" not in names \
                    and "require_identity" in names:
                bad.append(f"{key} 归属校验被降级成只认证")
        if c.state == contract.PUBLIC:
            leaked = names & {"require_identity", "require_thread_member"}
            if leaked:
                bad.append(f"{key} 标公开却挂着身份依赖 {sorted(leaked)}")
    return bad


# ---------------------------------------------------------------- 清单自身


class TestContractSelfConsistency(unittest.TestCase):
    """清单必须自己先讲得通，否则三方核对无从谈起。

    规则本体在 `contract_inconsistencies()` —— 绿灯用例与反向对照共用同一份实现，
    否则"对照"只是把守卫的逻辑抄一遍，抄的那个人不会红。
    """

    def test_contract_is_self_consistent(self):
        self.assertEqual(contract_inconsistencies(), [], "清单自身不一致")

    def test_entry_count_matches_the_dict(self):
        # dict 会吞掉重复键：写重一条 (method, path) 时 `len(ROUTE_CONTRACT)` 仍是 13，
        # 只有"原始条数 != dict 条数"能抓到这种静默覆盖。
        self.assertEqual(len(contract.contract_entries()), len(contract.ROUTE_CONTRACT))
        self.assertEqual(len(contract.contract_entries()), 13,
                         "契约条数变了：新增路由要么登记要么显式排除（文档 8.x 的数字要跟着改）")

    def test_state_distribution_owner_six_owner_path_one_auth_only_four_public_two(self):
        # 档位分布也是契约的一部分：设计稿问题一列的 7 条"必须校验归属"里，
        # download 那条从 P5 起按**路径**归属，所以它是 OWNER_PATH 而不是 OWNER ——
        # 两者的依赖形状不同，混成一档会让"归属被降级"那条规则失去判据。
        from collections import Counter

        counts = Counter(c.state for c in contract.contract_entries())
        self.assertEqual(counts[contract.OWNER], 6)
        self.assertEqual(counts[contract.OWNER_PATH], 1)
        self.assertEqual(counts[contract.AUTH_ONLY], 4)
        self.assertEqual(counts[contract.PUBLIC], 2)

    def test_cookie_name_is_not_published_in_the_scheme(self):
        """安全方案的 `name` 不能等于真实 cookie 名。

        `/openapi.json` 任何能连到 8000 的进程都读得到。真实 cookie 名按 P1 口径是实现细节
        （换实现时不该连带改契约），把它印到公开文档里没有收益，只有额外信息量。
        """
        from src.api_view.auth import COOKIE_NAME

        scheme = contract.security_scheme()[contract.SECURITY_SCHEME_NAME]
        self.assertNotIn(COOKIE_NAME, json.dumps(scheme, ensure_ascii=False),
                         "公开契约里泄露了真实 cookie 名")

    def test_scheme_documentation_states_the_zero_login_truth(self):
        # 契约文档必须说清"不会返回 401"，否则读 `/docs` 的人会按常规 REST 预期等一个 401，
        # 并以为拿不到 401 就是自己没带上身份。
        scheme = contract.security_scheme()[contract.SECURITY_SCHEME_NAME]
        self.assertIn("401", scheme["description"])
        self.assertIn("404", scheme["description"])


# ---------------------------------------------------------------- OpenAPI 产物


class TestOpenApiSpecMatchesContract(unittest.TestCase):
    """契约清单 ↔ `/openapi.json` 最终产物，双向逐字核对。"""

    @classmethod
    def setUpClass(cls):
        cls.spec = guarded_spec()
        cls.ops = spec_operations(cls.spec)

    def test_spec_matches_contract(self):
        self.assertEqual(spec_inconsistencies(self.spec), [], "OpenAPI 产物与清单不一致")

    def test_scheme_exists_and_is_a_cookie(self):
        scheme = self.spec["components"]["securitySchemes"][contract.SECURITY_SCHEME_NAME]
        self.assertEqual(scheme["type"], "apiKey")
        # **这一行是整个 P4 的身份形状声明**：身份走 HttpOnly cookie，
        # 不走 Authorization、不进 localStorage，前端脚本读不到它。
        self.assertEqual(scheme["in"], "cookie")

    def test_private_route_count_with_security_is_eleven(self):
        # 11 = 6 条按会话归属 + 1 条按路径归属（P5 的下载）+ 4 条只认证。
        # 逐条数一遍是因为"清单说私有而产物没 security"
        # 这类漂移只需要一条漏网就足以让 `/docs` 上的接口看起来不用登录。
        secured = [key for key, op in self.ops.items() if op.get("security") is not None]
        self.assertEqual(len(secured), 11)
        private = {k for k, c in contract.ROUTE_CONTRACT.items() if c.state in contract.PRIVATE_STATES}
        self.assertEqual(set(secured), private)

    def test_download_route_is_owner_path_and_the_url_carries_no_identity(self):
        """P5 的下载路由：私有、声明真实 404，但 URL 形状里**不**出现身份 id。

        这一条盯的是决策一的两个部分，缺一个都不算落实：
        - 档位必须是 OWNER_PATH 且带 404 —— 否则"公开"又变成既成事实；
        - 路径必须是 `/api/download/{filename}` 这一段 —— 身份在**服务端拼根**时用，
          不进 URL。URL 带上 `{user_id}` 就等于把身份 id 写进浏览器历史、
          代理日志和后端访问日志，而它换来的只是"多一条要净化的路径参数"。
        """
        c = contract.ROUTE_CONTRACT[("GET", "/api/download/{filename}")]
        self.assertEqual(c.state, contract.OWNER_PATH)
        self.assertEqual(c.rejections, (contract.OWNER_REJECTION,))
        self.assertEqual(c.auth_via, "depends")
        self.assertIn("归属", c.reason)
        self.assertNotIn("待办", c.reason, "reason 还写着待办：实现与文档已经跟上，待办条目要删")
        op = self.ops[("GET", "/api/download/{filename}")]
        self.assertIsNotNone(op.get("security"), "契约说私有而产物没有 security")
        self.assertIn("404", op.get("responses", {}))

    def test_injection_is_idempotent(self):
        # 重复注入不该改变产物，否则将来加一条"重命名 scheme"之类的改写就会双重执行。
        # 显式开关注入：env-off 时 inject 会原样返回，"幂等"就变成空过（实测会假绿）。
        first = guarded_spec()
        with patch.object(contract, "auth_states_enabled", lambda: True):
            again = contract.inject_auth_states(json.loads(json.dumps(first)))
        self.assertEqual(first, again)

    def test_install_contract_is_idempotent(self):
        self.assertTrue(getattr(app, "_erp_contract_installed", False),
                        "web_main 没装上契约包装 —— 守卫仍然会绿，但真实 /openapi.json 是旧的")
        self.assertFalse(contract.install_contract(app), "重复安装应当被拒绝")

    def test_installed_openapi_output_matches_contract(self):
        """真实出口那条路：`app.openapi()` 的产物就是 `/openapi.json` 会返回的东西。

        **这条是被落盘对照 C1 逼出来的**。C1 把 `web_main` 里的接线断掉之后，守卫只红两条
        元测试（安装幂等、两次调用稳定），核心的"产物 ↔ 清单"核对照样绿 —— 因为
        `guarded_spec()` 自己显式过了一遍 `inject_auth_states`，等于把"有没有接线"这件事
        从核对对象里拿掉了。合成 spec 用来做**清单侧**的对照（能精确控制拆哪一条），
        真实 `app.openapi()` 用来做**出口侧**的核对，两者不能互相替代。
        """
        self.assertTrue(getattr(app, "_erp_contract_installed", False),
                        "web_main 没装契约包装：真实 /openapi.json 里没有 securityScheme")
        self.assertEqual(spec_inconsistencies(app.openapi()), [],
                         "真实 app.openapi() 产物与清单不一致：接线断了，或注入改了形状")

    def test_openapi_output_is_stable_across_calls(self):
        # FastAPI 缓存 `app.openapi_schema`，而我们的包装在缓存之外做注入。
        # 若哪天包装把 spec 改坏，两次调用的产物会漂。
        a, b = app.openapi(), app.openapi()
        self.assertEqual(a, b)
        self.assertEqual(spec_operations(a), spec_operations(guarded_spec()))

    def test_uninjected_spec_is_the_measured_p4_baseline(self):
        """P4 之前的形状：13 条操作、securityScheme 无、响应码只有 200/422。

        把"基线"钉在测试里：哪天有人绕过清单去装饰器上手工声明，原始 spec 会多出东西，
        这里会红并提醒"基线变了，文档第 8 节的数字要跟着改"。
        """
        raw = raw_spec()
        ops = spec_operations(raw)
        self.assertEqual(len(ops), 13)
        self.assertNotIn("securitySchemes", raw.get("components", {}))
        for (method, path), operation in ops.items():
            self.assertNotIn("security", operation, f"{method} {path} 在注入前就有 security")
            self.assertTrue(set(operation.get("responses", {})) <= {"200", "422"},
                            f"{method} {path} 基线里有额外响应码")


# ---------------------------------------------------------------- 依赖图交叉校验


class TestDependencyGraphCrossCheck(unittest.TestCase):
    """清单 ↔ 代码实际依赖。清单说私有而依赖图里没有身份，就是真洞。"""

    @classmethod
    def setUpClass(cls):
        cls.by_key: dict[tuple[str, str], object] = {}
        for path, route in flatten_routes(app):
            # `route.methods` 是**大写**集合（{'DELETE'}），清单键也是大写，两边直接对得上。
            for method in getattr(route, "methods", set()) or set():
                if method in ROUTE_METHODS:
                    cls.by_key.setdefault((method, path), route)
        # 内置路由（/docs 之类）也在 app.routes 里，它们不参与契约；
        # 业务路由必须全部能展开到，否则"某条路由突然消失"会让交叉校验静默少核对。
        business = {k for k in contract.ROUTE_CONTRACT if k[1] not in contract.BUILTIN_EXCLUDED_PATHS}
        covered = business & set(cls.by_key)
        # 两条流式路由与 PUBLIC 那三条走的是别的方式核对（AST / 无依赖），
        # 这里只要求"清单里的路由都能在 app.routes 展开结果里找到"。
        missing = business - covered
        cls.missing = missing

    def test_expansion_actually_found_the_routes(self):
        """展开逻辑坏掉时，其余交叉校验会**全部空过**（`route is None` 就 continue）。

        所以必须先证明"清单里的每一条都能展开到真实 route 对象"，交叉校验才有牙。
        这是本轮最值得记的一条测法：一个"找不到就跳过"的守卫，等于没有守卫。
        """
        self.assertEqual(self.missing, set(), "有清单条目展开不到 route，交叉校验已失效")
        self.assertGreaterEqual(len(self.by_key), 12,
                                f"app.routes 展开只剩 {len(self.by_key)} 条，"
                                "_IncludedRouter 的形状大概变了")
        for key, route in self.by_key.items():
            if key[1] in contract.BUILTIN_EXCLUDED_PATHS:
                continue
            self.assertTrue(hasattr(route, "dependant"), key)

    def test_dependency_graph_matches_contract(self):
        """规则本体在 `dependency_inconsistencies()`，与反向对照共用同一份实现。

        它同时盯三种漂移：
        - 契约说私有、依赖图里没有身份依赖（真洞）；
        - **归属路由被降级成只认证**（`require_thread_member` 换成 `require_identity`）——
          只看"有没有身份依赖"查不出来，只看契约也查不出来，因为档位没写错；
        - PUBLIC 却挂着身份依赖（清单过期，或有人偷偷给公开接口加了半个身份）。
        """
        self.assertEqual(dependency_inconsistencies(self.by_key), [],
                         "清单与代码依赖图不一致")


# ---------------------------------------------------------------- 手动认证的两条流式路由


class TestManualStreamRoutes(unittest.TestCase):
    """依赖图看不见它们，所以单独用 AST 钉 —— 这是本轮最容易静默失效的一处。"""

    @classmethod
    def setUpClass(cls):
        # 注意是 `src.api_view.api.chat` 这个模块，不是 `web_main.chat_module`
        # —— 后者不存在（web_main 只 `from .api.chat import router`，我第一版按记忆写，
        # 跑起来直接 AttributeError）。
        cls.source = chat_module_source()

    def test_stream_routes_resolve_identity_in_body(self):
        for func in ("chat_stream", "chat_resume"):
            with self.subTest(func=func):
                names = calls_in_function(self.source, func)
                self.assertIn("resolve_identity", names,
                              f"{func} 不再自己取身份了？那它应当改回 Depends 并更新清单档位")
                self.assertIn("attach_identity_cookie", names,
                              f"{func} 取到身份却没贴 cookie：下一个请求就是全新身份")

    def test_stream_routes_reject_foreign_threads_with_404(self):
        # auth_via="manual" 的路由无法靠依赖图核对"拒绝"，所以核对源码里的 raise 404。
        for func in ("chat_stream", "chat_resume"):
            with self.subTest(func=func):
                self.assertTrue(raises_status_code(self.source, func, 404),
                                f"{func} 的归属拒绝不再是 404")

    def test_contract_marks_them_as_manual(self):
        for key in (("POST", "/api/chat/stream"), ("POST", "/api/chat/{thread_id}/resume")):
            self.assertEqual(contract.ROUTE_CONTRACT[key].auth_via, "manual", key)


# ---------------------------------------------------------------- 404 声明 ↔ 源码


class TestDeclaredRejectionsExistInCode(unittest.TestCase):
    """声明了 404 的路由，源码里必须真的会抛 404 —— 反向核对，防止契约变成谎话。"""

    #: (清单键, 源码模块, 函数名)
    HANDLED_BY = [
        (("POST", "/api/chat/stream"), "chat", "chat_stream"),
        (("POST", "/api/chat/{thread_id}/resume"), "chat", "chat_resume"),
        (("GET", "/api/chat/{thread_id}/state"), "chat", "chat_state"),
        (("GET", "/api/chat/{thread_id}/history"), "chat", "chat_history"),
        (("GET", "/api/history/{thread_id}/messages"), "history", "get_messages"),
        (("DELETE", "/api/history/{thread_id}"), "history", "delete_conversation"),
    ]

    MODULES = {
        "chat": "src.api_view.api.chat",
        "history": "src.api_view.api.history",
    }

    def test_every_owner_route_raises_404_itself_or_via_dependency(self):
        # 4 条走 `Depends(require_thread_member)` 的路由，404 来自依赖而不是函数体。
        # 所以"函数体里有没有 raise 404"只适用于 auth_via="manual" 的那两条，
        # 另外 4 条要核对的是**依赖函数本身**会抛 404 —— 否则声明同样是我编的。
        import importlib

        for key, module_name, func_name in self.HANDLED_BY:
            contract_entry = contract.ROUTE_CONTRACT[key]
            self.assertEqual(contract_entry.state, contract.OWNER, key)
            self.assertIn("404", contract_entry.rejections, key)
            module = importlib.import_module(self.MODULES[module_name])
            source = inspect.getsource(module)
            if contract_entry.auth_via == "manual":
                self.assertTrue(raises_status_code(source, func_name, 404),
                                f"{key} 的 {func_name} 里没有 raise 404")

    def test_owner_path_route_raises_its_404_in_its_own_body(self):
        """OWNER_PATH 的 404 不来自依赖（`require_identity` 里没有拒绝分支），只能来自函数体。

        所以这一档必须单独核对：只看"挂了 require_identity"证明不了越权会被拒 ——
        身份解析成功、根却拼错（比如退回扁平根）时，依赖图完全看不出来。
        """
        source = inspect.getsource(web_main)
        self.assertTrue(raises_status_code(source, "download_file", 404),
                        "GET /api/download 的契约声明了 404，函数体里却没有那条 raise")
        names = calls_in_function(source, "download_file")
        self.assertIn("user_download_root", names,
                      "读取点不再按身份算根 → 归属退回成扁平根，跨用户又能互相取文件了")
        self.assertIn("safe_child", names, "文件名不再走共用的净化规则")
        self.assertNotIn("resolve_identity", names,
                         "函数体里自己签身份会与 Depends(require_identity) 各签一个，"
                         "同一个请求拿到两个不同用户")

    def test_require_thread_member_raises_404(self):
        from src.api_view import auth

        self.assertTrue(raises_status_code(inspect.getsource(auth), "require_thread_member", 404),
                        "归属校验的拒绝码不是 404，那契约里 6 条 404 声明全部过期")

    def test_resolve_identity_never_raises_a_rejection(self):
        """零登录的根因：`resolve_identity` 没有拒绝分支，所以 401 不是真实可达响应。

        这条用例是"本轮不声明 401"这个决定的防回归：哪天有人给无 cookie 加 401，
        这里会红并提醒"401 变成真的了，把契约和清单一起补上"。
        """
        from src.api_view import auth

        names = calls_in_function(inspect.getsource(auth), "resolve_identity")
        self.assertNotIn("HTTPException", names,
                         "resolve_identity 开始拒绝请求了 → 契约需要重新声明 401")


# ---------------------------------------------------------------- AST 扫描器自身


class TestScannerRobustness(unittest.TestCase):
    """扫描器自己也要被测：它对"形态稍微变一下的写法"是否仍能判对，决定守卫有没有牙。"""

    WITH_KEYWORD = """
async def a():
    raise HTTPException(status_code=404, detail="x")
"""
    WITH_OTHER_CODE = """
async def b():
    raise HTTPException(status_code=403, detail="x")
"""
    POSITIONAL = """
async def c():
    raise HTTPException(404, "x")
"""
    INSIDE_NESTED = """
async def d():
    if not ok:
        raise HTTPException(status_code=404, detail="x")
"""
    NOTHING = """
async def e():
    return {"ok": True}
"""

    def test_detects_keyword_form(self):
        self.assertTrue(raises_status_code(self.WITH_KEYWORD, "a", 404))

    def test_does_not_confuse_another_code(self):
        self.assertFalse(raises_status_code(self.WITH_OTHER_CODE, "b", 404))
        self.assertTrue(raises_status_code(self.WITH_OTHER_CODE, "b", 403))

    def test_rejects_positional_form_by_design(self):
        # 有意写成"假红"而不是"假绿"：项目里全部用关键字形式，出现位置参数说明写法变了，
        # 守卫应当把人叫来看一眼，而不是静默认为"没有 404"。
        self.assertFalse(raises_status_code(self.POSITIONAL, "c", 404))

    def test_detects_inside_nested_branch(self):
        self.assertTrue(raises_status_code(self.INSIDE_NESTED, "d", 404))

    def test_absent_when_no_raise(self):
        self.assertFalse(raises_status_code(self.NOTHING, "e", 404))

    def test_missing_function_is_a_failure_not_a_false(self):
        with self.assertRaises(AssertionError):
            raises_status_code(self.NOTHING, "nonexistent", 404)


# ---------------------------------------------------------------- 反向对照（进程内）


def patched_entries(mutate) -> list[contract.RouteContract]:
    """取真清单的副本并交给 `mutate(entries)` 就地拆一处防线。

    每个对照只拆**一处**，并断言违例信息恰好指向那一处 —— 这是 P3 学到的规矩：
    拆两处还只报一条，等于没有归属；只断言"有违例"而不看内容，则任何一条规则都能
    冒充成这一条的功劳。
    """
    entries = [contract.RouteContract(method=c.method, path=c.path, state=c.state,
                                      rejections=c.rejections, auth_via=c.auth_via,
                                      reason=c.reason)
               for c in contract.contract_entries()]
    mutate(entries)
    return entries


def fake_route_with(*dep_names: str):
    """造一个只带指定依赖名的假 route，用来模拟"代码里的 Depends 被摘掉/换掉"。

    `auth_calls_of` 读的是 `dependant.call.__name__`，所以必须给真的函数对象而不是
    lambda（lambda 的 `__name__` 恒为 `'<lambda>'`，那样每条桩都会被认成同一种依赖，
    对照就废了）。
    """
    def make(name: str):
        def call() -> None:
            return None
        call.__name__ = name
        return call

    dependants = [SimpleNamespace(call=make(name), dependencies=[]) for name in dep_names]
    return SimpleNamespace(dependant=SimpleNamespace(call=None, dependencies=dependants))


class TestReverseControlsInProcess(unittest.TestCase):
    """每一条防线都要能被单独拆掉、并让**对应那条规则**报出来。

    这些用例本身就是反向对照，跑在默认绿灯套件里，等于把"这套守卫有牙"长期钉住。
    规则本体全部取自绿灯用例用的同一份函数（`contract_inconsistencies` /
    `spec_inconsistencies` / `dependency_inconsistencies`）—— 如果对照另写一份逻辑，
    那份逻辑不是守卫，只是守卫的镜像，拆掉真守卫时它照样绿。
    改磁盘源码的另一轮对照见 `docs/AUTH_DESIGN.md` 第 8 节。
    """

    # ---- 清单侧 ----

    def test_control_owner_route_drops_its_404(self):
        def mutate(entries):
            for i, c in enumerate(entries):
                if c.state == contract.OWNER:
                    entries[i] = contract.RouteContract(
                        method=c.method, path=c.path, state=c.state, rejections=(),
                        auth_via=c.auth_via, reason=c.reason)
                    return

        bad = contract_inconsistencies(patched_entries(mutate))
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("没恰好声明 404", bad[0])

    def test_control_fake_401_on_an_auth_only_route(self):
        # "补个好看的假码"必须被清单自身规则抓住，而不是等到越权发生。
        def mutate(entries):
            for i, c in enumerate(entries):
                if c.state == contract.AUTH_ONLY:
                    entries[i] = contract.RouteContract(
                        method=c.method, path=c.path, state=c.state, rejections=("401",),
                        auth_via=c.auth_via, reason=c.reason)
                    return

        bad = contract_inconsistencies(patched_entries(mutate))
        self.assertEqual(len(bad), 2, bad)  # AUTH_ONLY 不许有拒绝码 + 不许出现 401
        self.assertTrue(any("401" in line for line in bad), bad)
        self.assertTrue(any("声明了拒绝码" in line for line in bad), bad)

    def test_control_public_route_without_reason(self):
        def mutate(entries):
            for i, c in enumerate(entries):
                if c.state == contract.PUBLIC:
                    entries[i] = contract.RouteContract(
                        method=c.method, path=c.path, state=c.state, rejections=(),
                        auth_via="none", reason="")
                    return

        bad = contract_inconsistencies(patched_entries(mutate))
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("reason", bad[0])

    def test_control_duplicate_contract_key_is_detected(self):
        # dict 会静默覆盖，所以这条只能靠"原始列表里出现两次同一个键"来抓。
        entries = contract.contract_entries() + [contract.contract_entries()[0]]
        bad = contract_inconsistencies(entries)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("写重", bad[0])

    def test_control_owner_route_labelled_as_auth_only(self):
        """档位写错成"只认证"，却留着 404 声明：清单自身规则必须报"档位与拒绝码不匹配"。

        这条盯的是**改清单时的手滑** —— 有人觉得"这条其实不用校验归属"，把 state 改了
        却忘了 404 是归属校验才有的东西。真正危险的"代码把归属摘掉"由依赖图那一侧抓。
        """
        def mutate(entries):
            for i, c in enumerate(entries):
                if c.state == contract.OWNER:
                    entries[i] = contract.RouteContract(
                        method=c.method, path=c.path, state=contract.AUTH_ONLY,
                        rejections=c.rejections, auth_via=c.auth_via, reason=c.reason)
                    return

        bad = contract_inconsistencies(patched_entries(mutate))
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("拒绝码", bad[0])

    def test_control_auth_only_route_labelled_as_owner_but_without_rejection(self):
        def mutate(entries):
            for i, c in enumerate(entries):
                if c.state == contract.AUTH_ONLY:
                    entries[i] = contract.RouteContract(
                        method=c.method, path=c.path, state=contract.OWNER,
                        rejections=(), auth_via=c.auth_via, reason=c.reason)
                    return

        bad = contract_inconsistencies(patched_entries(mutate))
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("没恰好声明 404", bad[0])

    # ---- OpenAPI 产物侧 ----

    def test_control_injection_disabled_returns_p4_baseline(self):
        """拆掉注入 = 回到 P4 之前实测到的形状：13 条操作、零 security、无 scheme。

        这条是整个 P4 的"卡点有没有牙"的直接证据。
        """
        with patch.object(contract, "auth_states_enabled", lambda: False):
            spec = contract.inject_auth_states(raw_spec())
        ops = spec_operations(spec)
        self.assertEqual(len(ops), 13)
        self.assertTrue(all("security" not in op for op in ops.values()))
        self.assertNotIn("securitySchemes", spec.get("components", {}))
        bad = spec_inconsistencies(spec)
        # 实测 19 条 = 1 条缺 scheme + 11 条私有路由缺 security
        #        （6 OWNER + 1 OWNER_PATH + 4 AUTH_ONLY）
        #        + 7 条缺 404 拒绝码声明（只有两档归属路由声明拒绝码，AUTH_ONLY 无 rejections）
        self.assertEqual(len(bad), 19, bad)
        self.assertTrue(any("securitySchemes" in line for line in bad), bad)
        self.assertEqual(len([line for line in bad if "没有 security" in line]), 11, bad)
        self.assertEqual(len([line for line in bad if "缺拒绝码声明" in line]), 7, bad)

    def test_control_one_route_loses_its_security(self):
        spec = guarded_spec()
        key = ("DELETE", "/api/history/{thread_id}")
        spec["paths"]["/api/history/{thread_id}"]["delete"].pop("security")
        bad = spec_inconsistencies(spec)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn(str(key), bad[0])
        self.assertIn("没有 security", bad[0])

    def test_control_scheme_stops_being_a_cookie(self):
        spec = guarded_spec()
        spec["components"]["securitySchemes"][contract.SECURITY_SCHEME_NAME]["in"] = "http"
        bad = spec_inconsistencies(spec)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("cookie", bad[0])

    def test_control_top_level_security_appears(self):
        spec = guarded_spec()
        spec["security"] = contract.security_requirement()
        bad = spec_inconsistencies(spec)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("顶层 security", bad[0])

    def test_control_new_route_not_registered(self):
        spec = guarded_spec()
        spec["paths"]["/api/new_private"] = {"get": {"responses": {"200": {}}}}
        bad = spec_inconsistencies(spec)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("/api/new_private", bad[0])
        self.assertIn("没登记清单", bad[0])

    def test_control_ghost_entry_in_contract(self):
        entries = patched_entries(lambda e: e.append(contract.RouteContract(
            method="GET", path="/api/does/not/exist", state=contract.OWNER,
            rejections=("404",), reason="桩")))
        bad = spec_inconsistencies(guarded_spec(), entries)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("幽灵条目", bad[0])

    def test_control_ghost_entry_also_breaks_injection(self):
        # 双保险：清单里有条目在文档中不存在时，注入当场 KeyError 而不是静默跳过。
        # 显式 patch 开关为开：这条测的是**注入函数遇到幽灵条目必须炸**，与进程环境里
        # `ERP_CONTRACT_AUTH_STATES` 取值无关 —— 之前没 patch，env-off 对照让它因为
        # "开关关着所以提前返回"而红，那是环境的产物不是这条规则的产物。
        with patch.dict(contract.ROUTE_CONTRACT,
                        {("GET", "/api/does/not/exist"): contract.RouteContract(
                            method="GET", path="/api/does/not/exist",
                            state=contract.OWNER, rejections=("404",))}):
            with patch.object(contract, "auth_states_enabled", lambda: True):
                with self.assertRaises(KeyError) as ctx:
                    contract.inject_auth_states(raw_spec())
                self.assertIn("/api/does/not/exist", str(ctx.exception))

    def test_control_owner_route_rejects_with_403_instead_of_404(self):
        # 契约声明 404，而代码改成抛 403：产物侧不会红（声明还在），必须靠 AST 侧红。
        source = chat_module_source().replace(
            'raise HTTPException(status_code=404, detail="会话不存在")',
            'raise HTTPException(status_code=403, detail="会话不存在")', 1)
        self.assertTrue(raises_status_code(chat_module_source(), "chat_stream", 404))
        self.assertFalse(raises_status_code(source, "chat_stream", 404),
                         "把 404 换成 403 之后 AST 侧仍说会抛 404，那条声明就没人核对了")

    # ---- 依赖图侧 ----

    def test_control_owner_route_loses_its_dependency(self):
        by_key = dict(TestDependencyGraphCrossCheck.by_key)
        key = ("DELETE", "/api/history/{thread_id}")
        by_key[key] = fake_route_with()
        bad = dependency_inconsistencies(by_key)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn(str(key), bad[0])
        self.assertIn("require_thread_member", bad[0])

    def test_control_owner_route_downgraded_to_require_identity(self):
        """把 `require_thread_member` 换成 `require_identity`：仍然"有身份依赖"。

        只看"有没有依赖"的写法查不出来，所以这条专门盯降级 —— 它也是本轮唯一
        会在"看起来更安全了"的改动面前失效的那类漂移。
        """
        by_key = dict(TestDependencyGraphCrossCheck.by_key)
        key = ("GET", "/api/chat/{thread_id}/state")
        by_key[key] = fake_route_with("require_identity")
        bad = dependency_inconsistencies(by_key)
        self.assertEqual(len(bad), 2, bad)  # 缺 require_thread_member + 明确的降级描述
        self.assertTrue(any("降级" in line for line in bad), bad)

    def test_control_public_route_gains_a_dependency(self):
        # P5 之前这条用的是 /api/download，那时它是 PUBLIC。现在下载已经是私有档，
        # 判据挪到仍然公开的那条探活路由上 —— 规则本身没变：清单说公开而代码挂了身份，
        # 说明清单过期（或者有人给公开接口加了半个不生效的身份）。
        by_key = dict(TestDependencyGraphCrossCheck.by_key)
        key = ("GET", "/health")
        by_key[key] = fake_route_with("require_identity")
        bad = dependency_inconsistencies(by_key)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("标公开却挂着身份依赖", bad[0])

    def test_control_owner_path_route_loses_its_identity_dependency(self):
        """拆掉读取点的 `require_identity`（P5 反向对照③）：依赖图侧必须红。

        这是 P4 那套三方核对在 P5 的第一次真实回检 —— 它证明 8.2 的交叉校验不是摆设：
        新加一条按身份限根的路由时，只要把依赖摘掉，即使清单仍然写着 owner_path、
        OpenAPI 仍然挂着 security，绿灯套件照样炸。
        """
        by_key = dict(TestDependencyGraphCrossCheck.by_key)
        key = ("GET", "/api/download/{filename}")
        by_key[key] = fake_route_with()
        bad = dependency_inconsistencies(by_key)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn(str(key), bad[0])
        self.assertIn("require_identity", bad[0])

    def test_control_owner_path_downgraded_to_public(self):
        """把下载档位改回 PUBLIC，而代码里仍挂着 `require_identity`：依赖图侧必须红。

        产物侧不报（注入按清单做，清单说公开就不会挂 security，两边"自洽"），
        所以这一类"清单往松改、代码没跟上"的漂移只能靠"标公开却挂着身份依赖"抓 ——
        它也是本轮唯一能抓到"有人把下载重新标成公开"的规则。
        """
        def mutate(entries):
            for i, c in enumerate(entries):
                if c.state == contract.OWNER_PATH:
                    entries[i] = contract.RouteContract(
                        method=c.method, path=c.path, state=contract.PUBLIC,
                        rejections=(), auth_via="none", reason="下载接口")
                    return

        bad = dependency_inconsistencies(TestDependencyGraphCrossCheck.by_key,
                                         patched_entries(mutate))
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("/api/download/{filename}", bad[0])
        self.assertIn("标公开却挂着身份依赖", bad[0])

    def test_control_owner_path_labelled_as_owner(self):
        """把按路径归属写成按会话归属（OWNER）：依赖图里没有 require_thread_member，必须红。

        这一条盯的是"档位往严的方向写"也会出事：契约说这条路由校验会话，
        代码里其实只校验身份，读 `/docs` 的人（和未来的 review）会以为
        下载链接已经绑死了 thread，而那个约束根本不存在。
        """
        def mutate(entries):
            for i, c in enumerate(entries):
                if c.state == contract.OWNER_PATH:
                    entries[i] = contract.RouteContract(
                        method=c.method, path=c.path, state=contract.OWNER,
                        rejections=c.rejections, auth_via=c.auth_via, reason=c.reason)
                    return

        bad = dependency_inconsistencies(TestDependencyGraphCrossCheck.by_key,
                                         patched_entries(mutate))
        # 实测 2 条：缺 require_thread_member，外加那条专门的"降级"描述
        # （代码里确实只有 require_identity）。和 test_control_owner_route_downgraded_to_require_identity
        # 是同一对判据的两个方向，所以红的原因也必须成对出现，只报一条反而说明规则没吃透。
        self.assertEqual(len(bad), 2, bad)
        self.assertTrue(any("require_thread_member" in line for line in bad), bad)
        self.assertTrue(any("降级" in line for line in bad), bad)

    def test_control_owner_path_with_a_thread_id_in_the_path(self):
        """清单规则侧：owner_path 却带 `{thread_id}` —— 该用 OWNER 却用了弱一档的档位。"""
        def mutate(entries):
            for i, c in enumerate(entries):
                if c.state == contract.OWNER_PATH:
                    entries[i] = contract.RouteContract(
                        method=c.method, path="/api/download/{thread_id}/{filename}",
                        state=c.state, rejections=c.rejections,
                        auth_via=c.auth_via, reason=c.reason)
                    return

        bad = contract_inconsistencies(patched_entries(mutate))
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("应当用 owner", bad[0])

    def test_control_stream_route_claimed_as_depends(self):
        """把两条流式路由的 `auth_via` 从 manual 改成 depends：依赖图里没有依赖，必须红。

        这一条抓住的是"清单抄错档位"这类错误 —— 手动认证是真实存在过的形状
        （依赖注入的 cookie 对 StreamingResponse 会被丢掉），写成 depends 就等于
        声称有一个其实不生效的依赖。
        """
        def mutate(entries):
            for i, c in enumerate(entries):
                if c.path == "/api/chat/stream":
                    entries[i] = contract.RouteContract(
                        method=c.method, path=c.path, state=c.state,
                        rejections=c.rejections, auth_via="depends", reason=c.reason)
                    return

        entries = patched_entries(mutate)
        bad = dependency_inconsistencies(TestDependencyGraphCrossCheck.by_key, entries)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("/api/chat/stream", bad[0])

    # ---- 接线侧 ----

    def test_control_scheme_leaks_the_real_cookie_name(self):
        from src.api_view.auth import COOKIE_NAME

        scheme = {contract.SECURITY_SCHEME_NAME: {
            "type": "apiKey", "in": "cookie", "name": COOKIE_NAME, "description": "x"}}
        self.assertIn(COOKIE_NAME, json.dumps(scheme, ensure_ascii=False),
                      "构造的泄露样本本身没带上 cookie 名，这条对照失效")

    def test_control_download_reason_emptied(self):
        """把下载那条的 reason 擦干净：私有路由没写档位说明，清单自身规则必须报。

        按 path 取条目，不按下标取：落盘对照 C8（清单里少一条）会把列表长度变成 12，
        那时 `[12]` 抛的是 IndexError —— 红是红了，指的却是"对照脚本自己越界"，
        而不是"档位说明被擦掉"这条规则。这类假归属要当场消掉。
        """
        def mutate(entries):
            for i, c in enumerate(entries):
                if c.path == "/api/download/{filename}":
                    entries[i] = contract.RouteContract(
                        method=c.method, path=c.path, state=c.state,
                        rejections=c.rejections, auth_via=c.auth_via, reason="")
                    return

        entries = patched_entries(mutate)
        self.assertNotIn("归属", next(e for e in entries
                                     if e.path == "/api/download/{filename}").reason)
        bad = contract_inconsistencies(entries)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("/api/download/{filename}", bad[0])
        self.assertIn("reason", bad[0])


if __name__ == "__main__":
    unittest.main()
