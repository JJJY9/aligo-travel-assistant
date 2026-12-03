"""大小写不敏感的关键词查找（CLI 与 Web 共用同一口径）。

Web 会话搜索与 CLI `sessions --query` 曾各用一套实现：CLI 直接
``needle in content.lower()``，遇土耳其语 ``İ`` 这样小写后长度变化的字符
会漏掉整条会话；Web 的 ``_ci_find`` 在长度变化时回退到 ``re.IGNORECASE``
在原文定位。这里把 Web 实现抽成共享模块，两个入口保持一致。
"""
from __future__ import annotations

import bisect
import re
import unicodedata

from utils.invisible_text import strip_invisible_format


def ci_find(haystack: str, needle: str) -> int:
    """大小写不敏感查找，返回**原文**下标；未命中返回 -1。

    ``lower()`` 可能改变字符串长度（如土耳其语 ``İ`` 小写后是两个码点），
    用 lower 串里的下标去切原文会让窗口整体错位；改用 ``casefold``
    （覆盖 ß→ss、连字等多字符折叠）并按逐字符折叠宽度映射回原文下标。
    仍有未覆盖的边界（正则语义差异）时退回 ``re.IGNORECASE``。

    无大小写区分的关键字（中文 / 数字 / 符号）忽略大小写等价于精确查找：
    直接走 C 层 ``str.find``，不再对每条未命中的消息做 re.escape+re.search
    （会话搜索逐条扫描时这是主要开销）。
    """
    if not needle:
        return -1
    if needle == needle.lower() == needle.upper():
        return haystack.find(needle)
    folded_haystack = haystack.casefold()
    folded_needle = needle.casefold()
    index = folded_haystack.find(folded_needle) if folded_needle else -1
    if index >= 0:
        if len(folded_haystack) == len(haystack):
            return index
        # casefold 逐字符展开（ß→ss、İ→i+组合点），宽度和不变；命中的折叠
        # 下标落在哪个原字符的展开区间内就返回该字符的原文下标。
        return _folded_index_to_original(haystack, index)
    if len(haystack) > _NFKC_HAYSTACK_LIMIT:
        # re.IGNORECASE 兜底要逐起点做大小写折叠比较：45MB 单条消息是数十秒
        # 级开销。超长消息放弃这一兜底（İ/ı 等正则专属折叠属有界退化），
        # 与会话搜索对 >2MB 消息的其它兜底同一口径。
        return -1
    match = re.search(re.escape(needle), haystack, re.IGNORECASE)
    return match.start() if match else -1


def _folded_index_to_original(haystack: str, index: int) -> int:
    """把 casefold 串上的下标映射回原文下标。

    只有会展开的字符（ß/İ/连字等）需要偏移；用 C 层正则一次定位全部展开
    字符，避免对每个命中下标都从串首逐字符 ``casefold()``（含一个 ß 的
    2MB 消息每次命中约 180ms）。
    """
    expanding = [char for char in set(haystack) if len(char.casefold()) != 1]
    if not expanding:
        return index
    pattern = re.compile("|".join(re.escape(char) for char in expanding))
    extra = 0
    for match in pattern.finditer(haystack):
        start = match.start()
        width = len(match.group().casefold())
        if index < start + extra:
            return index - extra
        if index < start + extra + width:
            return start
        extra += width - 1
    return index - extra


def ci_contains(haystack: str, needle: str) -> bool:
    """只判存在性的大小写不敏感查找（与 ``ci_find(...) >= 0`` 等价）。

    布尔调用方拿不到也不需要一个原文下标，跳过 casefold 宽度映射这段
    按命中位置线性增长的 Python 扫描。
    """
    if not needle:
        return False
    if needle == needle.lower() == needle.upper():
        return needle in haystack
    if needle.casefold() in haystack.casefold():
        return True
    if len(haystack) > _NFKC_HAYSTACK_LIMIT:
        return False
    return re.search(re.escape(needle), haystack, re.IGNORECASE) is not None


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


def normalize_search_query(query: object) -> str:
    """查询词的入口归一：折叠内部空白为单空格（Web / CLI 共用）。

    与 ``_group_sessions`` / CLI 的 ``needle`` 构造同口径，供路由分支等
    只需要「是否为空」的场景复用，避免各处再写一遍 split-join。
    """
    return " ".join(str(query or "").split())


_MARKDOWN_SNIPPET_PREFIX = re.compile(
    r"^\s{0,3}(?:#{1,6}\s+|>\s?|[-*+]\s+|\d+[.)]\s+)"
)
_MARKDOWN_TABLE_SEPARATOR = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
# NFKC 兜底只对不超过 2MB 的消息重排整条文本：更大的消息保持有界开销
_NFKC_HAYSTACK_LIMIT = 2 * 1024 * 1024
# 可见文本兜底最多探测的「首词」命中位置数：防止单条消息里首词高频出现
_VISIBLE_PROBE_LIMIT = 8
# NFKC 快速跳过（#1081）：纯 CJK 查询（本身 NFKC 稳定）且正文不含任何
# 「NFKC 会产出新 CJK 表意文字 / 会被片段清洗删除的记号字符」的兼容源时，
# 整段 NFKC 不可能产生新命中（含全角标点的正文不再逐条重排）。范围由
# 全码点枚举生成，tests/test_webapp.py 以完备性断言防漂移。
_STABLE_CJK_RE = re.compile(
    r"[㐀-䶿一-鿿﨎﨏﨑﨓-﨔"
    r"﨟﨡﨣-﨤﨧-﨩"
    r"\U00020000-\U0002A6DF\U0002A700-\U0002B73F\U0002B740-\U0002B81F"
    r"\U0002B820-\U0002CEAF\U0002CEB0-\U0002EBEF\U00030000-\U0003134F]+"
)
_NFKC_SENSITIVE_RE = re.compile(
    r"[`‼⁈-⁉⁽-⁾₍-₎⑴-⒇"
    r"⒜-⒵⺟⻳⼀-⿕〸-〺㆒-㆟"
    r"㈀-㉇㊀-㊰㋀-㋋㋿㍘-㍰"
    r"㍻-㍿㏠-㏾豈-嗀塚晴凞-羽"
    r"蘒諸逸-都飯-舘並-龎︕"
    r"︳-︶﹇-﹈﹍-﹏﹗﹙-﹚﹡"
    r"！（-＊［］＿-｀～"
    r"\U0001F110-\U0001F129\U0001F210-\U0001F212\U0001F214-\U0001F23B"
    r"\U0001F240-\U0001F248\U0001F250-\U0001F251\U0002F800-\U0002FA1D]"
)


def _nfkc_fast_path_possible(haystack: str, needle: str, norm_needle: str) -> bool:
    """纯 CJK 查询 + 正文无 NFKC 敏感源时，正文侧重排不可能带来新命中。"""
    return (
        norm_needle == needle
        and _STABLE_CJK_RE.fullmatch(needle) is not None
        and _NFKC_SENSITIVE_RE.search(haystack) is None
    )


def nfkc_cannot_create_cjk_match(haystack: str, needle: str) -> bool:
    """NFKC 是否不可能让纯 CJK 查询在正文中产生新命中（快速跳过用）。

    知识面板等「查询与正文各自 NFKC 后比较」的调用方可在精确 / 不可见
    字符路径均未命中后用它跳过整段 normalize；范围与 ``_nfkc_match_snippet``
    的门控同源（敏感源集合更宽，只会更保守）。
    """
    norm_needle = " ".join(unicodedata.normalize("NFKC", needle).split())
    return _nfkc_fast_path_possible(haystack, needle, norm_needle)


def strip_markdown_links(text: str) -> str:
    """线性剥离 ``[文本](链接)`` / ``![说明](链接)``。

    等价正则 ``\\[([^\\]]+)\\]\\([^)]*\\)`` 对未闭合的 ``[`` 会在每个起点
    回溯到串尾（O(n²)），导入一条构造消息就能让会话搜索卡住事件循环数十
    秒以上。这里改为单遍扫描：``]`` 的位置预排序后二分，``)`` 的失败搜索
    以「该下标之后没有 ``)``」缓存，总代价与文本长度线性相关。
    """
    close_positions = [index for index, char in enumerate(text) if char == "]"]
    if not close_positions:
        return text
    out: list[str] = []
    index = 0
    length = len(text)
    no_paren_from = length  # 该下标之后已确认没有 ")"，避免重复失败扫描
    while index < length:
        char = text[index]
        if char == "!":
            if index + 1 < length and text[index + 1] == "[":
                open_index = index + 1
                is_image = True
            else:
                out.append(char)
                index += 1
                continue
        elif char == "[":
            open_index = index
            is_image = False
        else:
            out.append(char)
            index += 1
            continue
        slot = bisect.bisect_right(close_positions, open_index)
        if slot >= len(close_positions):
            out.append(text[index:])
            break
        close = close_positions[slot]
        # 正则要求普通链接的方括号内至少一个字（[]() 不匹配），图片说明可为空
        if (is_image or close > open_index + 1) and (
            close + 1 < length and text[close + 1] == "("
        ):
            if close + 2 >= no_paren_from:
                paren = -1
            else:
                paren = text.find(")", close + 2)
                if paren == -1:
                    no_paren_from = close + 2
            if paren != -1:
                if not is_image:
                    out.append(text[open_index + 1:close])
                index = paren + 1
                continue
        out.append(char)
        index += 1
    return "".join(out)


def strip_markdown_for_snippet(text: str) -> str:
    """去掉常见 Markdown 记号（标题 / 列表 / 表格 / 引用 / 强调），供搜索预览使用。"""
    lines: list[str] = []
    for line in str(text).splitlines():
        line = _MARKDOWN_SNIPPET_PREFIX.sub("", line)
        if _MARKDOWN_TABLE_SEPARATOR.fullmatch(line):
            continue
        if line.lstrip().startswith("|"):
            line = line.replace("|", " ")
        lines.append(line)
    cleaned = " ".join(" ".join(lines).split())
    cleaned = strip_markdown_links(cleaned)
    cleaned = re.sub(r"\*\*|__|~~|`", "", cleaned)
    return cleaned.strip()


def _snippet_from_position(
    haystack: str, needle: str, position: int, radius: int
) -> str:
    """围绕已确认的命中位置截取片段（含 Markdown 清洗与空白归一兜底）。"""
    span = radius * 4 + len(needle)
    window_start = max(0, position - span)
    window_end = min(len(haystack), position + len(needle) + span)
    window = haystack[window_start:window_end]
    cleaned = strip_markdown_for_snippet(window)
    index = ci_find(cleaned, needle)
    if index < 0:
        # 关键字含被剥离的记号 / 连续空白时，原文精确匹配已证明命中：
        # 窗口与关键字都做空白归一后再找，不能直接判空（空片段会让
        # 会话列表把本已命中的会话整条过滤掉）
        cleaned = " ".join(window.split())
        index = ci_find(cleaned, " ".join(needle.split()))
    if index < 0:
        return ""
    start = max(0, index - radius)
    end = min(len(cleaned), index + len(needle) + radius)
    snippet = " ".join(cleaned[start:end].split())
    if window_start > 0 or start > 0:
        snippet = "…" + snippet
    if window_end < len(haystack) or end < len(cleaned):
        snippet += "…"
    return snippet


def _probe_anchor(haystack: str, needle: str) -> str:
    """可见文本回退的定位锚点：查询首词或其最长可定位前缀。

    查询首词本身可能被记号隔开（``时长：2`` 在原文里是 ``时长**：2``），
    逐字缩短前缀直到能在原文定位；锚点只用于圈窗口，完整查询仍要经
    剥离记号后复核，不会把仅锚点出现的位置误报为命中。
    """
    first = needle.split(" ", 1)[0]
    if not first:
        return ""
    if ci_contains(haystack, first):
        return first
    # 24 个前缀探测只 casefold 一次：逐前缀 ci_find 会对整条消息重复
    # casefold / 正则回退（一次未命中消息最多 25 次全量扫描）
    folded = haystack.casefold()
    bounded = len(haystack) <= _NFKC_HAYSTACK_LIMIT
    for size in range(min(len(first), 24), 0, -1):
        prefix = first[:size].strip()
        if not prefix:
            continue
        if prefix.casefold() in folded:
            return prefix
        if bounded and ci_find(haystack, prefix) >= 0:
            return prefix
    return ""


def _visible_match_snippet(haystack: str, needle: str, radius: int) -> str:
    """剥离 Markdown 记号后再匹配完整查询，命中则返回清洗窗口的片段。

    用户在面板看到 / 复制的是渲染后的可见文本；``- **09:00** 出发`` 这类
    被记号隔开的词组在原始 Markdown 源里并不连续，只在清洗后连续。这里
    用查询锚点（首词或最长可定位前缀）在原文定位候选窗口（最多探测
    ``_VISIBLE_PROBE_LIMIT`` 处），剥记号后用完整查询复核，避免把只是
    锚点出现的消息误报为命中。
    """
    first = _probe_anchor(haystack, needle)
    if not first:
        return ""
    probe = ci_find(haystack, first)
    folded = haystack.casefold()
    folded_first = first.casefold()
    lengths_equal = len(folded) == len(haystack)
    probes = 0
    span = radius * 4 + len(needle)
    while probe >= 0 and probes < _VISIBLE_PROBE_LIMIT:
        probes += 1
        window_start = max(0, probe - span)
        window_end = min(len(haystack), probe + len(first) + span)
        cleaned = strip_markdown_for_snippet(haystack[window_start:window_end])
        index = ci_find(cleaned, needle)
        if index >= 0:
            start = max(0, index - radius)
            end = min(len(cleaned), index + len(needle) + radius)
            snippet = " ".join(cleaned[start:end].split())
            if window_start > 0 or start > 0:
                snippet = "…" + snippet
            if window_end < len(haystack) or end < len(cleaned):
                snippet += "…"
            return snippet
        next_from = probe + 1
        if next_from >= len(haystack):
            break
        if lengths_equal:
            # 折叠前后长度一致时折叠下标即原文下标，直接按 offset 递进，
            # 不再对剩余全文做 haystack[next_from:] 切片（大消息会复制整段）
            probe = folded.find(folded_first, next_from)
        elif len(haystack) <= _NFKC_HAYSTACK_LIMIT:
            found = ci_find(haystack[next_from:], first)
            probe = next_from + found if found >= 0 else -1
        else:
            probe = -1
    return ""


def _nfkc_match_snippet(haystack: str, needle: str, radius: int) -> str:
    """兼容字符与不可见格式符的兜底匹配（输入法全角模式 / 零宽字符）。

    只在上述精确 / 空白 / 可见文本路径全部未命中时调用：查询侧含兼容字符
    时 NFKC 查询本身即可命中；正文侧只要不是 NFKC 规范形式才重排（有长度
    上限）。零宽空格等格式符夹在正文中间会让逐字符匹配断开，这里最后再
    按不可见字符口径重试一次。
    """
    norm_needle = " ".join(unicodedata.normalize("NFKC", needle).split())
    if not norm_needle:
        return ""
    candidates: list[tuple[str, str]] = []
    if norm_needle != needle:
        candidates.append((haystack, norm_needle))
    if (
        len(haystack) <= _NFKC_HAYSTACK_LIMIT
        and not unicodedata.is_normalized("NFKC", haystack)
        and not _nfkc_fast_path_possible(haystack, needle, norm_needle)
    ):
        norm_hay = " ".join(
            unicodedata.normalize("NFKC", collapsed_whitespace(haystack)).split()
        )
        candidates.append((norm_hay, norm_needle))
    for text_variant, needle_variant in candidates:
        position = ci_find(text_variant, needle_variant)
        if position >= 0:
            result = _snippet_from_position(
                text_variant, needle_variant, position, radius
            )
            if result:
                return result
        result = _visible_match_snippet(text_variant, needle_variant, radius)
        if result:
            return result
    if len(haystack) <= _NFKC_HAYSTACK_LIMIT:
        stripped_haystack = strip_invisible_format(haystack)
        stripped_needle = strip_invisible_format(needle)
        if stripped_needle and (
            stripped_haystack != haystack or stripped_needle != needle
        ):
            position = ci_find(stripped_haystack, stripped_needle)
            if position >= 0:
                result = _snippet_from_position(
                    stripped_haystack, stripped_needle, position, radius
                )
                if result:
                    return result
            result = _visible_match_snippet(
                stripped_haystack, stripped_needle, radius
            )
            if result:
                return result
    return ""


def visible_match_snippet(text: object, needle: str, radius: int = 36) -> str:
    """会话搜索片段：原文 → 空白折叠 → 可见文本 → NFKC 四级匹配。"""
    haystack = str(text)
    if not needle:
        return ""
    position = ci_find(haystack, needle)
    if position >= 0:
        result = _snippet_from_position(haystack, needle, position, radius)
        if result:
            return result
    needle_c = " ".join(needle.split())
    if not needle_c:
        return ""
    if any(char.isspace() for char in needle):
        # 查询或原文内部空白不一致（双空格 / Tab）：两侧都折叠空白后再找
        haystack_c = collapsed_whitespace(haystack)
        position = ci_find(haystack_c, needle_c)
        if position >= 0:
            result = _snippet_from_position(haystack_c, needle_c, position, radius)
            if result:
                return result
    result = _visible_match_snippet(haystack, needle_c, radius)
    if result:
        return result
    return _nfkc_match_snippet(haystack, needle_c, radius)


def title_matches_query(title: object, needle: str) -> bool:
    """标题是否命中查询（空白折叠 + NFKC / 不可见格式符兜底）。"""
    collapsed = " ".join(str(title or "").split())
    if not needle:
        return True
    if ci_contains(collapsed, needle):
        return True
    norm_title = " ".join(unicodedata.normalize("NFKC", collapsed).split())
    norm_needle = " ".join(unicodedata.normalize("NFKC", needle).split())
    if ci_contains(norm_title, norm_needle):
        return True
    stripped_title = strip_invisible_format(norm_title)
    stripped_needle = strip_invisible_format(norm_needle)
    if stripped_needle and (
        stripped_title != norm_title or stripped_needle != norm_needle
    ):
        return ci_contains(stripped_title, stripped_needle)
    return False
