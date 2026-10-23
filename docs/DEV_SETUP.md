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
python -m src.mcp_server.server_main      # :9000
python -m src.api_view.web_main           # :8000
cd frontend && npm run dev                # :3000
```

前端若启动失败，见下面「已知环境问题」第 2 条。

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

# 记忆层是 pytest 风格，unittest 发现不到，必须按模块运行
python -m src.test.test_memory_layer                    # 34
```

共 **220 项**。前端没有测试框架，验证方式：

```bash
cd frontend
npx tsc --noEmit
npx next build
```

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
NEXT_PUBLIC_CITATION_FIXTURE=1 npx next dev --webpack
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
   npx next dev --webpack
   ```
   `npx next build` 与 `npx tsc --noEmit` 不受影响。

3. **端口占用**：`listen EADDRINUSE` 说明上一次的 dev server 没退干净。
   Windows 上先 `netstat -ano | grep :3100` 找 PID，再结束进程。

4. **`test_memory_layer` 用 unittest 跑不到**：它是 pytest 风格，
   需 `python -m src.test.test_memory_layer`。

5. **MCP 端口**：默认 9000，被占用时改 `MCP_SERVER_URL` 与 `server_config.py` 两侧，
   只改一处会导致后端连不上工具服务器。
