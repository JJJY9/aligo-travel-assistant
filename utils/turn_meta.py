"""
对话轮次元数据（Turn Metadata）

助手消息在长期记忆中保存的是编排结果 JSON。为了让会话历史也能回看
「执行路线」（意图、调度计划、各智能体状态、用量与耗时），把元数据以
``_meta`` 键附加在同一份 JSON 中：

- 渲染回复时忽略该键（``result_to_markdown`` 只读取 results）；
- 读取历史时通过 :func:`extract_turn_meta` 还原执行路线；
- 生成长期记忆总结前通过 :func:`strip_turn_meta` 去掉元数据，避免污染提示词。

旧数据没有 ``_meta`` 键，读取方按“无执行信息”处理，保持向后兼容。
"""
import json
from typing import Any

from utils.agent_names import canonical_agent_name

META_KEY = "_meta"


def build_turn_meta(
    intention_data: dict[str, Any] | None,
    result_data: dict[str, Any] | None,
    usage: dict[str, Any] | None = None,
    elapsed: float | None = None,
    resolver: Any = None,
) -> dict[str, Any]:
    """构建一条助手消息的执行元数据。

    ``resolver``（注册器的 resolve_agent_name）可选：提供时计划名与结果名
    都先经它解析（frontmatter 别名 → 技能目录名）再 canonical。自定义技能
    按别名调度时，编排结果已按目录名标注，不解析会让历史执行路线把已执行
    步骤误判为「未执行」而剔除。未提供时行为与旧版一致。
    """
    intention = intention_data if isinstance(intention_data, dict) else {}
    result = result_data if isinstance(result_data, dict) else {}

    def _normalized_name(raw: Any) -> str:
        name = str(raw or "").strip()
        if not name:
            return ""
        if resolver is not None:
            try:
                resolved = resolver(name)
            except Exception:  # noqa: BLE001 - 解析失败按请求名处理
                resolved = None
            if resolved:
                name = str(resolved)
        return canonical_agent_name(name)

    results_source = result.get("results")
    if not isinstance(results_source, list):
        results_source = []
    # 调度器实际执行的智能体（含失败）：执行路线只记录真正跑过的条目，
    # 被去重 / 丢弃 / 不存在的名字不能按名字匹配成「成功」
    executed_names = {
        name
        for name in (
            _normalized_name(item.get("agent_name"))
            for item in results_source
            if isinstance(item, dict)
        )
        if name
    }

    schedule_source = intention.get("agent_schedule")
    if not isinstance(schedule_source, list):
        # 模型可能返回字符串 / 数字 / 对象；真值非可迭代会抛 TypeError
        schedule_source = []
    schedule = []
    seen_schedule: set[str] = set()
    for item in schedule_source:
        if not isinstance(item, dict):
            continue
        name = str(item.get("agent_name") or "").strip()
        if not name:
            continue
        # 与调度器同一口径归一：历史执行路线用标准名去匹配 results，
        # 技能目录名（plan-trip 等）与 frontmatter 别名不归一会查不到、
        # 状态默认显示「成功」或被执行步骤被误删
        canonical = _normalized_name(name)
        if not canonical:
            continue
        if canonical in seen_schedule:
            continue
        if executed_names and canonical not in executed_names:
            # 调度器丢弃 / 去重的条目从未执行，不能出现在执行路线里
            continue
        seen_schedule.add(canonical)
        schedule.append(
            {
                "agent_name": canonical,
                "priority": item.get("priority", 0),
                "reason": item.get("reason", ""),
            }
        )

    agents = []
    for item in results_source:
        if not isinstance(item, dict):
            continue
        agents.append(
            {
                # 与 schedule 同一归一：旧结果可能是技能目录名 / 混合
                # 大小写（Plan-Trip），不归一会让历史执行路线按标准名
                # 查不到状态，失败步骤被显示成成功
                "name": _normalized_name(item.get("agent_name")),
                "status": item.get("status", "unknown"),
                "duration": item.get("duration"),
            }
        )

    intents = intention.get("intents")
    if not isinstance(intents, list):
        intents = []
    return {
        "intents": intents,
        "reasoning": intention.get("reasoning") or "",
        "schedule": schedule,
        "agents": agents,
        "usage": usage,
        "elapsed": round(float(elapsed), 2) if elapsed is not None else None,
    }


def attach_turn_meta(result_data: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    """返回附加了元数据的结果副本（不修改调用方传入的对象）。"""
    payload = dict(result_data)
    payload[META_KEY] = meta
    return payload


def extract_turn_meta(message_content: str) -> dict[str, Any] | None:
    """从已存储的助手消息中取出执行元数据（无则返回 None）。"""
    try:
        data = json.loads(message_content)
    except (TypeError, ValueError, RecursionError):
        # 深度嵌套（RecursionError）与超 4300 位整数字面量（普通 ValueError，
        # 不是 JSONDecodeError）的历史内容也会抛：只捕获解析错误会让
        # /api/status 等汇总路径永久 500
        return None
    if not isinstance(data, dict):
        return None
    meta = data.get(META_KEY)
    return meta if isinstance(meta, dict) else None


def strip_turn_meta(message_content: str) -> str:
    """去掉助手消息中的元数据，用于 LLM 总结等场景。"""
    try:
        data = json.loads(message_content)
    except (TypeError, ValueError, RecursionError):
        # 深度嵌套 / 超长整数字面量会让每轮总结构建输入时失败
        # （CLI 直接报错、Web 静默丢历史总结）
        return message_content
    if not isinstance(data, dict) or META_KEY not in data:
        return message_content
    return json.dumps({key: value for key, value in data.items() if key != META_KEY}, ensure_ascii=False)
