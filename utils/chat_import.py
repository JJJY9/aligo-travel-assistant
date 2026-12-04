"""备份恢复的批量消息去重与时间归位。

备份恢复按（会话, 角色, 内容）多重集去重，但只对单条消息生效：用户导出
备份后又对同一问题编辑重发 / 重新生成过，再恢复旧备份时，提问命中去重被
跳过，回答内容不同却被当成新消息追加——会话末尾凭空多出一条没有对应
提问的回答，前端还会把它配到最后一条提问下，编辑 / 重新生成（删除最后一
轮）从此失配。

这里在多重集去重的基础上按会话跟踪「提问已被跳过」的轮次：提问已在目标
库中时，该轮次随后的回答（重复或备份里的其它版本）一律跳过——目标库自己
的回答保留。这是有意的本地优先策略：把备份里的旧 / 另一版本回答追加进
会话会破坏「提问→回答」配对与「删除最后一轮」的认定，而回答本身只是同一
提问的备选输出，不涉及提问 / 行程 / 偏好等用户数据的丢失。无会话归属
（session_id 为 None）的遗留消息无法可靠配对轮次，只按单条去重。

缺失 / 非法时间戳的恢复消息用 :func:`prepare_import_messages` 补齐：
沿用同会话相邻消息的时间（优先较早的一侧），都没有时按恢复时间。落库
时间与合并位置使用同一口径，JSON / PostgreSQL 两个后端读出的会话顺序
一致，不会出现回答排在提问之前的乱序。

预览（dry-run）、恢复上限预演与两个存储后端共用本模块，避免多处去重与
排序语义漂移。
"""
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Iterable

from utils.json_safe import sanitize_message_content
from utils.timestamps import import_chronological_key, parse_iso_datetime

_MESSAGE_ROLES = frozenset({"user", "assistant"})

# （会话键, 角色, 内容）多重集
MessageKey = tuple[str | None, Any, str]


def message_content_key(role: Any, content: Any) -> str:
    """去重键的内容维度：与备份导出清洗同一口径。

    导出端会剥离 NUL / 归一助手 JSON（见
    :func:`utils.json_safe.sanitize_message_content`）；按库内原文去重
    会把清洗后的同一条消息当成新消息再写一遍（重导自己的备份多出一整
    轮重复问答）。所有 existing 多重集的构造点与待写消息必须共用本函数。
    """
    return sanitize_message_content(role, content)


def message_role_key(role: Any) -> Any:
    """去重键的角色维度：非字符串角色归一为字符串。

    手写 / 损坏的记忆文件里 ``role`` 可能是 list / dict（合法 JSON，加载端
    不做隔离）：不可哈希值进入 ``Counter`` 键会抛 TypeError，让整个账号的
    备份恢复与预览永久失败。归一不影响合法角色的去重语义——待写消息一侧
    在 :func:`filter_import_messages` 已按 ``str(role)`` 归一，非字符串存量
    键本就不可能命中合法角色。
    """
    return role if isinstance(role, str) else str(role)


def session_dedupe_key(value: Any) -> str | None:
    """消息去重用的会话键：旧数据里的整数 id 字符串化，None 保持 None。"""
    return None if value is None else str(value)


def prepare_import_messages(
    messages: Iterable[dict[str, Any]], now: str | None = None
) -> list[dict[str, Any]]:
    """返回补齐时间戳后的消息（浅拷贝，不修改调用方数据）。

    缺失 / 非法时间戳（以及越界年份被解析为缺失）的消息：沿用同一会话
    相邻消息的时间——提问优先用后一条（自己的回答）的锚点，回答优先用
    前一条（自己的提问）的锚点，保证备份内顺序非时间升序时「提问在前、
    回答在后」；只有一侧时用该侧；都没有时按恢复时间。JSON 与
    PostgreSQL 写入的时间戳完全一致。
    """
    rows = list(messages)
    fallback = now or datetime.now().isoformat()
    keys: list[str] = []
    for message in rows:
        raw = message.get("timestamp")
        keys.append(import_chronological_key(raw) if raw else "")

    # 同一会话「后一条带时间戳消息」的时间键（从后往前）
    next_keys: list[str] = [""] * len(rows)
    last_seen: dict[str | None, str] = {}
    for index in range(len(rows) - 1, -1, -1):
        session_key = session_dedupe_key(rows[index].get("session_id"))
        next_keys[index] = last_seen.get(session_key, "")
        if keys[index]:
            last_seen[session_key] = keys[index]

    # 第一遍：按借用规则求出每行生效的锚点，并统计「缺时间戳 + 同锚点 +
    # 同角色 + 同内容」的重复组。这类消息落库后指纹（角色+内容+时间戳）
    # 完全相同，短期记忆的 seen 去重会静默只保留一条（长期记忆有 N 条、
    # 模型上下文只有 1 条），删除最后一轮的墓碑也会一组同时压掉。
    tentative: list[str] = [""] * len(rows)
    borrowed_next: list[bool] = [False] * len(rows)
    group_sizes: dict[tuple[str | None, str, str, str], int] = {}
    group_next: dict[tuple[str | None, str, str, str], bool] = {}
    previous: dict[str | None, str] = {}
    for index, message in enumerate(rows):
        session_key = session_dedupe_key(message.get("session_id"))
        if keys[index]:
            timestamp = message.get("timestamp")
        else:
            previous_key = previous.get(session_key, "")
            next_key = next_keys[index]
            if previous_key and next_key:
                if str(message.get("role") or "") == "user":
                    timestamp = next_key
                    borrowed_next[index] = True
                else:
                    timestamp = previous_key
            else:
                timestamp = previous_key or next_key or fallback
            group = (
                session_key,
                str(timestamp or ""),
                str(message.get("role") or ""),
                str(message.get("content") or ""),
            )
            group_sizes[group] = group_sizes.get(group, 0) + 1
            group_next[group] = group_next.get(group, False) or borrowed_next[index]
        anchor = keys[index] or str(timestamp or "")
        if anchor:
            previous[session_key] = anchor
        tentative[index] = str(timestamp or "")

    # 第二遍：只为重复组内的缺时间戳消息加微秒级确定性偏移——借后侧
    # （自己回答）锚点的重复组按 -(k-1-i) 排在锚点之前，其余按 +i 向后
    # 排，既保持备份顺序与「提问在前、回答在后」，又让指纹互不相同。
    # 单条消息（含不同角色的无时间戳回合）的时间戳与旧口径逐字节一致。
    previous = {}
    occurrence: dict[tuple[str | None, str, str, str], int] = {}
    prepared: list[dict[str, Any]] = []
    for index, message in enumerate(rows):
        session_key = session_dedupe_key(message.get("session_id"))
        if keys[index]:
            timestamp = message.get("timestamp")
        else:
            previous_key = previous.get(session_key, "")
            next_key = next_keys[index]
            role = str(message.get("role") or "")
            if previous_key and next_key:
                # 提问贴着自己的回答，回答贴着自己的提问：备份内顺序
                # 非时间升序时也不会把回答排到提问之前
                timestamp = next_key if role == "user" else previous_key
            else:
                timestamp = previous_key or next_key or fallback
            group = (
                session_key,
                tentative[index],
                role,
                str(message.get("content") or ""),
            )
            size = group_sizes.get(group, 1)
            if size > 1:
                occurrence_index = occurrence.get(group, 0)
                occurrence[group] = occurrence_index + 1
                offset = (
                    -(size - 1 - occurrence_index)
                    if group_next.get(group, False)
                    else occurrence_index
                )
                if offset:
                    shifted = _shift_timestamp(timestamp, offset)
                    if shifted is not None:
                        timestamp = shifted
        # 用「生效锚点」推进 previous：无时间戳的回答要继承其提问借到的
        # 同一侧锚点，否则同一轮会被拆到 previous/next 两侧，回答排到
        # 提问之前（违背本模块的提问在前保证）。自带时间戳与借用邻居时
        # 锚点保持 UTC 键口径（宽度预检依赖）；两侧都无锚点时存 fallback
        # 原串，连续消息保持同一文本，落库形状体积与旧口径一致
        anchor = keys[index] or str(timestamp or "")
        if anchor:
            previous[session_key] = anchor
        prepared.append({**message, "timestamp": timestamp})
    return prepared


def _shift_timestamp(timestamp: Any, micros: int) -> str | None:
    """给可解析时间戳加微秒偏移；不可解析 / 越界返回 None（保持原串）。"""
    parsed = parse_iso_datetime(timestamp)
    if parsed is None:
        return None
    try:
        return (parsed + timedelta(microseconds=micros)).isoformat()
    except (OverflowError, ValueError):
        return None


def filter_import_messages(
    messages: Iterable[dict[str, Any]],
    existing: Counter[MessageKey],
) -> list[dict[str, Any]]:
    """返回本次恢复真正要写入的消息（保持备份顺序）。

    ``existing`` 是目标库的（会话, 角色, 内容）多重集，命中时原地扣减：
    与原先存储层的去重语义一致（备份自身内部的重复消息仍全部保留）。
    角色非法的消息直接丢弃。

    提问已在目标库中（命中去重）时，该会话随后的回答一律跳过，直到下一条
    提问：避免恢复出没有对应提问的尾部回答、破坏前端问答配对与
    「删除最后一轮」。无会话归属的消息不做轮次配对，只按单条去重。

    新提问被保留后，它的回答必须跟着保留：回答只按（会话, 角色, 内容）
    多重集去重，目标库另一轮同文回答（模板化回复 / 失败文案）会让新提问
    的回答被当作重复扣减，留下没有回答的孤儿提问。``kept_question`` 记录
    上一条被保留的是新提问的会话，其紧随回答不参与跨轮去重。
    """
    kept: list[dict[str, Any]] = []
    skipped_turns: set[str] = set()
    kept_question: set[str] = set()
    for message in messages:
        role = str(message.get("role") or "")
        if role not in _MESSAGE_ROLES:
            continue
        session_key = session_dedupe_key(message.get("session_id"))
        key: MessageKey = (
            session_key,
            role,
            message_content_key(role, message.get("content")),
        )
        duplicate = existing[key] > 0
        if role == "user":
            if duplicate:
                existing[key] -= 1
                if session_key is not None:
                    skipped_turns.add(session_key)
                    # 被跳过的提问不能把后续回答误配给前一条新提问
                    kept_question.discard(session_key)
                continue
            # 新的提问：该会话回到正常轮次
            if session_key is not None:
                skipped_turns.discard(session_key)
                kept_question.add(session_key)
        elif session_key is not None and session_key in skipped_turns:
            if duplicate:
                existing[key] -= 1
            continue
        elif session_key is not None and session_key in kept_question:
            # 新提问的回答：同文回答属于本轮的合法内容，不做跨轮去重
            kept_question.discard(session_key)
            kept.append(message)
            continue
        if duplicate:
            existing[key] -= 1
            continue
        kept.append(message)
    return kept
