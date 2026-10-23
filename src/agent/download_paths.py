"""
下载目录与文件名的安全边界。

为什么单独一个模块：下载文件有三个写入点（`document_generator`、
`download_sandbox_file` 的两条分支）和一个读取点（`/api/download/{filename}`），
它们都拼过同一个 `src/download` 根。净化规则只要有任何一处漏掉，那一处就是洞。
所以把"根目录"和"文件名能不能落在这个根里"收进唯一一处，其他地方只能调它。

规则是**两条并存的双保险**，缺一不可：

1. 形态检查 `Path(filename).name == filename`：一次性挡掉 `..`、`/`、`\\`、
   绝对路径以及各种编码变体（`%2f`、`%5c` 到这一层已经是真字符）。
2. 解析后归属检查 `resolve().is_relative_to(root)`：挡符号链接，以及未来有人
   改第 1 条时留下的残余形态。

单靠第 1 条不够，这不是假设：实测过 Starlette 的路径参数 `[^/]+` 会放
`%5c`（反斜杠）通过，而 Windows 把反斜杠当分隔符 —— 只按 `/` 想当然的净化
在 Windows 上是漏的。单靠第 2 条也不够，因为 resolve 之后的比较对
`a/../b` 这类形态可能恰好落在根内。
"""
from __future__ import annotations

from pathlib import Path

# 与既有行为保持一致：三个写入点和读取点用的是同一个根。
DOWNLOAD_DIR = Path(__file__).resolve().parent.parent / "download"


def safe_child(filename: str, root: Path = DOWNLOAD_DIR) -> Path | None:
    """把用户/模型给的 filename 映射到 root 内的一个路径。

    返回 None 表示这个文件名不允许落在下载根里（调用方应返回错误，
    不要回退成"就用原路径"）。
    """
    if not filename:
        return None

    # 第 1 条：只接受一个纯文件名，不接受任何分隔符或绝对路径形态。
    candidate = Path(filename)
    if candidate.is_absolute() or candidate.name != filename:
        return None

    root_resolved = root.resolve()
    target = (root_resolved / filename).resolve()

    # 第 2 条：解析后必须仍在根内（顺带挡掉指向根外的符号链接）。
    if not target.is_relative_to(root_resolved):
        return None

    return target


def is_safe_download_name(filename: str) -> bool:
    return safe_child(filename) is not None
