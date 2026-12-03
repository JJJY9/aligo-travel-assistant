"""
事项收集智能体
职责：收集用户的出发地/事项地点/事项时间/返程地

核心功能：
- 提取出发地、目的地、时间、返程地等基础信息
- 识别缺失信息并提示
"""
import json
import logging
import os
import re
import sys
from typing import Any

from agentscope.agent import AgentBase
from agentscope.message import Msg

# Add project root to sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../..")))

from utils.access_log import _safe_log_text
from utils.invisible_text import has_visible_content
from utils.llm_resilience import (
    is_permanent_llm_error,
    is_retriable_error,
    provider_error_from_completion_text,
)
from utils.log_redact import redact_paths
from utils.preference_values import neutralize_prompt_text
from utils.prompt_safety import bounded_prompt_text
from utils.user_query import extract_user_query
from utils.json_parser import (
    decode_json_array_at,
    extract_json_from_async_response,
    has_unclosed_json_object,
    iter_json_object_spans_with_repair,
    json_array_start,
)

logger = logging.getLogger(__name__)

# 形如「提取结果」的字段（任一命中即视为结果形状的对象）。data 只作为
# 包装键参与识别，不参与「实质结果」打分
_RESULT_KEYS = (
    "missing_info",
    "extracted_count",
    "destination",
    "origin",
    "start_date",
    "end_date",
    "duration_days",
    "return_location",
    "trip_purpose",
    "summary",
    "data",
)

_EVENT_FIELDS = tuple(key for key in _RESULT_KEYS if key != "data")

# 实质提取字段：尾注小对象（只含 summary / missing_info 等元信息）不含
# 其中任何有值字段，不能顶掉前面的完整提取结果
_CORE_FIELDS = (
    "origin",
    "destination",
    "start_date",
    "end_date",
    "duration_days",
    "return_location",
    "trip_purpose",
)

# 中文 / 斜杠 / 点号写法：模型偶发不遵循 ISO 要求，原样落库会被下游
# 日期归一判成非法，整条行程静默不建档
_DATE_TEXT_RE = re.compile(
    r"^(\d{4})\s*[年/.\-]\s*(\d{1,2})\s*[月/.\-]\s*(\d{1,2})\s*日?$"
)

# prompt 输出示例使用哨兵占位值：模型逐字 / 部分回显示例时不可能产出
# 可落库的真实城市与日期（旧示例是「北京 / 2026-02-27」，无标签回显会被
# 当成真实提取写进行程台账）
_PROMPT_EXAMPLE_EVENT = {
    "origin": "出发城市",
    "destination": "目的城市",
    "start_date": "YYYY-MM-DD",
    "end_date": "YYYY-MM-DD",
    "duration_days": None,
    "return_location": None,
    "trip_purpose": "出行目的",
    "missing_info": [],
    "extracted_count": None,
    "summary": "一句话摘要",
}
# 参与回显判定的实质字段（missing_info / extracted_count 是空模板值，
# 不能用于区分真实结果）
_PROMPT_ECHO_FIELDS = (
    "origin",
    "destination",
    "start_date",
    "end_date",
    "trip_purpose",
    "summary",
)


def _has_event_value(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        # 仅零宽 / 控制字符的「目的地」与空白同样视为未提供
        return has_visible_content(value)
    if isinstance(value, (list, tuple, dict)):
        return bool(value)
    return True


def _plan_score(obj: dict) -> int:
    """结果对象的实质字段数量（区分正式结果与尾注元信息对象）。"""
    return sum(1 for key in _CORE_FIELDS if _has_event_value(obj.get(key)))


def _missing_item_text(item: object) -> str:
    """取 missing_info 条目的可读文本：字符串 / 字段对象 / 映射 dict 键。

    与 utils/result_formatter.normalize_missing_items 同口径（field / name /
    description），并兼容 ``{"出发地": "未提供"}`` 这类裸映射。
    """
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        for key in ("field", "name", "description"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for key in item:
            if isinstance(key, str) and key.strip():
                return key.strip()
    return ""


def _is_explicit_empty(obj: dict) -> bool:
    """显式「没有提取到信息」的结果：extracted_count == 0，或（计数缺失、
    没有任何核心字段、missing_info 非空）。

    注意把「附在完整结果之后的元信息尾注」（missing_info 非空但
    extracted_count > 0）排除在外：那是补充说明，不是否决提取结果。
    """
    count = obj.get("extracted_count")
    if isinstance(count, int) and not isinstance(count, bool):
        return count == 0
    if _plan_score(obj) > 0:
        return False
    # result_formatter / CLI 都兼容字符串、字段对象与映射 dict 形态
    missing = obj.get("missing_info")
    if isinstance(missing, (str, dict)):
        missing = [missing]
    if not isinstance(missing, (list, tuple)):
        return False
    return any(_missing_item_text(item) for item in missing)


def _is_counted_empty(obj: dict) -> bool:
    """带计数（extracted_count == 0）的显式空结果。

    兼容模型的数字类写法：0 / 0.0 / "0" / "0.0"。"""
    count = obj.get("extracted_count")
    if isinstance(count, bool):
        return False
    if isinstance(count, int):
        return count == 0
    if isinstance(count, float):
        return count == 0.0
    if isinstance(count, str):
        return count.strip() in ("0", "0.0")
    return False


def _has_full_event_schema(obj: dict) -> bool:
    """结果对象是否带完整字段表（所有核心字段键都存在，值可为 null）。

    prompt 要求「对应字段设为 null」，模型按此输出的「信息不足」终稿
    带全套字段且 missing_info 非空——与本轮结果同形，是最终表态。
    """
    return all(key in obj for key in _CORE_FIELDS)


def _has_missing_declaration(obj: dict) -> bool:
    missing = obj.get("missing_info")
    if isinstance(missing, (str, dict)):
        missing = [missing]
    if not isinstance(missing, (list, tuple)):
        return False
    return any(_missing_item_text(item) for item in missing)


def _sanitize_empty(obj: dict) -> dict:
    """权威空结果若沿用模板的非空字段，置空核心字段后再返回——避免下游
    据 destination / start_date 把模板残留写成行程。"""
    sanitized = dict(obj)
    for key in _CORE_FIELDS:
        sanitized[key] = None
    return sanitized


def _is_authoritative_empty(obj: dict) -> bool:
    """形状上可确定「本轮最终表态：没有提取到信息」的空结果：带计数
    （extracted_count == 0），或字段表完整、没有任何核心字段有值且声明了
    缺失信息（全 null 终稿——模型可能沿用示例模板的非零计数，不能因
    计数短路漏判）。无计数、不完整字段表的局部 missing_info 尾注不在
    其列，按补充说明处理（保留更早的完整提取）。"""
    if _is_counted_empty(obj):
        return True
    return (
        _has_full_event_schema(obj)
        and _plan_score(obj) == 0
        and _has_missing_declaration(obj)
    )


# 候选标签：取候选前最后一个非空、非围栏行；行内只允许「一个短语」（可带
# 引导词「以下是/本次」等），剔除加粗 / 标题 / 方括号装饰。示例短语按前缀
# 识别（示例、示例1、示例（北京行程）、输出示例…），叙述句不算。
_EXAMPLE_LABELS = frozenset(
    {"输出示例", "输出样例", "格式示例", "示例输出", "以下示例", "举例如下", "比如", "输出格式示例"}
)
_SUPPLEMENT_LABELS = frozenset(
    {
        "补充",
        "补充说明",
        "补充信息",
        "补充内容",
        "补充事项",
        "补充结果",
        "补充行程",
        "补充安排",
        "尾注",
        "备注",
        "备注说明",
        "附注",
        "注",
        "注释",
        "提示",
        "温馨提示",
        "友情提示",
        "小贴士",
        "贴士",
        "注意",
        "注意事项",
        "说明",
        "须知",
    }
)
_LEAD_INS = ("以下是", "以下为", "下面是", "如下是", "这里是", "这是", "本次")


_PAREN_GROUP_RE = re.compile(r"（[^（）]*）|\([^()]*\)")
_PAREN_EXAMPLE = frozenset(
    {
        "示例",
        "例如",
        "样例",
        "示例输出",
        "示例结果",
        "示例格式",
        "输出示例",
        "严格JSON",
        "严格json",
        "JSON",
        "json",
    }
)
# 括号示例标记允许的「括号外短语」：结果类短标签（「结果（示例）：」）
_PAREN_EXAMPLE_OUTER = frozenset(
    {
        "结果",
        "正式结果",
        "最终结果",
        "结果如下",
        "提取结果",
        "偏好",
        "偏好结果",
        "输出结果",
        "输出格式",
        "格式",
        "行程",
        "行程结果",
        "规划",
        "规划结果",
        "事项",
        "事项结果",
    }
)


_EXAMPLE_WORDS = (
    "示例",
    "例如",
    "样例",
    "比如",
    "以下示例",
    "举例如下",
    "输出格式示例",
)


def _colon_example_marker(line: str) -> bool:
    """「示例：北京行程」式短标签：冒号前短语是示例词、冒号后是短描述。

    括号组先整体剔除（「示例：北京3日游（2.27-3.1）」）；冒号后允许
    逗号分隔的短枚举（「示例：北京，上海」）。带叙述词（真实 / 正式 /
    结果 / 如下 / 实际）或超长分句的行是说明文字，不算示例标签。"""
    without_groups = line
    while True:
        stripped = _PAREN_GROUP_RE.sub("", without_groups)
        if stripped == without_groups:
            break
        without_groups = stripped
    decoration_free = re.sub(r"[#*`【】\[\]（）>\-•\s]", "", without_groups)
    parts = [
        part
        for part in re.split(r"[:：=]", decoration_free.rstrip(":：="))
        if part
    ]
    if not parts or parts[0] not in _EXAMPLE_WORDS:
        return False
    rest = parts[1:]
    if not rest:
        return True
    if len(rest) > 1:
        return False
    tail = rest[0]
    if any(word in tail for word in ("真实", "正式", "结果", "如下", "实际")):
        return False
    if any(ch in tail for ch in "。；、！？;!?…"):
        return False
    segments = [seg for seg in re.split(r"[，,]+", tail) if seg]
    if not segments:
        return False
    return all(len(seg) <= 8 for seg in segments)


def _paren_example_marker(line: str) -> bool:
    """括号里自称示例的短标签（「结果（示例）：」「（示例）：」）。

    去掉括号组后剩余文本不含句子标点（叙述句不算），且某个括号组的
    内容精确命中示例短语——「按照（示例）格式，结果如下：」不算示例。"""
    outside = _PAREN_GROUP_RE.sub("", line)
    if any(ch in outside for ch in "，。；、！？,;!?…"):
        return False
    outside_clean = re.sub(r"[#*`【】\[\]（）>\-•\s:：=]", "", outside)
    changed = True
    while changed:
        changed = False
        for lead in _LEAD_INS:
            if outside_clean.startswith(lead) and len(outside_clean) > len(lead):
                outside_clean = outside_clean[len(lead):]
                changed = True
                break
    if outside_clean and outside_clean not in _PAREN_EXAMPLE_OUTER:
        # 括号外还有叙述性文字（「按照（示例）格式如下：」）：不是短标签
        return False
    for group in _PAREN_GROUP_RE.findall(line):
        content = re.sub(r"[#*`【】\[\]（）>\-•\s:：=]", "", group[1:-1])
        if content in _PAREN_EXAMPLE:
            return True
    return False


def _event_label_phrase(label: str) -> str | None:
    line = ""
    for item in label.splitlines():
        cleaned = re.sub(r"```+\s*\w*\s*$", "", item).strip()
        if cleaned:
            line = cleaned
    if not line:
        return None
    cleaned_line = line
    while True:
        stripped = _PAREN_GROUP_RE.sub("", cleaned_line)
        if stripped == cleaned_line:
            break
        cleaned_line = stripped
    if not re.sub(r"[#*`【】\[\]（）>\-•\s:：=]", "", cleaned_line):
        # 整行就是括号里的标签（「（尾注）：」「(示例)：」）：取括号内容
        match = _PAREN_GROUP_RE.search(line)
        if match:
            cleaned_line = match.group(0)[1:-1]
    decoration_free = re.sub(r"[#*`【】\[\]（）>\-•\s]", "", cleaned_line)
    parts = [
        part
        for part in re.split(r"[:：=]", decoration_free.rstrip(":：="))
        if part
    ]
    if not parts:
        return None
    if any(part not in _LEAD_INS for part in parts[:-1]):
        # 行内还有其它短语（示例：正式结果、说明：…）：不是纯标签行
        return None
    phrase = parts[-1]
    changed = True
    while changed:
        changed = False
        for lead in _LEAD_INS:
            if phrase.startswith(lead) and len(phrase) > len(lead):
                phrase = phrase[len(lead):]
                changed = True
                break
    return phrase


_SENTENCE_PUNCT = "，。；、！？,;!?…"


def _is_example_phrase(phrase: str | None) -> bool:
    """示例短语的短标签约束：含句子标点的叙述句（「示例中的日期只是
    占位，真实结果如下」）不算示例标签。"""
    if not phrase:
        return False
    if any(ch in phrase for ch in _SENTENCE_PUNCT):
        return False
    if phrase in _EXAMPLE_LABELS:
        return True
    return len(phrase) <= 8 and phrase.startswith(("示例", "例如", "样例", "比如", "以下示例", "举例如下"))


def _event_label_is_example(label: str) -> bool:
    line = ""
    for item in label.splitlines():
        cleaned = re.sub(r"```+\s*\w*\s*$", "", item).strip()
        if cleaned:
            line = cleaned
    if line and (
        _paren_example_marker(line) or _colon_example_marker(line)
    ):
        return True
    return _is_example_phrase(_event_label_phrase(label))


def _event_label_has_supplement_lead(label: str) -> bool:
    """标签段最后一行是否以补充词开头（即使行内还有叙述文字）。

    典型触发：「注：若日期不同（例如 {"start_date": "2026-03-12"}）请说明」
    ——整行不是纯短语，``_event_label_phrase`` 返回 None，行内那个合法的
    尾注片段会被当成最新结果顶掉前面的完整抽取。这里只识别「补充词开头」
    的叙述式尾注；纯标签行由 ``_event_label_phrase`` 正常处理。
    """
    line = ""
    for item in label.splitlines():
        cleaned = re.sub(r"```+\s*\w*\s*$", "", item).strip()
        if cleaned:
            line = cleaned
    if not line:
        return False
    decoration_free = re.sub(r"[#*`【】\[\]（）>\-•\s]", "", line)
    head = re.split(r"[:：=]", decoration_free, maxsplit=1)[0]
    changed = True
    while changed:
        changed = False
        for lead in _LEAD_INS:
            if head.startswith(lead) and len(head) > len(lead):
                head = head[len(lead):]
                changed = True
                break
    return head in _SUPPLEMENT_LABELS


def _event_label_is_narrative_supplement(label: str) -> bool:
    """标签是否为「叙述式尾注」：补充词开头且行内还有叙述文字。

    与 plan-trip 的 ``_label_is_narrative_supplement`` 同口径。带
    「注：…例如 {…}」标签但字段齐全的对象仍会被当作实质候选、按位置
    压过正式的完整提取；纯标签行（「补充：」「说明：」）保留原有竞争
    语义，含「正式 / 最终」的标签行同样不降级。
    """
    line = ""
    for item in label.splitlines():
        cleaned = re.sub(r"```+\s*\w*\s*$", "", item).strip()
        if cleaned:
            line = cleaned
    if not line:
        return False
    decoration_free = re.sub(r"[#*`【】\[\]（）>\-•\s]", "", line)
    parts = [
        part
        for part in re.split(r"[:：=]", decoration_free.rstrip(":：="))
        if part
    ]
    if len(parts) < 2 or parts[0] not in _SUPPLEMENT_LABELS:
        return False
    if not any(part not in _LEAD_INS for part in parts[:-1]):
        return False
    return not any(
        word in line for word in ("正式", "最终", "终稿", "结果如下", "实际")
    )


def _decoded_array_at(text: str, index: int):
    """严格解析失败时按「括号配平 + 修复尾逗号 / 单引号」再试一次。

    返回 ``(value, end)``；无法修复时返回 ``(None, None)``。修复实现见
    :func:`utils.json_parser.decode_json_array_at`（字符串感知，不会改写
    值里的撇号 / ",]" 字面量）。"""
    return decode_json_array_at(text, index)


def _iter_array_spans(text: str):
    index = text.find("[")
    while index != -1:
        value, end = _decoded_array_at(text, index)
        if value is None:
            index = text.find("[", index + 1)
            continue
        if isinstance(value, list):
            yield index, end
        index = text.find("[", max(end, index + 1))


def _inside_example_array(text: str, start: int) -> bool:
    """对象位于带「示例：」标签的 JSON 数组内：继承示例标记（数组换行
    书写时「[」行会吞掉元素的标签）。"""
    for array_start, array_end in _iter_array_spans(text):
        if array_start < start < array_end:
            return _event_label_is_example(text[:array_start])
    return False


# missing_info 条目 → 提取字段：用于判断「信息不足」声明与实质提取是否矛盾
# （缺的字段恰恰是提取里已有值的字段 = 示例回显之后的终态，空结果才可信；
# 缺的是提取里本来就没有的字段 = 补充说明，保留提取）。
# missing_info 条目 → 提取字段：只有「字段名精确短语」才算字段级缺失声明。
# 「目的地具体地址」「出发地交通方式」这类细化说明包含关键词但不是缺该
# 字段，不能判矛盾（子串匹配会把合法提取整份清空）。
_MISSING_FIELD_EXACT: dict[str, tuple[str, ...]] = {
    "出发地": ("origin",),
    "出发城市": ("origin",),
    "起点": ("origin",),
    "目的地": ("destination",),
    "目的城市": ("destination",),
    "终点": ("destination",),
    "出发日期": ("start_date",),
    "开始日期": ("start_date",),
    "出行日期": ("start_date",),
    "行程日期": ("start_date",),
    "返程地": ("return_location",),
    "返回地": ("return_location",),
    "回程地": ("return_location",),
    "返程日期": ("end_date",),
    "回程日期": ("end_date",),
    "返回日期": ("end_date",),
    "结束日期": ("end_date",),
    "天数": ("duration_days",),
    "时长": ("duration_days",),
    "事由": ("trip_purpose",),
    "目的": ("trip_purpose",),
    "所有信息": _CORE_FIELDS,
    "全部信息": _CORE_FIELDS,
    "全部字段": _CORE_FIELDS,
    "所有字段": _CORE_FIELDS,
    "必要信息": _CORE_FIELDS,
    "关键信息": _CORE_FIELDS,
}


_MISSING_STRIP_HEAD = (
    "缺少",
    "未提供",
    "未填写",
    "未给出",
    "没有提供",
    "无法确定",
    "无法确认",
    "无法得知",
    "无法明确",
    "不能确定",
    "未能确定",
    "未确定",
    "不确定",
    "缺",
    "暂无",
    "无",
)
_MISSING_STRIP_TAIL = (
    "未知",
    "未提供",
    "未填写",
    "待确认",
    "待定",
    "不清楚",
    "不明确",
    "不详",
    "不确定",
    "待核实",
)


def _normalize_missing_item(text: str) -> str:
    """「缺少出发地 / 出发地未知」等常见表述剥掉功能词后回到字段名。"""
    cleaned = re.sub(r"[\s。.!！?？]", "", text)
    changed = True
    while changed:
        changed = False
        for word in _MISSING_STRIP_HEAD:
            if cleaned.startswith(word) and len(cleaned) > len(word):
                cleaned = cleaned[len(word):]
                changed = True
                break
        for word in _MISSING_STRIP_TAIL:
            if cleaned.endswith(word) and len(cleaned) > len(word):
                cleaned = cleaned[: -len(word)]
                changed = True
                break
    return cleaned


def _missing_contradicts_substantive(
    missing_items: list[Any] | str | dict, substantive: dict
) -> bool:
    """缺失声明与提取内容是否矛盾：条目剥功能词后按字段名精确短语映射。"""
    if isinstance(missing_items, (str, dict)):
        missing_items = [missing_items]
    elif not isinstance(missing_items, (list, tuple)):
        # 标量 missing_info（true / 数字）：按无缺失声明处理
        return False
    for item in missing_items:
        text = _missing_item_text(item)
        if not text:
            continue
        fields = _MISSING_FIELD_EXACT.get(_normalize_missing_item(text))
        if not fields:
            continue
        if any(_has_event_value(substantive.get(field)) for field in fields):
            return True
    return False


def _normalize_event_date(text: str) -> str | None:
    """中文 / 斜杠日期归一为 ISO；非法日历日返回 None（字段置 null）。"""
    from utils.entity_normalize import strip_clock_suffix

    # 带时间的日期（2026-12-1 09:00 / 2026年12月1日 09:00）先剥离时间段：
    # 不剥离时未补零日号会被下面的 index-10 守卫误判为多一位日号
    text = strip_clock_suffix(text)
    match = _DATE_TEXT_RE.fullmatch(text)
    if match:
        year, month, day = (int(part) for part in match.groups())
        try:
            from datetime import date

            return date(year, month, day).isoformat()
        except ValueError:
            return None
    # 与 entity_normalize._parse_iso 同口径：末尾紧跟数字的串
    # （2026-11-100）是写错位的日期，strptime(text[:10]) 会把它静默
    # 改写成 10 号
    if len(text) > 10 and text[10].isdigit():
        return None
    try:
        from datetime import datetime

        return datetime.strptime(text[:10], "%Y-%m-%d").date().isoformat()
    except ValueError:
        pass
    # 「2026年3月4号 / 3月4号 / 2.27 / 下周一 / 明天」：与规划侧
    # entity_normalize.normalize_date 同口径——规划能解析、落库端
    # _trip_date 只认 ISO，不归一会让整条行程被静默丢弃
    from utils.clock import today as clock_today
    from utils.entity_normalize import normalize_date

    normalized = normalize_date(text, clock_today())
    if normalized:
        return normalized
    # 看起来像日期却解析失败（2026年2月30号 / 2.30）：置 null；纯非日期
    # 文本（「下个月再看」等）原样保留，维持旧语义
    if re.fullmatch(
        r"(?:\d{4}\s*[年/.\-]\s*)?\d{1,2}\s*[月/.\-]\s*\d{1,2}\s*[日号]?", text
    ):
        return None
    return text


def _normalize_result_dates(result: dict) -> dict:
    # 起止都是字符串时先按区间整体解析：逐字段 normalize_date 会让无年份
    # 月日独立顺延，「11月28号到12月2号」被反转成明年；只有一侧带年份时
    # 也要用显式年份锚定另一侧
    start = result.get("start_date")
    end = result.get("end_date")
    if isinstance(start, str) and isinstance(end, str):
        from utils.entity_normalize import normalize_event_range

        pair = normalize_event_range(start, end)
        if pair is not None:
            result["start_date"], result["end_date"] = pair
            return result
    for key in ("start_date", "end_date"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            result[key] = _normalize_event_date(value.strip())
    return result


def _is_prompt_example_echo(obj: dict) -> bool:
    """候选是否逐字回显 prompt 输出示例（所有实质字段都是哨兵占位值）。"""
    present = [
        key for key in _PROMPT_ECHO_FIELDS if _has_event_value(obj.get(key))
    ]
    if len(present) < 2:
        return False
    return all(
        obj.get(key) == _PROMPT_EXAMPLE_EVENT[key] for key in present
    )


def _strip_prompt_placeholders(result: dict) -> bool:
    """部分回显时把哨兵占位字段置空；返回是否改动过。"""
    stripped = False
    for key in _PROMPT_ECHO_FIELDS:
        if result.get(key) == _PROMPT_EXAMPLE_EVENT[key]:
            result[key] = None
            stripped = True
    return stripped



def _unwrap_result(obj: object) -> dict | None:
    """取出事项结果对象；兼容 ``{"data": {提取字段...}}`` 包装。"""
    if not isinstance(obj, dict):
        return None
    data = obj.get("data")
    candidate = (
        data
        if isinstance(data, dict)
        and any(key in data for key in _EVENT_FIELDS)
        else obj
    )
    if any(key in candidate for key in _EVENT_FIELDS):
        return candidate
    return None


def _top_level_array_has_multiple_results(text: str) -> bool:
    """顶层 JSON 数组里是否含多个实质事项对象。

    模型偶尔把结果写成数组（``[{...}, {...}]``）：对象扫描会把每个元素
    都当候选、按位置只保留最后一个，其余事项被静默丢弃，技能却仍报
    success。单元素数组与 ``[结果, 尾注]`` 维持现有容错，不受影响。
    """
    start = json_array_start(text)
    if start is None:
        return False
    value, _end = decode_json_array_at(text, start)
    if not isinstance(value, list):
        return False
    substantive = 0
    for item in value:
        candidate = _unwrap_result(item)
        if candidate is not None and _plan_score(candidate) > 0:
            substantive += 1
    return substantive > 1


def _sequential_objects_have_multiple_results(text: str) -> bool:
    """顺序出现的多个未标注完整事项对象是否无法确定单一提取。

    对象扫描按位置只保留最后一个：模型用两个顺序对象输出两个事项时，
    前一个的行目的地 / 日期被静默丢弃，技能却仍报 success——与数组守卫
    「宁可报错也不静默丢事项」的口径矛盾。只统计未带示例 / 补充标签、
    且目的地与出发日期都齐全的实质对象，避免把局部尾注误判成第二个事项。
    """
    events: set[tuple[str, str]] = set()
    spans: list[tuple[int, int, dict]] = []
    prev_end = 0
    for start, value, end, _looks_like in iter_json_object_spans_with_repair(text):
        if value is None:
            if isinstance(end, int):
                prev_end = max(prev_end, end)
            continue
        label_segment = text[prev_end:start]
        if isinstance(end, int):
            prev_end = end
        candidate = _unwrap_result(value)
        if candidate is None or _plan_score(candidate) <= 0:
            continue
        if not (
            _has_event_value(candidate.get("destination"))
            and _has_event_value(candidate.get("start_date"))
        ):
            continue
        if (
            _event_label_is_example(label_segment)
            or _inside_example_array(text, start)
            or _event_label_phrase(label_segment) in _SUPPLEMENT_LABELS
            or _event_label_has_supplement_lead(label_segment)
        ):
            continue
        # 计数 0 / 全 null 的权威空结果不是第二个事项（模板字段残留）
        if (
            _is_explicit_empty(candidate)
            or _is_counted_empty(candidate)
            or _is_authoritative_empty(candidate)
        ):
            continue
        if isinstance(end, int):
            spans.append((start, end, candidate))
    for index, (_start, end, candidate) in enumerate(spans):
        next_start = spans[index + 1][0] if index + 1 < len(spans) else len(text)
        label_after = text[end:next_start]
        # 紧随其后的说明句自称「示例 / 例如 / 格式参考」时指向前一个
        # 对象（「示例中的日期只是占位，真实结果如下：」）：按回显跳过
        if any(
            marker in label_after
            for marker in ("示例", "例如", "样例", "格式参考")
        ):
            continue
        events.add(
            (
                str(candidate.get("destination")).strip(),
                str(candidate.get("start_date")).strip(),
            )
        )
        if len(events) > 1:
            return True
    return False


def _select_event_result(text: str) -> dict | None:
    """按位置选事项结果：最后一个实质结果（或显式缺省结果），尾注不顶替。

    此前取「最后一个含结果键的对象」：正式提取之后的尾注小对象
    （summary / missing_info / extracted_count）会整体顶掉完整结果；
    且最后一个含结果键的对象解包失败时（如末尾 ``{"data": null}``）会
    回退到第一个命中对象——prompt 回显的示例（北京 / 2026-02-27）被当成
    真实提取写进 trip_history。这里只接受真正可用的结果候选；末尾出现
    「像结果但解析不了」的片段（截断）时抛错，不回退示例。
    """
    if _top_level_array_has_multiple_results(text):
        # 数组里的多个事项无法确定哪一个是本轮结果：宁可降级报错，也不能
        # 只取最后一个元素、静默丢掉其余事项后当作完整提取
        raise ValueError(
            "事项收集结果包含多个事项对象（顶层 JSON 数组），无法确定单一提取"
        )
    if _sequential_objects_have_multiple_results(text):
        # 顺序对象同样可能承载多个事项：按位置只留最后一个会静默丢弃前面
        raise ValueError(
            "事项收集结果包含多个事项对象（顺序对象），无法确定单一提取"
        )
    last_any: dict | None = None
    last_any_end = -1
    substantives: list[tuple[dict, int, bool]] = []
    explicit_empty: dict | None = None
    explicit_empty_end = -1
    last_empty_any: dict | None = None
    last_empty_any_end = -1
    authoritative_empty: dict | None = None
    authoritative_end = -1
    example_empty: dict | None = None
    example_empty_end = -1
    failed_tail = False
    prev_end = 0
    for start, value, end, looks_like in iter_json_object_spans_with_repair(text):
        if value is None:
            fragment_is_example = _event_label_is_example(text[:start])
            if (
                looks_like
                and start >= last_any_end
                and not fragment_is_example
            ):
                failed_tail = True
            # 不可解析片段（JSON5 示例等）同样推进标签基线：其后真实结果
            # 的标签段不能把整段「示例：…」算进去
            if isinstance(end, int):
                prev_end = max(prev_end, end)
            continue
        label_segment = text[prev_end:start]
        label_phrase = _event_label_phrase(label_segment)
        label_example = _event_label_is_example(label_segment)
        if not label_example:
            label_example = _inside_example_array(text, start)
        prev_end = end
        candidate = _unwrap_result(value)
        if candidate is None:
            continue
        if not label_example and _is_prompt_example_echo(candidate):
            # 逐字回显 prompt 输出示例（无标签）：与带「示例」标签的回显
            # 同等处理，不能当成真实提取写库
            label_example = True
        last_any, last_any_end = candidate, end
        failed_tail = False
        missing_items = candidate.get("missing_info") or []
        self_contradicts = _plan_score(candidate) > 0 and (
            _missing_contradicts_substantive(missing_items, candidate)
        )
        if _is_authoritative_empty(candidate) or self_contradicts:
            # extracted_count == 0 / 全 null 终稿 / 自称缺失的字段自身却有值
            # 的模板残留：按空结果处理并清洗字段
            candidate = _sanitize_empty(candidate)
        if _plan_score(candidate) > 0:
            is_supplement = (
                label_phrase in _SUPPLEMENT_LABELS
                or _event_label_has_supplement_lead(label_segment)
            )
            complete = _has_event_value(
                candidate.get("destination")
            ) and _has_event_value(candidate.get("start_date"))
            # 叙述式尾注（「注：若需调整日期，例如 {…} 请告知」）即使字段
            # 齐全也不能按位置压过正式的完整提取；纯标签「说明：{完整终稿}」
            # 仍参与竞争
            downgrade = _event_label_is_narrative_supplement(
                label_segment
            ) or (is_supplement and not complete)
            substantives.append(
                (candidate, end, label_example, downgrade)
            )
        elif _is_explicit_empty(candidate) or _is_authoritative_empty(candidate):
            if label_example:
                # 回显的空结果示例同样不参与竞争（与实质候选的示例防护对称）
                example_empty, example_empty_end = candidate, end
                continue
            last_empty_any, last_empty_any_end = candidate, end
            if label_phrase not in _SUPPLEMENT_LABELS:
                # 带「尾注：/补充：」标签的局部说明不覆盖更早的矛盾终稿，
                # 也不参与矛盾判定；带补充标签的 extracted_count=0 空模板
                # 同样不能覆盖完整提取
                explicit_empty = candidate
                explicit_empty_end = end
                if _is_authoritative_empty(candidate):
                    authoritative_empty, authoritative_end = candidate, end
    if failed_tail:
        raise ValueError("模型输出在结果对象处被截断，拒绝回退到更早的候选")
    # 回显示例与带补充标签的实质候选降级；只剩回显示例时宁可报错，
    # 也不把示例字段当成真实提取写库
    strong = [item for item in substantives if not item[2] and not item[3]]
    if not strong:
        strong = [item for item in substantives if not item[2]]
    substantive, substantive_end, substantive_is_example = (
        strong[-1][:3] if strong else (None, -1, False)
    )
    if substantive is not None:
        if authoritative_empty is not None and authoritative_end > substantive_end:
            # 形状上确定是本轮终稿（计数 0 / 全 null 字段表）的权威空结果
            # 不会被子孙补充尾注替换
            chosen, chosen_end = authoritative_empty, authoritative_end
        elif explicit_empty is not None and explicit_empty_end > substantive_end:
            # 后置空结果按位置胜出：缺失声明与实质提取矛盾（缺的字段提取
            # 里明明有值 = 示例回显之后的终态），或更早的实质候选是回显
            # 示例。带标签的局部说明不走到这里（见下一条兜底）
            missing_items = explicit_empty.get("missing_info") or []
            if substantive_is_example or _missing_contradicts_substantive(
                missing_items, substantive
            ):
                chosen, chosen_end = explicit_empty, explicit_empty_end
            else:
                chosen, chosen_end = substantive, substantive_end
        elif substantive_is_example and last_empty_any is not None:
            # 回显示例存在任何缺失声明（含带标签的、位置无关的）时，绝不
            # 让示例字段被当成真实提取写库
            chosen, chosen_end = last_empty_any, last_empty_any_end
        else:
            chosen, chosen_end = substantive, substantive_end
    elif explicit_empty is not None:
        chosen, chosen_end = explicit_empty, explicit_empty_end
    elif last_empty_any is not None:
        chosen, chosen_end = last_empty_any, last_empty_any_end
    elif example_empty is not None:
        chosen, chosen_end = example_empty, example_empty_end
    elif substantives:
        # 只有回显示例候选：宁可报错也不写示例数据
        return None
    elif last_any is not None:
        chosen, chosen_end = last_any, last_any_end
    else:
        return None
    if has_unclosed_json_object(text[chosen_end:]):
        raise ValueError("模型输出在结果对象处被截断，拒绝回退到更早的候选")
    return chosen



def _format_pref_value(value) -> str:
    """偏好值可能是字符串或列表（见 LongTermMemory），统一为可读文本。

    直接对字符串做 ', '.join 会把内容按单个字符拆开（Issue #2）。
    """
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return str(value)


_PREF_VALUE_PROMPT_MAX_CHARS = 500


def _budget_pref_value(value) -> str:
    """进入 prompt 的偏好值：单值预算 + 中和数据块分隔符。

    偏好单值上限 10000 字符：原样拼接会让每轮事项收集多注入数万字符。
    """
    text = _format_pref_value(value)
    if len(text) > _PREF_VALUE_PROMPT_MAX_CHARS:
        text = text[:_PREF_VALUE_PROMPT_MAX_CHARS] + "…"
    return neutralize_prompt_text(text)


class EventCollectionAgent(AgentBase):
    """事项收集智能体"""

    def __init__(self, name: str = "EventCollectionAgent", model=None, **kwargs):
        super().__init__()
        self.name = name
        self.model = model

    async def reply(self, x: Msg | list[Msg] | None = None) -> Msg:
        if x is None:
            # Msg.content 必须是 str 或 content block 列表（agentscope 断言）；
            # 传 {} 会让 reply(None) 直接 AssertionError
            return Msg(name=self.name, content="{}", role="assistant")

        # 解析输入内容
        if isinstance(x, list):
            content = x[-1].content if x else "{}"
        else:
            content = x.content

        # 如果content是JSON字符串，解析它
        if isinstance(content, str):
            try:
                data = json.loads(content)
            except json.JSONDecodeError:
                data = None
            # 顶层 / context 可能不是对象（模型或调用方给了数组 / 数字 /
            # 字符串）：直接 .get 会 AttributeError 绕过上面的兜底
            if isinstance(data, dict):
                context = data.get("context")
                if not isinstance(context, dict):
                    context = {}
                # 与其它技能一致：优先用户本轮原话，其次改写查询；都没有时
                # 才退回整段上下文（含 recent_dialogue / previous_results，
                # 直接当作事项描述会带进大量无关上下文）
                user_query = (
                    context.get("user_query")
                    or context.get("rewritten_query", "")
                    or str(data)
                )
                user_preferences = context.get("user_preferences")
                if not isinstance(user_preferences, dict):
                    user_preferences = {}
            else:
                user_query = extract_user_query(content)
                user_preferences = {}
        else:
            # agentscope content block 列表 / dict：拼出文本，不能 str() 成
            # Python repr 当作用户查询
            user_query = extract_user_query(content)
            user_preferences = {}

        # 构建用户背景信息
        background_info = ""
        if user_preferences:
            bg_parts = ["【用户背景信息】（可用于推断缺失信息）"]
            if user_preferences.get("home_location"):
                bg_parts.append(f"• 家庭住址: {_budget_pref_value(user_preferences['home_location'])}")
            if user_preferences.get("hotel_brands"):
                bg_parts.append(f"• 酒店偏好: {_budget_pref_value(user_preferences['hotel_brands'])}")
            if user_preferences.get("airlines"):
                bg_parts.append(f"• 航空偏好: {_budget_pref_value(user_preferences['airlines'])}")

            if len(bg_parts) > 1:
                background_info = "\n".join(bg_parts) + "\n\n"

        # 获取当前时间（请求时区：Web 面板的「明天 / 今天」按浏览器本地）
        from utils.clock import now as clock_now
        current = clock_now()
        current_date = current.strftime("%Y年%m月%d日")
        weekday = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"][current.weekday()]

        # 用户原文可来自 CLI 超长输入 / 备份导入：限长并中和结构标记，
        # 原样插值会让每轮事项收集抛 context_length_exceeded 或伪造段落
        safe_user_query = neutralize_prompt_text(
            bounded_prompt_text(user_query)
        )

        prompt = f"""你是事项收集专家，负责提取旅行的基础信息。

【当前时间】
{current_date} {weekday}

{background_info}【用户输入】
{safe_user_query}

【提取要求】
请尽可能提取以下信息：
1. origin - 出发地
2. destination - 目的地
3. start_date - 出发日期（YYYY-MM-DD格式）
4. end_date - 返程日期
5. duration_days - 行程天数
6. return_location - 返程地
7. trip_purpose - 行程目的

【日期处理规则】（重要）
- 当前时间是{current_date}
- 用户说"2月27日"或"2.27"、"3/5"等相对时间，请根据当前时间推断完整日期（年月日）
- 用户只给出月日、没有年份时，若该日期在今年已经过去，年份取明年（{current.year + 1}年）；用户写明"今年/明年/去年"或给出显式年份时按用户所说
- 用户说"明天"、"后天"、"下周"等相对时间，请根据当前时间计算具体日期
- 所有日期必须输出完整的YYYY-MM-DD格式

【特殊处理】
- 对于"北京一日游"这类：destination和origin都设为北京
- 对于"一日游"：duration_days设为1
- 如果用户没说出发地，但有家庭住址信息，可推断出发地为家庭住址

【输出格式】(严格JSON，以下为示例：字段值只是占位说明，请替换为真实提取结果)
{json.dumps(_PROMPT_EXAMPLE_EVENT, ensure_ascii=False, indent=4)}

缺失的信息在missing_info中列出，对应字段设为null。
"""

        try:
            # 调用模型
            response = await self.model([
                {"role": "user", "content": prompt}
            ])

            # 获取响应文本（兼容非流式 ChatResponse / 流式生成器 / 测试 mock）
            text = await extract_json_from_async_response(response)
            if not text or not str(text).strip():
                raise ConnectionError("模型返回空响应")
            # 200 + 错误体：不能降级成「缺少所有信息」的普通失败，否则
            # 401 / 配额等永久故障既不上抛也不计入熔断
            provider_error = provider_error_from_completion_text(text)
            if provider_error is not None:
                raise provider_error

            # 清理文本，移除markdown代码块标记
            text = text.strip()
            text = text.removeprefix('```json')
            text = text.removeprefix('```')
            text = text.removesuffix('```')
            text = text.strip()

            # 模型可能先回显 prompt 里的示例对象再给正式结果：按位置选最后
            # 一个「实质结果」（尾注元信息对象不顶替完整提取），末尾截断时
            # 按错误降级而不是把回显示例当成真实事项写成行程
            result = _select_event_result(text)
            if result is None:
                raise ValueError("模型输出中没有可解析的事项结果对象")
            stripped_echo = _strip_prompt_placeholders(result)
            result = _normalize_result_dates(result)
            if (
                stripped_echo
                and _plan_score(result) == 0
                and not _has_missing_declaration(result)
            ):
                # 部分回显被清空后没有任何真实信息：明确声明缺少所有信息，
                # 不能静默返回「成功但没有数据」
                result["missing_info"] = ["所有信息"]
        except Exception as e:
            if is_retriable_error(e) or is_permanent_llm_error(e):
                # 瞬时模型错误交给编排层重试；401/402/403/404 等永久错误
                # 同样穿透并计入熔断，不能吞成 error JSON
                raise
            safe_error = redact_paths(e)
            logger.error(
                "Event collection failed: %s", _safe_log_text(safe_error)
            )
            result = {
                "missing_info": ["所有信息"],
                "extracted_count": 0,
                "error": safe_error
            }

        # 返回JSON字符串格式
        return Msg(name=self.name, content=json.dumps(result, ensure_ascii=False), role="assistant")
