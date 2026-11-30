"""智能体名称归一（技能目录名 ↔ 标准智能体名）。

注册器同时接受技能目录名与旧智能体名（plan-trip / event-collection 等）；
下游的聚合、记忆写入、执行路线元数据与前端展示统一使用标准名称。
放在 utils 下供编排器与轮次元数据共用，避免两边各自维护映射。
"""
SKILL_AGENT_NAMES = {
    "plan-trip": "itinerary_planning",
    "event-collection": "event_collection",
    "ask-question": "rag_knowledge",
    "memory-query": "memory_query",
    "query-info": "information_query",
}
# 标准名的大小写变体（模型常把标识符写成 Itinerary_Planning / RAG_Knowledge）：
# 只归一目录名会让遗留名变体击穿去重与规划依赖排序。
# preference 的技能目录名与标准名同形（不在上方映射里），但标准名本身同样
# 要归一大小写：下游 _update_memory / 偏好合并 / 渲染都按精确的 "preference"
# 匹配，模型写成 "Preference" 时偏好会静默不落库
_STANDARD_AGENT_NAMES = {
    value.casefold(): value
    for value in (*SKILL_AGENT_NAMES.values(), "preference")
}
# v2 扩展技能（simple 技能）目录名同样是精确小写键：模型写成
# "Trip-Budget" / "Packing-List" 时意图过滤按 casefold 接受、执行也正常，
# 但结果名保留原大小写会让中文显示名映射失效、用量统计拆成两个桶
_EXTRA_SKILL_NAMES = {
    name.casefold(): name
    for name in (
        "trip-budget",
        "packing-list",
        "travel-checklist",
        "local-transport",
        "safety-tips",
        "trip-notes",
    )
}


def canonical_agent_name(agent_name: str) -> str:
    """把技能目录名 / 标准名的任意大小写统一为标准智能体名（未知名称原样返回）。

    模型偶尔输出 ``Plan-Trip`` / ``Itinerary_Planning``：只做精确匹配会
    当成未注册名称，整轮调度失败；遗留标准名的大小写变体还会让去重与
    「事项收集 / 偏好 → 行程规划」的依赖排序失效。名称都是 ASCII，
    casefold 足够。
    """
    name = str(agent_name or "").strip()
    key = name.casefold()
    # 连字符 ↔ 下划线变体（模型按 JSON snake_case 习惯输出 trip_budget /
    # plan_trip）：注册器已按同一变体解析，名称归一也必须同口径，否则
    # 结果标注、渲染分派与注册器解析指向不同名字
    swapped = (
        key.replace("_", "-")
        if "_" in key
        else key.replace("-", "_")
    )
    mapped = SKILL_AGENT_NAMES.get(key) or SKILL_AGENT_NAMES.get(swapped)
    if mapped is not None:
        return mapped
    if key in _STANDARD_AGENT_NAMES:
        return _STANDARD_AGENT_NAMES[key]
    if swapped in _STANDARD_AGENT_NAMES:
        return _STANDARD_AGENT_NAMES[swapped]
    extra = _EXTRA_SKILL_NAMES.get(key) or _EXTRA_SKILL_NAMES.get(swapped)
    return extra if extra is not None else name


# 已知标准名 / 简单技能名的 casefold 集合：判断 canonical 结果是否仍属于
# 内置口径（别名解析后是否落到了已知技能，见 orchestration 的结果标注）。
_KNOWN_AGENT_KEYS = frozenset(
    [value.casefold() for value in SKILL_AGENT_NAMES.values()]
    + ["preference"]
    + list(_EXTRA_SKILL_NAMES)
)


def is_known_agent_name(agent_name: str) -> bool:
    """名称是否属于内置标准名 / 简单技能名（大小写不敏感）。"""
    return str(agent_name or "").strip().casefold() in _KNOWN_AGENT_KEYS
