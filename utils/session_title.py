"""会话标题派生（Web 列表 / CLI sessions / 会话导出共用）。

导入允许 50MB 级单条消息；对整条大消息做 ``" ".join(content.split())``
会生成数千万项中间列表（数百 MB~GB 内存、秒级 CPU）。标题只需要前 40 个
归一化字符，按 ``\\S+`` 惰性扫描到够长即停止，内存与耗时只和标题前缀
有关；输出与 ``" ".join(str(content).split())[:40]`` 完全一致。
"""
import re

from utils.invisible_text import has_visible_content, strip_invisible_format

try:  # rich 是运行时硬依赖；缺失时退回按码点截断，不阻止诊断命令运行
    from rich.cells import split_graphemes as _split_graphemes
except Exception:  # noqa: BLE001
    _split_graphemes = None  # type: ignore[assignment]

_TITLE_MAX_CHARS = 40
# 纯不可见格式符（零宽 / 双向符）构成的标题在重扫时最多看这么多字符：
# 正常消息远小于该值，50MB 级单条消息也不会为了找一个可见标题全量复制。
_INVISIBLE_RESCAN_CHARS = 256 * 1024
# 无任何可用用户消息时的回退标题：列表 / 详情 / 导出 / CLI 必须同值，
# 否则同一会话在不同入口显示「新对话」与「Aligo 对话」两种标题
DEFAULT_SESSION_TITLE = "新对话"


def _grapheme_safe_end(window: str, limit: int) -> int:
    """返回 ``window`` 中不超过 ``limit`` 码点的最大字素簇边界。

    按码点硬切会切开 ZWJ emoji / 组合附加符，留下「半个家庭 emoji」或
    悬空组合符；这里复用 rich 的字素簇切分（与 CLI 表格同一实现）。
    首个簇本身就超过 ``limit`` 时返回 0：宁可截短，不输出坏字形。
    """
    if limit <= 0:
        return 0
    end = min(limit, len(window))
    if end == 0 or end >= len(window) or _split_graphemes is None:
        return end
    spans, _ = _split_graphemes(window)
    best = 0
    for _start, stop, _width in spans:
        if stop > limit:
            break
        best = stop
    return best


def _lazy_title(source: str, limit: int) -> str:
    """折叠空白后取前 ``limit`` 字符，只扫描到足够长度即停止。"""
    result = ""
    for match in re.finditer(r"\S+", source):
        sep = " " if result else ""
        token_len = match.end() - match.start()
        if len(result) + len(sep) + token_len >= limit:
            # 只按 span 切片，不再复制整段超长 token（"hi " + 50MB 连续
            # 非空白 token 时 group(0) 会物化整段，峰值翻倍）
            need = limit - len(result) - len(sep)
            if need <= 0:
                return (result + sep)[:limit]
            window = source[match.start() : match.start() + need + 1]
            piece = window[: _grapheme_safe_end(window, need)]
            return (result + sep + piece)[:limit]
        result += sep + match.group(0)
    return result[:limit]


def session_title_from_content(content: object) -> str:
    """折叠空白后取前 40 字符（字素簇安全），只扫描到足够长度即停止。

    纯零宽 / 双向符不占标题：首条用户消息可能只有一个 U+200B，若把它当成
    有效标题，列表会显示空白标题并阻断后续真实提问的回退。标题前缀里
    只有不可见格式符时，在有限前缀内剥离后重扫。
    """
    source = str(content or "")
    cleaned = strip_invisible_format(_lazy_title(source, _TITLE_MAX_CHARS))
    if has_visible_content(cleaned):
        return cleaned
    bounded = source[:_INVISIBLE_RESCAN_CHARS]
    stripped = strip_invisible_format(bounded)
    if stripped != bounded:
        cleaned = strip_invisible_format(_lazy_title(stripped, _TITLE_MAX_CHARS))
    # 仅 ZWJ / ZWNJ 等（strip_invisible_format 故意保留、但本身不可见）
    # 也不能占用标题：返回空串让调用方继续回退后续真实提问
    return cleaned if has_visible_content(cleaned) else ""


def normalized_preview_from_content(content: object, limit: int) -> str:
    """折叠空白后取前 ``limit`` 字符（超出时追加省略号），惰性前缀扫描。

    输出与 ``" ".join(str(content).split())[:limit]`` 加省略号一致，但只
    扫描到 limit+1 个字符即停止：50MB 级单条消息的整句 ``split()`` 会生成
    数千万项中间列表（数百 MB 内存），会话预览只需要前 80 字。ASCII 输入
    与旧口径完全一致；非 ASCII 不会在字素簇中间截断，可能比上限短一个簇。
    """
    source = str(content or "")
    result = ""
    for match in re.finditer(r"\S+", source):
        sep = " " if result else ""
        token_len = match.end() - match.start()
        if len(result) + len(sep) + token_len > limit:
            need = limit - len(result) - len(sep)
            if need <= 0:
                return (result + sep)[:limit] + "…"
            window = source[match.start() : match.start() + need + 1]
            piece = window[: _grapheme_safe_end(window, need)]
            return (result + sep + piece)[:limit] + "…"
        result += sep + match.group(0)
    return result[:limit]


def auto_title_from_messages(messages: object) -> str:
    """从消息列派生自动标题：跳过派生为空的用户消息，返回首个非空标题。

    列表聚合与会话导出在首条用户消息为空白（导入允许纯空白内容）时会
    继续找后续用户消息；会话详情 / 单会话导出 / CLI 导出此前停在首条上
    直接回退「新对话 / Aligo 对话」，同一会话的标题在各入口不一致。
    """
    if not isinstance(messages, (list, tuple)):
        return ""
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        title = session_title_from_content(message.get("content"))
        if title and has_visible_content(title):
            return title
    return ""
