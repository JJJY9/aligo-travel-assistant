"""提示词数据区的中和与预算工具。

第三方内容（搜索摘要、RAG 片段、备份导入的行程 / 偏好 / 对话）会进入
意图、技能与记忆提示词。这些内容里的 ``<<< >>>`` 数据块分隔符与
``【】`` 段落标题可以被用来提前闭合数据块、伪造系统段落。

这里按字符逐个替换而不是只替换三连分隔符：中间夹入零宽格式符
（U+200B 等）的 ``<<<`` 不能再拼出 ASCII 分隔符；全角方括号同理。
"""
from __future__ import annotations

import json
from typing import Any

# 单条用户问题进入 prompt 的默认上限：与意图层 _MAX_QUERY_CHARS、
# Web ChatRequest 的 message 上限同一口径。
MAX_PROMPT_QUERY_CHARS = 4000


def neutralize_prompt_text(value: object) -> str:
    """把数据文本里的提示词结构标记替换成全角形式。"""
    text = str(value if value is not None else "")
    return (
        text.replace("<", "＜")
        .replace(">", "＞")
        .replace("【", "［")
        .replace("】", "］")
    )


def neutralize_prompt_data(value: Any) -> Any:
    """递归中和 JSON 数据里的字符串与键名，返回新对象。"""
    if isinstance(value, str):
        return neutralize_prompt_text(value)
    if isinstance(value, dict):
        return {
            neutralize_prompt_text(key): neutralize_prompt_data(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [neutralize_prompt_data(item) for item in value]
    return value


def bounded_prompt_text(
    value: object, max_chars: int = MAX_PROMPT_QUERY_CHARS
) -> str:
    """按字符预算截断数据文本，并标明已截断。"""
    text = str(value if value is not None else "")
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "…（已截断）"


def clip_prompt_value(
    value: Any,
    depth: int = 0,
    max_depth: int = 5,
    max_string: int = 4000,
    max_items: int = 40,
) -> Any:
    """按字段裁剪 prompt 数据，尽量保持 JSON 结构完整。

    与 ``SimplePromptSkill._clip_value`` 同一策略：超长字符串截断、
    超量列表 / 字典改用占位说明，绝不腰斩 JSON。
    """
    if isinstance(value, str):
        if len(value) > max_string:
            return value[:max_string] + "…（已截断）"
        return value
    if isinstance(value, list):
        if depth >= max_depth:
            return f"…（{len(value)} 项已省略）"
        clipped = [
            clip_prompt_value(item, depth + 1, max_depth, max_string, max_items)
            for item in value[:max_items]
        ]
        if len(value) > max_items:
            clipped.append(f"…（另有 {len(value) - max_items} 项已省略）")
        return clipped
    if isinstance(value, dict):
        if depth >= max_depth:
            return f"…（{len(value)} 个字段已省略）"
        clipped_dict = {
            key: clip_prompt_value(
                item, depth + 1, max_depth, max_string, max_items
            )
            for key, item in list(value.items())[:max_items]
        }
        if len(value) > max_items and "_truncated" not in clipped_dict:
            clipped_dict["_truncated"] = (
                f"另有 {len(value) - max_items} 个字段已省略"
            )
        return clipped_dict
    return value


def dump_prompt_json(
    data: Any, *, max_chars: int = 24000, keep_keys: tuple[str, ...] = ()
) -> str:
    """裁剪后序列化 prompt 数据块，总长不超过 ``max_chars``。

    先按字段裁剪；仍超限时从 ``context.recent_dialogue`` 最旧一条开始
    整条丢弃，再按插入顺序丢弃上游结果（``keep_keys`` 中的键保留）。
    始终输出合法 JSON，不腰斩。
    """
    clipped = {
        str(key): clip_prompt_value(value) for key, value in data.items()
    } if isinstance(data, dict) else clip_prompt_value(data)
    text = json.dumps(clipped, ensure_ascii=False, indent=2)
    if not isinstance(clipped, dict) or len(text) <= max_chars:
        return text

    context = clipped.get("context")
    while len(text) > max_chars and isinstance(context, dict):
        dialogue = context.get("recent_dialogue")
        if not isinstance(dialogue, list) or not dialogue:
            break
        dialogue.pop(0)
        text = json.dumps(clipped, ensure_ascii=False, indent=2)

    if len(text) > max_chars:
        dropped = 0
        for key in list(clipped.keys()):
            if key in keep_keys or key in ("context", "user_query"):
                continue
            clipped.pop(key, None)
            dropped += 1
            text = json.dumps(clipped, ensure_ascii=False, indent=2)
            if len(text) <= max_chars:
                break
        if dropped:
            clipped["_truncated"] = f"{dropped} 个上游结果已省略"
            text = json.dumps(clipped, ensure_ascii=False, indent=2)

    if len(text) > max_chars and isinstance(context, dict):
        for key in ("long_term_summary", "recent_dialogue", "user_preferences"):
            if key not in context:
                continue
            context.pop(key, None)
            text = json.dumps(clipped, ensure_ascii=False, indent=2)
            if len(text) <= max_chars:
                break

    if len(text) > max_chars:
        clipped = {
            "user_query": clip_prompt_value(
                data.get("user_query") if isinstance(data, dict) else ""
            ),
            "context": {"_truncated": "上下文过长已省略"},
            "_truncated": "上游结果过大已省略，请参考行程历史",
        }
        text = json.dumps(clipped, ensure_ascii=False, indent=2)
    return text
