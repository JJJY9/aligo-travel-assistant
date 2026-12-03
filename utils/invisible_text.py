"""不可见格式字符（Unicode Cf）的统一口径。

用户内容、模型输出与导入备份都可能带零宽 / 双向 / 默认忽略格式符：它们
不渲染，却会占标题与长度预算、让「看起来相同」的文本比较不相等、或在
终端与日志查看器里伪装显示顺序。这里集中维护一份字符类，供显示层
（utils.console / utils.access_log）、标题派生与搜索匹配复用，避免各处
白名单漂移。

故意保留零宽连接符 U+200C / U+200D：ZWJ 是 emoji 组合序列与部分文字整形
的一部分，剥掉会改变正常渲染。行 / 段分隔符 U+2028 / U+2029 只在显示层
（DISPLAY_FORMAT_RE）剥除；普通文本匹配仍按空白语义处理。
"""
from __future__ import annotations

import re
import unicodedata

# 零宽 / 双向 / 默认忽略格式符（不含 ZWNJ / ZWJ）。范围覆盖：
# 阿拉伯字母标记、软连字符、蒙古文元音分隔符、零宽空格、方向标记、
# 双向嵌入与覆盖、词连接符与不可见运算符、双向隔离与废弃格式符、
# 简写格式符、乐谱格式符、BOM、行内注音、Unicode Tag 字符。
INVISIBLE_FORMAT_CLASS = (
    "؜­᠎​‎‏‪-‮"
    "⁠-⁤⁦-⁯"
    "\U0001bca0-\U0001bca3"
    "\U0001d173-\U0001d17a"
    "﻿￹-￻"
    "\U000e0000-\U000e007f"
)
INVISIBLE_FORMAT_RE = re.compile("[" + INVISIBLE_FORMAT_CLASS + "]")

# 终端 / 日志显示层：在上面基础上再剥行 / 段分隔符（日志查看器会把它们
# 当换行，打印到终端则可能让后续内容覆盖或错位）。
DISPLAY_FORMAT_CLASS = INVISIBLE_FORMAT_CLASS + "  "
DISPLAY_FORMAT_RE = re.compile("[" + DISPLAY_FORMAT_CLASS + "]")


def strip_invisible_format(text: object) -> str:
    """去除零宽 / 双向等不可见格式符（保留 ZWNJ / ZWJ 与行分隔符）。"""
    return INVISIBLE_FORMAT_RE.sub("", str(text))


def strip_display_format(text: object) -> str:
    """去除显示层不可见格式符（含 U+2028 / U+2029，保留 ZWNJ / ZWJ）。"""
    return DISPLAY_FORMAT_RE.sub("", str(text))


def has_visible_content(text: object) -> bool:
    """是否至少有一个非空白、非格式字符（Cf）且非控制字符（Cc）的可见字符。

    控制字符（ESC / 0x01 等）不渲染或只驱动终端行为，与格式符一样不能
    充当消息、标题或搜索词的有效内容；正常文本里的 emoji（含 ZWJ 组合）、
    标点与组合附加符不受影响。
    """
    for char in str(text):
        if char.isspace():
            continue
        if unicodedata.category(char) in ("Cf", "Cc"):
            continue
        return True
    return False
