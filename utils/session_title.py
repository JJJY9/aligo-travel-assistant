"""会话标题派生（Web 列表 / CLI sessions / 会话导出共用）。

导入允许 50MB 级单条消息；对整条大消息做 ``" ".join(content.split())``
会生成数千万项中间列表（数百 MB~GB 内存、秒级 CPU）。标题只需要前 40 个
归一化字符，按 ``\\S+`` 惰性扫描到够长即停止，内存与耗时只和标题前缀
有关；输出与 ``" ".join(str(content).split())[:40]`` 完全一致。
"""
import re

_TITLE_MAX_CHARS = 40
# 无任何可用用户消息时的回退标题：列表 / 详情 / 导出 / CLI 必须同值，
# 否则同一会话在不同入口显示「新对话」与「Aligo 对话」两种标题
DEFAULT_SESSION_TITLE = "新对话"


def session_title_from_content(content: object) -> str:
    """折叠空白后取前 40 字符，只扫描到足够长度即停止。"""
    result = ""
    source = str(content or "")
    for match in re.finditer(r"\S+", source):
        sep = " " if result else ""
        token_len = match.end() - match.start()
        if len(result) + len(sep) + token_len >= _TITLE_MAX_CHARS:
            # 只按 span 切片，不再复制整段超长 token（"hi " + 50MB 连续
            # 非空白 token 时 group(0) 会物化整段，峰值翻倍）
            need = _TITLE_MAX_CHARS - len(result) - len(sep)
            piece = source[match.start() : match.start() + need] if need > 0 else ""
            return (result + sep + piece)[:_TITLE_MAX_CHARS]
        result += sep + match.group(0)
    return result[:_TITLE_MAX_CHARS]


def normalized_preview_from_content(content: object, limit: int) -> str:
    """折叠空白后取前 ``limit`` 字符（超出时追加省略号），惰性前缀扫描。

    输出与 ``" ".join(str(content).split())[:limit]`` 加省略号完全一致，
    但只扫描到 limit+1 个字符即停止：50MB 级单条消息的整句 ``split()``
    会生成数千万项中间列表（数百 MB 内存），会话预览只需要前 80 字。
    """
    result = ""
    source = str(content or "")
    for match in re.finditer(r"\S+", source):
        sep = " " if result else ""
        token_len = match.end() - match.start()
        if len(result) + len(sep) + token_len > limit:
            need = limit - len(result) - len(sep)
            piece = source[match.start() : match.start() + need] if need > 0 else ""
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
        if title:
            return title
    return ""
