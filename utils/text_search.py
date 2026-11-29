"""大小写不敏感的关键词查找（CLI 与 Web 共用同一口径）。

Web 会话搜索与 CLI `sessions --query` 曾各用一套实现：CLI 直接
``needle in content.lower()``，遇土耳其语 ``İ`` 这样小写后长度变化的字符
会漏掉整条会话；Web 的 ``_ci_find`` 在长度变化时回退到 ``re.IGNORECASE``
在原文定位。这里把 Web 实现抽成共享模块，两个入口保持一致。
"""
from __future__ import annotations

import re


def ci_find(haystack: str, needle: str) -> int:
    """大小写不敏感查找，返回**原文**下标；未命中返回 -1。

    ``lower()`` 可能改变字符串长度（如土耳其语 ``İ`` 小写后是两个码点），
    用 lower 串里的下标去切原文会让窗口整体错位；长度变化时改用正则
    在原文上定位（re.IGNORECASE 返回的就是原文下标）。

    无大小写区分的关键字（中文 / 数字 / 符号）忽略大小写等价于精确查找：
    直接走 C 层 ``str.find``，不再对每条未命中的消息做 re.escape+re.search
    （会话搜索逐条扫描时这是主要开销）。
    """
    if not needle:
        return -1
    if needle == needle.lower() == needle.upper():
        return haystack.find(needle)
    lowered = haystack.lower()
    index = lowered.find(needle.lower())
    if index >= 0 and len(lowered) == len(haystack):
        return index
    match = re.search(re.escape(needle), haystack, re.IGNORECASE)
    return match.start() if match else -1


# 空白折叠的分块大小（测试会临时调小以覆盖块边界）：只在空白边界切块，
# token 不会被切开，输出与整条 split-join 逐字符一致
_WHITESPACE_CHUNK = 1 << 20
# 分块边界查找：``\s`` 与 ``str.isspace`` 全码点等价（含 \x1c-\x1f / \x85 /
# 全角空格），但 Python 逐字符扫描多 MB 的无空白消息要数百毫秒，正则的
# C 层搜索快一个数量级以上；查找区间不重叠，总体仍是 O(n)
_WHITESPACE_RE = re.compile(r"\s")


def collapsed_whitespace(text: str) -> str:
    """与 ``" ".join(text.split())`` 逐字符等价，按空白边界分块限制峰值内存。

    导入允许 50MB 级单条消息：整条 ``split()`` 会为每个 token 各建一个
    str（45M 字符单条消息实测峰值多出约 800MB）。会话搜索的多词查询回退
    与 CLI 摘要共用本实现，避免 Web / CLI 两条路径口径分叉。
    """
    n = len(text)
    if n <= _WHITESPACE_CHUNK:
        return " ".join(text.split())
    pieces: list[str] = []
    start = 0
    while start < n:
        end = min(start + _WHITESPACE_CHUNK, n)
        # 块边界右移到空白之后：token 不会被切成两半
        match = _WHITESPACE_RE.search(text, end)
        end = n if match is None else match.start()
        tokens = text[start:end].split()
        if tokens:
            pieces.append(" ".join(tokens))
        start = end
    return " ".join(pieces)
