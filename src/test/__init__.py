"""测试包启动前的一次性环境清理（改的是**本进程的副本**，不碰系统环境）。

为什么必须有这一步：本机宿主会往进程环境里注入一个超过 32767 字符的变量（Windows 单变量上限）。
`unittest.mock.patch.dict(os.environ, ...)` 复原时走的是 `os.environ.clear()` +
`update(原件)`；`update` 撞到那个超长变量会抛

    ValueError: the environment variable is longer than 32767 characters

而此时 `os.environ` **已经被 clear 过了** —— PATH 一起没了。后果不是那一条用例红，
而是下游所有依赖 PATH 的用例连锁假红（`shutil.which("sh")` 返回 None，
`[None, "-c", cmd]` 直接进 subprocess 抛 `TypeError`）。
实测过一次：一条环境复原失败，带崩了另一个模块里 4 条互相无关的真 shell 用例。

清理放在包的 `__init__` 里，是为了保证它发生在**任何**测试模块 import 之前，
而不是某个模块先跑完、另一个模块才被动受害。
"""
from __future__ import annotations

import os
import sys
from typing import Iterable, MutableMapping

#: Windows 上单个环境变量的字符上限（`SetEnvironmentVariable` 的硬限制）。
#: 值为这个长度本身是合法的，**超过**才不合法 —— 所以判据是 `>` 不是 `>=`。
ENV_VALUE_LIMIT = 32767

#: 本次进程启动时被剔除的变量名（供排查用，不要拿它当业务数据）。
STRIPPED_ENV_NAMES: list[str] = []


def strip_oversized_env(
    environ: MutableMapping[str, str] | None = None,
    limit: int = ENV_VALUE_LIMIT,
) -> list[str]:
    """剔除值超过 `limit` 的环境变量，返回被剔除的名字。

    只按**长度**判断，不看名字：这不是白名单，是"操作系统根本传不下去"的物理约束。
    长度按字符计（与 `os.environ` 的存储口径一致），不按 UTF-8 字节。

    先收集再删除，不在遍历中修改映射 —— `os.environ` 的迭代器在删除时会失效。
    """
    target = os.environ if environ is None else environ
    doomed: list[str] = []
    for name, value in list(target.items()):
        try:
            too_long = len(value) > limit
        except TypeError:  # 不是字符串（理论上不该出现）—— 留着也会在别处炸，先记下
            doomed.append(name)
            continue
        if too_long:
            doomed.append(name)

    for name in doomed:
        target.pop(name, None)
    return doomed


def _install(environ: MutableMapping[str, str] | None = None) -> Iterable[str]:
    names = strip_oversized_env(environ)
    if names:
        # 不静默：被剔掉的变量本来就不可能传给子进程，但"悄悄改了环境"这件事
        # 必须留一行证据，否则下次有人怀疑"为什么这个变量读不到"会查很久。
        print(
            f"[test-bootstrap] 剔除 {len(names)} 个超过 {ENV_VALUE_LIMIT} 字符的环境变量"
            f"（本进程副本，不影响系统）：{', '.join(names)}",
            file=sys.stderr,
        )
    return names


STRIPPED_ENV_NAMES.extend(_install())
