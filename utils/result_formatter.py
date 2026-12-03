"""
编排结果 → Markdown 格式化

OrchestrationAgent 返回的 results 列表包含各子智能体的结构化输出；这里把它们
渲染成用户可读的 Markdown（行程、偏好更新、问答、错误等），供 Web 界面等
文本出口使用。
"""
from typing import Any

import logging
import re

from utils.agent_names import canonical_agent_name
from utils.itinerary_validation import RENDER_ACTIVITY_KEYS, day_activities
from utils.log_redact import redacted_exc_text
from utils.preference_values import (
    EXPLANATORY_PREF_KEYS,
    has_preference_value,
    is_manageable_pref_type,
    preference_value_problem,
)

logger = logging.getLogger(__name__)

# 六个简单技能文档化的结果键：answer 缺失（外部技能包 / 人工修过的
# 记录）时，通用兜底仍能取出正文，不让数据静默丢弃
_SIMPLE_SKILL_RESULT_KEYS = (
    "budget_advice",
    "packing_list",
    "checklist",
    "transport_advice",
    "safety_tips",
    "trip_notes",
)

_FENCE_OPEN_RE = re.compile(r"^( {0,3})(`{3,})(.*)$")
# 与 utils/session_markdown._MAX_BODY_LINES 同一口径（不能直接 import：
# session_markdown → stored_message → result_formatter 循环依赖）。导入的
# 50MB 级消息可能含数千万行：逐行 split + 正则会物化上千万个字符串
# （800 万行实测约 1s、峰值约 500MB），超过行数上限时原样返回。
_MAX_FENCE_SCAN_LINES = 200_000


def _balance_code_fences(text: str) -> str:
    """补齐未闭合的 Markdown 代码围栏，避免吞并后续智能体结果。

    同一轮多个技能结果以空行拼接：某个答案里未闭合的 ```（模型输出被
    截断在围栏内）会让后续结果在 Web / 历史渲染里全部变成代码。按块
    补齐后各块自闭合，也不改变任何公开契约。围栏行按 CommonMark 允许
    最多 3 个空格缩进。
    """
    if text.count("\n") > _MAX_FENCE_SCAN_LINES:
        return text
    open_ticks = 0
    for line in text.split("\n"):
        match = _FENCE_OPEN_RE.match(line)
        if not match:
            continue
        ticks = len(match.group(2))
        if open_ticks == 0:
            # CommonMark 反引号围栏的 info string 不能包含反引号：
            # 「```python``` 是写法」只是普通段落，按开围栏处理会追加
            # 一条闭合行，把这一行及其后结果吞进代码块。
            if "`" in match.group(3):
                continue
            open_ticks = ticks
        elif ticks >= open_ticks and not match.group(3).strip():
            open_ticks = 0
    if open_ticks:
        return text + "\n" + "`" * open_ticks
    return text


def normalize_missing_items(items: Any) -> list[str]:
    """把 missing_info 归一为非空字符串列表。

    模型偶发返回单个字符串 / null / 数字 / 包装对象；直接 str() 会把
    ``None`` / ``123`` 当「还需要补充」展示给用户。dict 条目取
    field / name / description，其余非字符串条目丢弃。
    """
    if isinstance(items, (str, dict)):
        items = [items]
    if not isinstance(items, (list, tuple)):
        return []
    normalized: list[str] = []
    for item in items:
        if isinstance(item, dict):
            text = str(
                item.get("field")
                or item.get("name")
                or item.get("description")
                or ""
            ).strip()
        elif isinstance(item, str):
            text = item.strip()
        else:
            continue
        if text:
            normalized.append(text)
    return normalized

_DISPLAY_NAMES = {
    "event_collection": "事项收集",
    "preference": "偏好管理",
    "itinerary_planning": "行程规划",
    "information_query": "信息查询",
    "rag_knowledge": "知识库查询",
    "memory_query": "记忆查询",
    "trip-budget": "预算建议",
    "packing-list": "行李清单",
    "travel-checklist": "行前检查清单",
    "local-transport": "市内交通建议",
    "safety-tips": "安全提醒",
    "trip-notes": "差旅贴士",
}

_PREF_NAMES = {
    "home_location": "常驻地",
    "transportation_preference": "交通偏好",
    "hotel_brands": "酒店偏好",
    "airlines": "航空公司偏好",
    "seat_preference": "座位偏好",
    "meal_preference": "餐食偏好",
    "food_preference": "美食偏好",
    "budget_level": "预算等级",
}


def display_name(agent_name: str) -> str:
    """智能体的中文显示名（大小写不敏感，覆盖已落库的旧混合大小写历史）。"""
    name = str(agent_name or "").strip().casefold()
    return _DISPLAY_NAMES.get(name, agent_name)


def preference_label(pref_type: str) -> str:
    """偏好类型的中文显示名（未知类型原样返回）。"""
    return _PREF_NAMES.get(pref_type, pref_type)


def normalize_results(result_data: Any) -> list[dict[str, Any]]:
    """编排结果的 results 归一到 dict 条目列表。

    Web / CLI 展示与历史消息渲染共用：旧版本编排、补充导入的备份或
    手工修过的记忆文件可能把 results 写成单个对象或标量——直接迭代
    dict 会得到键字符串、对标量调用 ``.get`` 会 AttributeError，整轮
    回答丢失或退化成占位文案。单个非空对象按一条结果处理，其它非法
    形状按无结果处理，列表里的非 dict 项跳过。
    """
    results = (
        result_data.get("results") if isinstance(result_data, dict) else None
    )
    if isinstance(results, dict):
        results = [results] if results else []
    elif not isinstance(results, list):
        results = []
    return [item for item in results if isinstance(item, dict)]


def _pref_value_text(value: Any) -> str:
    """偏好 / 事项字段的可读文本：列表逐项连接，不再输出 Python repr。"""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "、".join(
            text for text in (_pref_value_text(item) for item in value) if text
        )
    if isinstance(value, dict):
        rendered = []
        for key, item in value.items():
            text = _pref_value_text(item)
            if text:
                rendered.append(f"{key}：{text}")
        return "、".join(rendered)
    return str(value)


def result_to_markdown(result_data: dict[str, Any]) -> str:
    """把编排结果转换为 Markdown 文本。"""
    results = normalize_results(result_data)
    if not results:
        if result_data.get("status") == "no_agents":
            return "已记录您的需求。可以继续补充出发地、目的地、时间等信息，我来帮您规划行程。"
        return "未能获取有效结果，请重新描述您的需求。"

    blocks: list[str] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        # 历史 / 导入结果可能保存了混合大小写或技能目录名（Plan-Trip 等）：
        # 渲染分派按标准名精确匹配，不归一会整块退化成「已处理您的请求。」
        agent_name = canonical_agent_name(item.get("agent_name", ""))
        status = item.get("status")
        raw_data = item.get("data")
        data = raw_data
        if not isinstance(data, dict):
            # 智能体可能返回字符串 / 列表 / null：包一层，渲染器不再崩溃
            data = {"result": data}
        if status == "error":
            # 聚合结果里的 message 是编排层提取的失败原因（code 可能在
            # 嵌套的 results 里）；优先展示它，避免退化成「未知错误」。
            # data 不是对象时（技能直接返回错误文本 / 列表）原始值同样
            # 是可读的原因，不能因为包装成 {"result": ...} 就丢失。
            error = (
                item.get("message")
                or data.get("error")
                or data.get("message")
            )
            if not error and isinstance(raw_data, str) and raw_data.strip():
                error = raw_data.strip()
            elif not error and isinstance(raw_data, (list, tuple)):
                error = _pref_value_text(raw_data)
            if not error:
                error = "未知错误"
            error_block = f"> ⚠️ **{display_name(agent_name)}** 执行失败：{error}"
            # 错误文本来自上游响应，可能含换行与未闭合 ```：与成功块一样
            # 先平衡围栏，否则后续智能体结果会被整段吞进代码块
            blocks.append(_balance_code_fences(error_block))
            continue
        try:
            rendered = _render_agent(agent_name, data)
        except Exception as exc:  # noqa: BLE001 - 渲染失败不能让整轮回答 500
            # 不用 exc_info：Formatter 会从未脱敏异常对象重新格式化 traceback
            logger.warning(
                "渲染智能体结果失败: %s：%s", agent_name, redacted_exc_text(exc)
            )
            rendered = _fallback_text(data)
        if not rendered:
            # 已知渲染器对无法识别的载荷返回空字符串（非 dict 被包成
            # {"result": …} / 裸文本被包成 {"output": …}）：不兜底的话
            # 用户只看到「已处理您的请求。」，数据被静默丢弃
            rendered = _fallback_text(data)
        if rendered:
            blocks.append(_balance_code_fences(rendered))

    return "\n\n".join(blocks) if blocks else "已处理您的请求。"


def _fallback_text(data: Any) -> str:
    """渲染器无法处理该结构时的兜底：尽量取出可读文本。"""
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        for key in (
            "answer",
            "content",
            "message",
            "summary",
            "text",
            "output",
            *_SIMPLE_SKILL_RESULT_KEYS,
        ):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return ""


_DAY_KEY_RE = re.compile(r"(?:day\s*|第\s*)?(\d+)\s*(?:天|日)?", re.IGNORECASE)


def _day_key_sort(item: object) -> tuple[int, int, str]:
    """字典形态 daily_plans 的日历序键（与校验层 ``_day_key`` 同口径）。

    数字 / Day N / 第N天按数值排序，避免字符串序把第 10 天排到第 2 天
    前面；非数字键（ISO 日期、morning 等标签）保持字符串序。
    """
    text = str(item).strip()
    match = _DAY_KEY_RE.fullmatch(text)
    if match:
        return (0, int(match.group(1)), "")
    return (1, 0, text)


def ordered_daily_plans(itinerary: Any) -> list[tuple[str, Any]]:
    """每日计划的有序 (日键, 计划) 列表，保留字典形态的日键。

    模型 / 历史数据常把 daily_plans 写成 ``{"第1天": {...}}``：只取
    values() 会丢弃日号（全部渲染成「第 ? 天」）并按 JSON 插入序展示。
    字典形态按校验层同一日历序排序；键对应值是活动列表 / 文本时包装成
    当天的 activities，数值型日键回填 day 字段。列表形态保持原顺序，
    日键为空串。
    """
    plans = itinerary.get("daily_plans") if isinstance(itinerary, dict) else None
    if isinstance(plans, list):
        # null 槽位不是一天：渲染成「### None」会与校验层天数口径打架
        return [("", plan) for plan in plans if plan is not None]
    if not isinstance(plans, dict):
        return []
    ordered: list[tuple[str, Any]] = []
    for key in sorted(plans, key=_day_key_sort):
        value = plans[key]
        key_text = str(key).strip()
        plan = dict(value) if isinstance(value, dict) else {"activities": value}
        match = _DAY_KEY_RE.fullmatch(key_text)
        if plan.get("day") in (None, "") and match:
            plan["day"] = int(match.group(1))
        if not plan.get("date") and key_text and not match:
            # ISO 日期 / 标签型日键：作为当日日期展示，不能静默丢弃
            plan["date"] = key_text
        ordered.append((key_text, plan))
    return ordered


def _render_itinerary(itinerary: Any) -> str:
    if isinstance(itinerary, str):
        return f"## ✈️ 行程规划\n\n{itinerary}"
    if not isinstance(itinerary, dict):
        return f"## ✈️ 行程规划\n\n{itinerary}"
    lines = [f"## ✈️ {itinerary.get('title') or '行程规划'}"]
    if itinerary.get("duration"):
        lines.append(f"**时长**：{itinerary['duration']}")
    if itinerary.get("route"):
        lines.append(f"**路线**：{_pref_value_text(itinerary['route'])}")

    for _key, day_plan in ordered_daily_plans(itinerary):
        lines.append("")
        if not isinstance(day_plan, dict):
            lines.append(f"### {day_plan}")
            continue
        day = day_plan.get("day")
        heading = f"### 第 {'?' if day is None else day} 天"
        date_text = _pref_value_text(day_plan.get("date"))
        city_text = _pref_value_text(day_plan.get("city"))
        extra = " · ".join(text for text in (date_text, city_text) if text)
        if extra:
            heading += f"（{extra}）"
        lines.append(heading)
        theme = _pref_value_text(day_plan.get("theme"))
        if theme:
            lines.append(f"**主题**：{theme}")
        # 与校验层同一归一：schedule / 安排 / 计划 键与时间区间键字典都要
        # 渲染出来，否则校验通过的行在用户侧只看到「第 N 天」空标题
        activities = day_activities(
            day_plan, RENDER_ACTIVITY_KEYS, keep_raw=True
        )
        for slot in activities:
            if not isinstance(slot, dict):
                lines.append(f"- {slot}")
                continue
            time_text = slot.get("time") or ""
            activity = (
                slot.get("activity")
                or slot.get("location")
                or slot.get("title")
                or slot.get("name")
                or slot.get("place")
                or ""
            )
            description = slot.get("description", "")
            transport = slot.get("transport", "")
            line = f"- **{time_text}** {activity}".strip()
            if description:
                line += f"：{description}"
            if transport:
                line += f"（🚇 {transport}）"
            lines.append(line)
        meals = day_plan.get("meals") or {}
        if meals and not isinstance(meals, dict):
            # 模型偶尔把餐食写成列表 / 字符串：按原文展示，不能整块丢弃
            lines.append(f"- 🍽️ {_pref_value_text(meals)}")
            meals = {}
        if meals.get("lunch"):
            lines.append(f"- 🍜 午餐：{meals['lunch']}")
        if meals.get("dinner"):
            lines.append(f"- 🍽️ 晚餐：{meals['dinner']}")

    notes = itinerary.get("notes") or []
    if isinstance(notes, str):
        notes = [notes]
    elif isinstance(notes, dict):
        notes = [_pref_value_text(notes)]
    if not isinstance(notes, list):
        notes = []
    if notes:
        lines.append("")
        lines.append("### 📌 注意事项")
        for note in notes:
            lines.append(f"- {_pref_value_text(note)}")
    budget_text = _pref_value_text(itinerary.get("estimated_budget"))
    if budget_text:
        lines.append("")
        lines.append(f"**预估预算**：{budget_text}")
    return "\n".join(lines)


def _render_plan_validation_warning(validation: object) -> str:
    """行程未通过五项校验时给用户的可见提示（实时回复 / CLI / 历史同一路径）。"""
    if not isinstance(validation, dict) or validation.get("passed") is not False:
        return ""
    lines = ["", "### ⚠️ 未通过行程校验"]
    issues = validation.get("issues")
    if isinstance(issues, list):
        for issue in issues[:8]:
            if isinstance(issue, dict):
                message = str(issue.get("message") or issue.get("code") or "").strip()
            else:
                message = str(issue).strip()
            if message:
                lines.append(f"- {message}")
    if len(lines) == 2:
        lines.append("- 行程未满足用户约束，请核对后再出行。")
    return "\n".join(lines)


def rag_source_extracts(data: Any) -> tuple[list[str], list[str]]:
    """RAG 结果的参考来源 / 参考片段，按文档序号一一对应。

    来源名回退顺序 parent_doc → title → category → ``#id``：面板新增的
    知识只有内容与可选分类，没有文件名/标题；不回退会让来源列表缺项、
    与片段错位。CLI 实时问答与 Markdown（Web / 历史 / 导出）共用，
    保证同一结果在两处展示的来源与片段集合一致。
    """
    documents = data.get("retrieved_documents") if isinstance(data, dict) else None
    if not isinstance(documents, list):
        return [], []
    doc_names: list[str] = []
    snippets: list[str] = []
    for index, document in enumerate(documents[:3], 1):
        if not isinstance(document, dict):
            continue
        metadata = document.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        doc_name = (
            metadata.get("parent_doc")
            or metadata.get("title")
            or metadata.get("category")
        )
        if not doc_name and document.get("id") is not None:
            doc_name = f"#{document['id']}"
        if doc_name:
            # 每个文档序号都产生一条来源行：按来源名去重会让同名来源被
            # 合并，片段序号在来源列表里找不到对应行（生产路径检索侧已按
            # group 折叠多分片，这里无需再去重）
            doc_names.append(f"{index}. {doc_name}")
        excerpt = " ".join(str(document.get("content") or "").split())
        if excerpt:
            if len(excerpt) > 140:
                excerpt = excerpt[:140] + "…"
            snippets.append(f"{index}. {excerpt}")
    return doc_names, snippets


def _render_agent(agent_name: str, data: dict[str, Any]) -> str:
    if agent_name == "itinerary_planning":
        nested_payload = data.get("data")
        plan_nested = nested_payload if isinstance(nested_payload, dict) else {}
        itinerary = data.get("itinerary") or plan_nested.get("itinerary")
        if itinerary:
            # validation 可能挂在顶层或 data.data 里（与 itinerary 同一口径）
            validation = data.get("validation") or plan_nested.get("validation")
            text = _render_itinerary(itinerary) + _render_plan_validation_warning(
                validation
            )
            # 旅程规划模型同样会在顶层给 missing_info（SKILL.md 契约）：
            # 只调度行程规划的轮次里，补充提示不能在所有出口丢失
            missing = normalize_missing_items(
                data.get("missing_info") or plan_nested.get("missing_info") or []
            )
            if missing:
                text += "\n\n💡 还需要补充：" + "、".join(missing)
            return text
        if data.get("error"):
            return f"> ⚠️ 行程规划：{data['error']}"
        return ""

    if agent_name == "preference":
        preferences = data.get("preferences")
        if preferences is None and isinstance(data.get("data"), dict):
            # 与落库 / 上下文合并同一口径：兼容 {"data": {"preferences": ...}}
            # 的嵌套形状（此前只在持久化侧解包，回显退化为「已处理您的请求」）
            preferences = data["data"].get("preferences")
        # 包裹层 {"preferences": {...}} 可能再包一层旧格式 {type: value}
        # 字典：先解包再归类，否则内层字典被外层吞掉，落库成功但回显
        # 退化成占位文案（_extract_preferences_payload 已按同一解包口径写入）
        for _ in range(2):
            if isinstance(preferences, dict) and isinstance(
                preferences.get("preferences"), (list, dict)
            ):
                preferences = preferences["preferences"]
            else:
                break
        legacy_preferences: dict[str, Any] | None = None
        if isinstance(preferences, dict):
            if "type" in preferences and "value" in preferences:
                # 模型常见的单对象偏差 {"type": ..., "value": ..., "action": ...}：
                # 落库侧 _extract_preferences_payload 会把它包成一条偏好，
                # 回显必须同一口径（此前渲染出 type/value/action 三条假偏好）
                preferences = [preferences]
            else:
                # 旧格式：{type: value} 的偏好字典（历史模型输出）。此前按
                # 嵌套列表解包，dict 没有 "preferences" 键时渲染成空
                legacy_preferences = preferences
                preferences = None
        if legacy_preferences:
            lines = ["### ✅ 已更新偏好"]
            for pref_type, value in legacy_preferences.items():
                # 与落库路径同一口径：含 "/" / 超长 / 非字符串的键不会写入
                # 长期记忆，回显不能宣称「已更新」；空值（""/[]/None）同理
                if (
                    pref_type in EXPLANATORY_PREF_KEYS
                    or not has_preference_value(value)
                    or not is_manageable_pref_type(pref_type)
                    or preference_value_problem(value) is not None
                ):
                    # 序列化超限（>10000 字符）的值落库侧会跳过：回显同样
                    # 不能宣称「已更新」，也不把超长值塞进回复
                    continue
                name = preference_label(pref_type)
                lines.append(f"- {name} **设置为** {_pref_value_text(value)}")
            if len(lines) > 1:
                return "\n".join(lines)
            # 全部条目都被过滤（不可管理键 / 空值）：有兜底 message 时用它
            # （渲染器「降级展示」契约），否则交给外层占位
            message = data.get("message")
            return str(message) if isinstance(message, str) and message else ""
        if isinstance(preferences, list) and preferences:
            lines = ["### ✅ 已更新偏好"]
            for pref in preferences:
                if not isinstance(pref, dict):
                    continue
                pref_type = pref.get("type", "")
                value = pref.get("value", "")
                if str(pref_type).strip() in EXPLANATORY_PREF_KEYS:
                    # 说明性条目（note / summary / status）不是偏好，落库侧
                    # 已按同一口径过滤，回显不能宣称「已更新」
                    continue
                if not is_manageable_pref_type(pref_type):
                    # 落库侧会跳过的键（不可哈希 / 含 "/" / 超长）不回显
                    continue
                if preference_value_problem(value) is not None:
                    # 序列化超限同样不会写入长期记忆（_apply_single_preference
                    # 跳过），回显不能宣称「已更新」
                    continue
                # 与落库路径一致的 action 变体（Append / add / 追加）
                action_raw = str(pref.get("action") or "replace").strip().lower()
                action = "追加" if action_raw in {"append", "add", "追加"} else "设置为"
                name = preference_label(pref_type)
                text_value = _pref_value_text(value)
                if not pref_type or not text_value:
                    # 与落库路径一致：null / 空值不会写入偏好，回显同样跳过
                    # （否则出现「已更新偏好 设置为 None」但实际未保存）
                    continue
                lines.append(f"- {name} **{action}** {text_value}")
            if len(lines) > 1:
                return "\n".join(lines)
            message = data.get("message")
            return str(message) if isinstance(message, str) and message else ""
        return ""

    if agent_name == "event_collection":
        fields = [
            ("origin", "出发地"),
            ("destination", "目的地"),
            ("start_date", "出发日期"),
            ("end_date", "返程日期"),
            ("trip_purpose", "出行目的"),
        ]
        raw_nested = data.get("data")
        nested: dict[Any, Any] = raw_nested if isinstance(raw_nested, dict) else {}
        parts = []
        for key, label in fields:
            value = data.get(key) or nested.get(key)
            if value:
                parts.append(f"- {label}：{_pref_value_text(value)}")
        missing = normalize_missing_items(
            data.get("missing_info") or nested.get("missing_info") or []
        )
        if parts:
            text = "### ✅ 已收集行程信息\n" + "\n".join(parts)
            if missing:
                text += "\n\n💡 还需要补充：" + "、".join(missing)
            return text
        if missing:
            return "💡 还需要补充：" + "、".join(missing)
        return ""

    if agent_name == "information_query":
        results: Any = data.get("results")
        if not isinstance(results, dict):
            nested_results = data.get("data")
            if isinstance(nested_results, dict) and isinstance(
                nested_results.get("results"), dict
            ):
                # 与 CLI 同一兜底：旧备份 / 导入结果可能再包一层 {"data": {...}}
                results = nested_results["results"]
            else:
                results = data
        summary = results.get("summary") or results.get("message") or results.get("error")
        if not summary:
            return ""
        text = str(summary)
        sources = results.get("sources") or []
        if not isinstance(sources, list):
            # 历史 / 导入消息里 sources 可能是 dict 或字符串：直接切片会
            # 抛 KeyError（整段答案被兜底成占位）或按字符生成假来源。
            # 与 CLI 同一口径，非列表一律忽略。
            sources = []
        if sources:
            lines = [text, "", "**参考来源**"]
            for index, source in enumerate(sources[:3], 1):
                url = source.get("url", "") if isinstance(source, dict) else str(source)
                lines.append(f"{index}. {url}")
            text = "\n".join(lines)
        return text

    if agent_name == "rag_knowledge":
        payload: Any = data
        if not (data.get("answer") or data.get("content")):
            nested_payload = data.get("data")
            if isinstance(nested_payload, dict):
                # 与 CLI 同一兜底：历史 / 导入结果可能再包一层 {"data": {...}}
                payload = nested_payload
        answer = payload.get("answer") or payload.get("content")
        if not answer:
            return ""
        text = str(answer)
        doc_names, snippets = rag_source_extracts(payload)
        if doc_names:
            text += "\n\n**参考来源**"
            for doc_name in doc_names:
                text += f"\n{doc_name}"
        if snippets:
            text += "\n\n**参考片段**"
            for snippet in snippets:
                text += f"\n\n> {snippet}"
        return text

    if agent_name == "memory_query":
        answer = data.get("answer") or data.get("result") or data.get("content")
        return str(answer) if answer else ""

    # 通用兜底：按常见字段名取文本
    for key in (
        "answer",
        "content",
        "result",
        "message",
        "summary",
        "text",
        "description",
        "output",
        *_SIMPLE_SKILL_RESULT_KEYS,
    ):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""
