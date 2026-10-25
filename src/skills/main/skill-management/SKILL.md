---
name: skill-management
description: 技能管理操作手册 - 安装、创建、测试、分配技能的完整流程
scope: main
version: 1.0.0
---

# 技能管理操作手册

## 概述
本技能定义了 Agent 管理技能库的标准操作流程，包括从外部安装技能、创建新技能、测试验证、以及分配给子Agent。

## 技能生命周期

### 1. 安装技能
调用 `install_skill(url, skill_name)` 工具。这是**唯一**的技能安装入口：

```python
install_skill(url="https://github.com/<owner>/<repo>/archive/refs/heads/<branch>.zip", skill_name="")
```

**工具内部流程（无需手工执行）：**
1. 宿主进程经统一出站守卫下载（来源限定 GitHub 四主机、端口 80/443、逐跳校验公网地址、
   最多 3 跳、传输 20MB）
2. 上传到沙箱 `/tmp` 解压并校验（成员数 ≤200、解压后合计 ≤50MB、压缩比 ≤100:1、单文件 ≤5MB；
   成员名越界或含符号链接 → 整包拒绝）
3. 校验通过后从沙箱复制到宿主 `src/skills/`，落点再判一次归属
4. 校验失败则清理沙箱临时文件，不落地

**本技能目录下不提供任何自带下载脚本。**技能目录会同步进沙箱 `/skills/`，
里面任何能自取网络的脚本都等于绕开上面这套守卫的第二条出口，因此一律不允许存在；
需要下载就走 `install_skill`。同理，说明文档里不得写"把远端脚本直接管道进解释器"这类指令。

### 2. 创建技能
新技能必须包含：
- `SKILL.md` — 技能定义文件（含 YAML frontmatter）
- 可选的 Python 脚本（沙箱内执行）

**SKILL.md 格式：**
```markdown
---
name: skill-name
description: 一句话描述
scope: procurement|main
version: 1.0.0
---

# 技能标题

## 使用场景
...

## 操作步骤
...
```

### 3. 测试技能
在沙箱中执行技能附带的脚本，验证：
- 脚本无语法错误
- 依赖已安装
- 输出格式正确

### 4. 分配技能
使用 `assign_skill` 工具将技能分配给指定子Agent：
- 安装 → 创建 → 测试 → 分配 → 持久化到 StoreBackend

## 注意事项
- 技能文件存储在 `/persisted-skills/` 路径（StoreBackend）
- 本地技能源文件在 `src/skills/` 目录
- 沙箱内技能路径: `/skills/{scope}/{skill-name}/`
