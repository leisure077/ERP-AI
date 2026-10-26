# 本地开发与启动

> 面向"把这个仓库跑起来"的场景。业务设计与架构见根目录 README，
> 引用溯源见 `docs/CITATION.md`。

## 环境

| 项 | 要求 |
|---|---|
| Python | 3.12（依赖装在系统解释器里；managed 3.13 没有项目依赖） |
| Node | 18+（本项目实测 22.x） |
| MongoDB | 需要，用于 LangGraph checkpoint 与三层记忆的 Store |
| Docker | 可选。只有图表生成、文档导出、Skill 安装等沙箱能力需要 |
| DeepSeek Key | 对话与评测需要；纯查询/只读页面开发可以不要 |

```bash
pip install -r requirements.txt
cd frontend && npm install && cd ..
cp .env.example .env        # 至少填 DEEPSEEK_API_KEY
```

## 填入 API Key

`.env` 放在项目根目录（`src/agent/env_utils.py` 在 import 时加载它），
已被 `.gitignore` 忽略，不会进版本库。

```bash
cp .env.example .env
# 然后编辑 .env，把这一行补上
DEEPSEEK_API_KEY=sk-xxxxxxxxxxxxxxxx
```

要点：

- **不要加引号、不要留行尾空格**。`DEEPSEEK_API_KEY="sk-..."` 会把引号当成值的一部分。
- **进程启动时才读**。改完要重启 MCP Server 与后端才生效。
- **`override=True`**：`.env` 里的值会覆盖同名的 shell 环境变量。
  所以如果你习惯 `export DEEPSEEK_API_KEY=...`，就别在 `.env` 里留一个空的
  `DEEPSEEK_API_KEY=`——空值同样会覆盖，看起来像"Key 明明设了却不生效"。
- `TYPESAFE_API_KEY` 只有把 `REVIEW_ROUTER_PROVIDER` 改成 `jev` 时才需要，
  默认走 DeepSeek，留空即可。

验证：

```bash
python -m evals.preflight        # 「模型 Key」一行应为 ✓
```

或直接看配置是否读到：

```bash
python -c "from src.agent.config import LLM_API_KEY; print(bool(LLM_API_KEY))"
```

Key 从 DeepSeek 开放平台申请。不要把 Key 贴到 issue、聊天记录或提交信息里；
一旦怀疑泄漏，去平台重置，而不是只删掉本地文件。


## 启动顺序

MCP Server 必须先于后端 —— Agent 初始化时要连它加载工具，顺序反了会拿不到工具集。

```bash
python -m src.mcp_server.server_main      # 127.0.0.1:9000
python -m src.api_view.web_main           # 127.0.0.1:8000
cd frontend && npm run dev                # 127.0.0.1:3000
```

两个后端进程都只绑 IPv4 回环。`/api/history`、`/api/citations`、`/api/chat` 已有服务端签发的
session cookie（零登录：没有 cookie 时后端自动领一个身份，不需要登录页），
`/api/download/{filename}` 从 P5 起按身份限根（只能取自己 `data/downloads/{user_id}/` 里的文件，
别人的文件名在你的根里不存在 → 与"文件不存在"共用 404），但 MCP 网关仍无鉴权。
想从另一台机器打开页面，光改前端不够 —— 见「已知环境问题」第 5、6 条。

身份这件事对本地开发有一个直接影响：**清 cookie 就等于换了一个人**，之前那些会话不会出现在
列表里（它们仍属于旧身份，只有旧身份能看到）。调试时想"重置用户"就清 cookie，
想找回旧会话就换回原浏览器；库里 `auth_sessions` 只存 token 的 SHA-256，删那一行即撤销登录态。

P2.5 之后这条更硬了：**没有任何自动采纳**。鉴权改造之前的占位数据（`default_user` / `user-001` /
缺 owner）会在启动时一次性迁进 `local_archive` 归档桶，只有在一个**空侧栏**上点
「认领为本机历史」这个按钮才会转账，而且 transfer 是 once-per-doc、点第二次就是 0。
所以真出事故（浏览器配置丢了、`auth_sessions` 被清）时不要再指望页面自己恢复，
手工改库的那条 `mongosh updateMany` 在 `docs/AUTH_DESIGN.md` 6.2。

前端这一行**必须带 `-H 127.0.0.1`**（`npm run dev` / `npm run dev:webpack` 已经把它写进脚本，
所以照本文件敲就行）。`next dev` 不带 `-H` 时监听 `0.0.0.0:3000`，而 `next.config.ts` 把
`/api/*` rewrite 到 `127.0.0.1:8000` —— 于是同网段的设备不用凭证就能打到后端，
后端还会顺手给它签一个身份（零登录的既定取舍）。这条链路有专门两条测试钉住：
`test_bind_loopback.TestFrontendDevBind` 检查脚本里的 `-H`，并扫 README / 本文档，
只要出现不带 `-H` 的 `next dev` 就变红。

前端若启动失败，见下面「已知环境问题」第 2 条。

## 沙箱命令超时

`CustomOpenSandbox.execute(command, timeout=...)` 的 `timeout` **从 P6 收口第四项起真的生效**
（设计见 `docs/AUTH_DESIGN.md` 10.11）。三条口径，改沙箱相关代码前先看：

| 项 | 值 / 行为 | 说明 |
|---|---|---|
| 实例默认值 | `DEFAULT_EXECUTE_TIMEOUT`（**120s**） | 构造参数 `CustomOpenSandbox(timeout=...)` 可覆盖；`execute(timeout=None)` 用它 |
| 落地方式 | 容器内 `timeout -k 5 <秒数> bash -c "…"` | 到点 SIGTERM，5 秒不退补 SIGKILL；**进程真的死**，不是宿主放弃等待 |
| 显式传值 | 安装类命令必须传 | `sandbox_setup.py` 里 pip 是 `RUNTIME_PIP_INSTALL_TIMEOUT_SECONDS`=**180**，go/node 120，java/rust 180 |

**这些数字是量出来的，不是拍的**（2026-10-26，真容器 Python 3.11.17 / pip 24.0）：

| 场景 | 实测 | 说明 |
|---|---|---|
| `pip install matplotlib pandas numpy` 冷装（空 `--target`） | **81.4s** | 真下载，装完 263 MB，三个包 import 通过 |
| 同一 target 再跑一次（"热装"） | **74.4s** | `--no-cache-dir` 下依然要解析依赖，并不便宜——别以为第二次会秒回 |
| `sleep 4321 & wait` + `timeout=1` | 1.06s，`exit=124` | `/proc` 扫残留 **0** 个 → 进程真的被杀 |
| `trap '' TERM; sleep 60` + `timeout=2` | **7.09s**，`exit=137` | 2s 到点 + 5s 宽限补 SIGKILL，宽限参数确实生效 |

> 量残留进程**不要用 `ps` / `pgrep`**：本项目的沙箱镜像里这两个都没有，命令不存在时
> shell 也返回空输出，看起来就像"残留 0 个"。用 `/proc/<pid>/comm` + `/proc/<pid>/cmdline` 扫。

会发生什么：

- **成功**：行为与以前完全一致，只多了一层很薄的包装。
- **超时**：`exit_code` 是 `124`（到点 SIGTERM）或 `137`（补刀 / 被 OOM 杀），
  返回值末尾附 `[已超时]` 段，`sandbox_logger` 打一条 WARNING（带秒数、退出码、命令前 200 字符）。
- **判定条件**：退出码 ∈ {124,137} **且** 墙上时钟到点，两个都满足才算。
  所以命令自己写 `timeout 1 sleep 3` 返回 124 不会被误报成本次超时。

**改预算改哪里**：单个调用传 `execute(..., timeout=N)`；bootstrap 这类"整类命令都要更久"的，
在 `sandbox_setup.py` 里加常量并显式传（**不要靠不传**——不传就是 120s，而且以后默认值一改就跟着漂）。
调之前先量：pip 那条带 `--no-cache-dir`，冷装 81s、重跑 74s，都不是本地装的量级。

## 测试

```bash
# Windows 控制台是 GBK，不加会因打印 emoji 抛 UnicodeEncodeError
export PYTHONIOENCODING=utf-8

python -m unittest src.test.test_adapters               # 33  防腐层与工具契约
python -m unittest src.test.test_erpnext_ids            # 8   ERPNext id 跨进程稳定性
python -m unittest src.test.test_business_rules         # 21  业务规则引擎
python -m unittest src.test.test_patrol                 # 17  主动巡检口径
python -m unittest src.test.test_business_eval          # 16  评测样本与判定器
python -m unittest src.test.test_citations              # 29  引用策略与打标
python -m unittest src.test.test_citation_render        # 17  引用编号与持久化
python -m unittest src.test.test_citation_resolver      # 18  引用详情解析
python -m unittest src.test.test_review_routing_dataset # 12  路由数据集冻结性
python -m unittest src.test.test_hybrid_review          # 15  混合审查路由
python -m unittest src.test.test_resume_contract        # 3   前后端请求体契约
python -m unittest src.test.test_bind_loopback          # 8   监听地址（后端/MCP/前端 dev server）与裸 localhost
python -m unittest src.test.test_download_traversal     # 11  下载路径穿越（单段净化 + resolve 后归属）与 CORS 来源
python -m unittest src.test.test_thread_ownership       # 19  归属原子认领与删除级联
python -m unittest src.test.test_identity_http          # 20  cookie 身份 + 越权 404（HTTP 层）
python -m unittest src.test.test_identity_allocation    # 28  身份分配收口：无自动抢占 + 本机归档认领 + 过期会话清理
python -m unittest src.test.test_stream_error_contract   # 5   SSE 带内 error 事件 + done 的顺序
python -m unittest src.test.test_sandbox_ownership       # 25  沙箱归属 + 宿主回退根（随身份下沉）+ shell 引号 + tar 流读取
python -m unittest src.test.test_download_ownership      # 36  下载根在源码树外 + per-user 目录即归属 + 读写同根（含 6 条进程内反向对照）
python -m unittest src.test.test_ssrf_net_guard          # 38  出站唯一出口：逐跳校验/预算/类型白名单
python -m unittest src.test.test_archive_defense         # 28  zip-slip、三层归档预算、字节签名、回拷落点
python -m unittest src.test.test_skill_command_quoting   # 22  sandbox.execute 插值守卫（AST+语义+真 shell+真容器）
python -m unittest src.test.test_openapi_contract        # 53  OpenAPI 契约守卫：清单↔产物↔依赖图/AST（正向 29 + 反向对照 24）
python -m unittest src.test.test_container_skill_surface  # 12  容器侧技能面：AST 原语清单↔显式清单双向核对 + 指令面 + 同步集合 + 审批档位
python -m unittest src.test.test_sandbox_hardening        # 12  沙箱加固：seccomp 传**内容**、档案前置校验、取消静默降级
python -m unittest src.test.test_sandbox_bootstrap        # 5   运行时 bootstrap：安装类命令必须显式给预算 + 失败必须留痕
python -m unittest src.test.test_module_syntax            # 3   冒烟：仓库每个 .py 都要能编译（含没被 import 的）
python -m unittest src.test.test_sandbox_upload_transport # 17  上传走 exec 分块 base64（put_archive 必炸）+ 无 LocalShell 后门
python -m unittest src.test.test_interrupt_payload        # 7   审批中断：__interrupt__ 键名 + action_requests 摊平

# P4 交付时另有两份**一次性取证脚本**，写在 gitignored 的 `.tmp/` 里、**不在仓库中**：
#   .tmp/zz_p4_on_disk_control.py  改真文件 → 跑守卫子进程 → finally 按字节还原（9 轮，红 1–11 条）
#   .tmp/zz_p4_live_openapi.py     用 TestClient 实拿 /openapi.json，验证的是出口而不是函数返回值
# P5 的落盘对照同理：.tmp/zz_p5_reverse_controls.py（7 轮，改真实源码 → 跑 unittest 子进程 →
#   sha256 逐字节还原；跑前预检 `# CONTROL` 残留）。各轮的红项数与归属见 docs/AUTH_DESIGN.md 9.7.2。
# P6 也同理：.tmp/zz_p6_reverse_controls.py（13 轮，同上口径；红项数按 unittest 的 subTest 级统计）
#   + .tmp/zz_p6_hardened_probe.py（走产线代码路径的真容器复验 23 项）
#   + .tmp/zz_p6_seccomp_bisect.py / zz_p6_seccomp_patched.py（seccomp 档案二分）。数字见 10.8。
# 要复现就按 docs/AUTH_DESIGN.md 8.4 / 9.7.2 的表自己搭一份；仓库里的进程内对照已经常驻全量。

# 记忆层是 pytest 风格，unittest 发现不到，必须按模块运行
python -m src.test.test_memory_layer                    # 34
```

发现式全量**用例数 664 项**（2026-10-26 晚）。`Ran` 的数字取决于环境，
**报的时候要连前提一起说**：

| 环境 | 输出 | 差在哪 |
|---|---|---|
| Docker 在跑 **且**有运行中的 `erp-sandbox*` 容器（今晚实测） | `Ran 664 tests … OK` | 用例数 = `Ran`，0 skip |
| 只起 Docker、容器是 `Exited`（今天上午就是这样） | `Ran 660 tests … OK (skipped=1)` | `TestRealContainerE2E` 的 4 条真容器对照被类级 `setUpClass` 一次 `skipTest` 折成 1 条，**不进 `Ran`** |
| Docker 没跑 | 同上，660 + 1 skip | 同上 |

注意第二个前提是"**容器**在跑"，不是"**Docker** 在跑"：守护进程起着、容器全是 `Exited` 时，
那 4 条依旧被折叠（今天上午实测），别把这种状态当成失败。

`664 = 640（上午）+ 17（test_sandbox_upload_transport）+ 7（test_interrupt_payload）`；
而 10-25 的 632 = 590 + 32 + 10，完整链条见 `docs/AUTH_DESIGN.md` 10.12.4。

含 P3 新增 88 项、P4 新增 48 项、P5 新增 43 项、P6 新增 24 项、P6 收口第三项 `test_sandbox_read_truncation` 新增 11 项、P6 收口第四项 `test_sandbox_execute_timeout` 新增 32 项、测试环境清理 `test_env_sanitizer` 新增 10 项、bootstrap 预算与失败留痕 `test_sandbox_bootstrap` 新增 5 项、全仓语法冒烟 `test_module_syntax` 新增 3 项、上传通道与 LocalShell 后门 `test_sandbox_upload_transport` 新增 17 项、审批中断键名 `test_interrupt_payload` 新增 7 项，
另有记忆层 34 项：

```bash
python -m unittest discover -s src/test -t .
```

上面按文件列出的条数只是入口指引，已经落后于实际（例如 `test_adapters` 现为 37 项），
而且没有列全所有测试文件 —— 以全量运行结果为准。前端没有测试框架，验证方式：

```bash
cd frontend
npx tsc --noEmit
npx next build
npm run check:citations       # 17  引用归一化（编译纯 TS 模块后在 node 里跑）
npm run check:stream-error    # 21  SSE 解析 + useChat 的 error 分支接线
npm run check:history         # 45  历史刷新只在流结束时发生 + 归档认领接线
```

三个 check 脚本都是"编译真实源码再喂真实输入"，不是复制一份逻辑：
`check-stream-error.mjs` 把后端那串字节直接交给 `sse-parser.ts`，再对 `useChat.ts` 的
switch 结构做接线断言（缺 `case "error"`、或闸门写在 `setPhase("done")` 之后都会红）。
`check-history.mjs` 同口径：先真跑 `historyPolicy.ts` 的状态机（50 帧空闲必须 0 次刷新、
退避表逐格比对），再读 `page.tsx` / `useHistory.ts` 源码断言"回写在早退之前、依赖里没有
整个 history 对象、失败之外的路径不排重试"，最后核对后端 `/history/archive` 只回数不给内容、
认领是 POST、且 `ADOPTED_LEGACY` 这个符号确实从代码里消失了。

## 评测

```bash
python -m evals.preflight            # 离线自检，不需要 Key
python -m evals.preflight --require-key   # Key 缺失时退出码 2，给 CI 用

# 正式跑分（需要 DEEPSEEK_API_KEY，会产生费用）
python -m evals.business.run --out evals/business/results/test-v2
python -m evals.business.run --expiry --out evals/business/results/expiry-v1
python -m evals.review_routing.run --dataset v2 --output evals/review_routing/results/paired-v2
```

`results/` 目录下的历史数字属于改造前领域，不可用于描述当前代码。

## 前端引用夹具

核对引用渲染与详情抽屉，不必消耗 API 额度：

```bash
cd frontend
NEXT_PUBLIC_CITATION_FIXTURE=1 npx next dev --webpack -H 127.0.0.1
# 打开 http://localhost:3000/?fixture=citation
```

夹具仅在 `NODE_ENV !== production` 且该环境变量为 `1` 时生效。
逐项核对清单见 `docs/CHECKLIST-citation-frontend.md`。

## 已知环境问题

1. **Windows 控制台编码**：未设 `PYTHONIOENCODING=utf-8` 时，日志里的 emoji 会让
   `UnicodeEncodeError` 直接把进程打挂。这不是代码问题，测试与 CLI 都加这个前缀。

2. **`npm run dev` 可能 500**：Turbopack 报
   `Failed to write app endpoint /page`，根因是 PostCSS 子进程
   `node exited ... 0xc0000142`。与业务代码无关，改用 webpack：
   ```bash
   npx next dev --webpack -H 127.0.0.1
   ```
   `npx next build` 与 `npx tsc --noEmit` 不受影响。

3. **端口占用**：`listen EADDRINUSE` 说明上一次的 dev server 没退干净。
   Windows 上先 `netstat -ano | grep :3100` 找 PID，再结束进程。

4. **`test_memory_layer` 用 unittest 跑不到**：它是 pytest 风格，
   需 `python -m src.test.test_memory_layer`。

5. **MCP 端口**：默认 9000，被占用时改 `MCP_SERVER_URL` 与 `server_config.py` 两侧，
   只改一处会导致后端连不上工具服务器。

6. **监听地址与裸 localhost**：`MCP_HOST` 和 uvicorn 的 host 默认都是 `127.0.0.1`，
   所以客户端 URL 也必须写数字回环。`localhost` 在本机可能被解析成 `::1`，而服务只
   监听 IPv4，表现是 agent 连不上 MCP 或前端 `/api` 全部 502，后端一条日志都没有。
   注意 `.env` 会覆盖代码默认值 —— 改默认值时记得同步本机 `.env`。
   绑回环只是收窄攻击面，**不等于鉴权**：本机任意进程仍可直连 9000 调写操作工具，
   而且审批（HITL）在 agent 中间件层，绕过 agent 就绕过了审批。需要跨机访问时先补
   鉴权，不要图省事设成 `0.0.0.0`。

7. **下载根与本地回退根（`ERP_DOWNLOAD_DIR` / `ERP_LOCAL_FALLBACK_DIR`）**：下载根默认是
   `data/downloads`（**在源码树外**，已进 `.gitignore`；P5 之前的根是 `src/download`）。
   真正被读写的永远是它的**按身份分段**的子目录 `data/downloads/{user_id}/` —— 三个写入点
   （`document_generator` 的宿主分支、`download_sandbox_file` 的两条分支）与 `/api/download`
   都只认当前 cookie 身份那一个目录，所以"目录即归属"：别人的文件名在你的根里不存在，
   与"文件不存在"共用 404，URL 里也不带身份 id。
   `ERP_LOCAL_FALLBACK_DIR`（沙箱不可用时 `download_sandbox_file` 的读取根）**默认跟着身份下沉**，
   运维显式设置时才按设置的目录原样用（不再拼 `{user_id}`）。
   确实需要从别处取文件时由**运维显式设这个变量**，不要指望模型传绝对路径 ——
   越出该根、`..`、以及指向根外的符号链接都会被拒并返回"文件下载失败"。
   注意两处换根的限制：`user_download_root()` 是**调用时**读 `ERP_DOWNLOAD_DIR`，但
   `web_main` 里那个按值 import 的 `DOWNLOAD_DIR` 不受 patch 影响（写测试时的坑，见
   `docs/AUTH_DESIGN.md` 9.7.3 第 4 条）；另外身份段本身也要过单段净化，含 `/`、`\`、`..`
   的 id 会直接被拒（返回 `None`），调用方必须当"拒绝"处理，不许回退到整根。

8. **沙箱加固（没有降级开关）**：`create_secure_sandbox()` 建的容器
   默认带只读根 + `cap_drop=ALL` + seccomp 白名单（`src/agent/backends/seccomp.json`）+ 三个 tmpfs
   + 内存/CPU/pids 上限。**P6 之前这些一条都没落地**：seccomp 被当成文件路径传给 Docker，`start`
   返回 500，旧代码静默回退成无防护容器（实测见 `docs/AUTH_DESIGN.md` 10.1.6）。现在两件事都改了：
   `security_opt` 传**档案内容**，档案缺失/非法 JSON/缺 `defaultAction` 会在**调 Docker 之前**抛
   `SandboxHardeningError`；建容器失败也**不再静默降级**，而是把原始 Docker 报错带进异常抛出。
   **曾经的 `SANDBOX_ALLOW_BASIC_FALLBACK` 环境变量已整体删除**（连读它的 helper 和 except 里那台
   basic 容器一起，见 `docs/AUTH_DESIGN.md` 10.9）：安全沙箱不该留一个"拨上去之后全机容器都无防护、
   而调用方仍拿到'沙箱已就绪'"的全局后门。确实需要防护更弱的容器（例如排查 seccomp 白名单撞车），
   唯一路径是在**调用点显式构造** `SandboxConfig(use_seccomp=False / read_only=False /
   drop_all_caps=False)` —— 它写在代码里，可检索、可评审；这条决定有结构性用例盯着
   （`create_secure_sandbox` 只有一处 `containers.run`、函数体不读 `os.environ`）。
   另注意两点：仓库里那份档案必须含 `arch_prctl` 与 `ioctl`，缺任何一个 glibc 进程
   都会 `Cannot allocate TLS block` 而起不来（10.8.3 第 4 条）；`/skills` 是 tmpfs，容器重启即空，
   技能靠 `SkillsSyncMiddleware` 每次重铺，不要期望它持久。
